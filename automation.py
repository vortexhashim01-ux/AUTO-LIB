"""
AUTOLIB - n8n Automation Module

Sends structured JSON events to an n8n Webhook when configured.

KEY RULES
---------
* The webhook URL is read from the N8N_WEBHOOK_URL environment variable
  (.env) on every call - it is never hardcoded in this file.  The optional
  shared secret (N8N_WEBHOOK_TOKEN) is attached to the outgoing request
  through the configured authentication header only; it is never logged,
  never rendered and never returned through any response.
* Every request is POSTed as JSON (Content-Type: application/json) with a
  15 second timeout - `requests.post(url, json=payload, timeout=15)`.
  Never an empty body, never form data, every field at the top level.
* DATABASE PRIORITY: the library transaction is always committed to
  MongoDB BEFORE this module is called.  A webhook failure never blocks,
  never rolls back and never loses a saved issue / return.
* Payload field names follow the n8n contract exactly:
    BOOK_ISSUED           -> student_roll_number, author_name, ...
    BOOK_RETURNED         -> student_roll_number, author_name, ...
    DAILY_LIBRARY_REPORT  -> counts only (never student or book fields)
  All string values are trimmed; empty optional fields are omitted
  instead of being sent as "" or null.
* Dates use YYYY-MM-DD (or an ISO timestamp). Every event carries one
  unique transaction_id that is generated once and preserved across
  retries - it is also written to the logs and error messages.
* The payload is validated in Flask BEFORE the request is made, so a bad
  request never reaches n8n - the errors are logged and shown to the
  librarian instead.
* RESPONSE HANDLING (each outcome handled separately):
    200 -> success: logged, confirmation shown to the librarian.
    400 -> VALIDATION_ERROR: the errors list is logged and shown, never
           retried (the payload has to be fixed first).
    401/403 -> authentication required: never retried either (retrying
           cannot fix a token) - the log names the .env settings to fix.
    500 -> EMAIL_DELIVERY_ERROR: logged and retried with a delay, at
           most TWO retries (three attempts in total), then failed.
    timeout / network error: logged the same way; the local transaction
           stays saved either way and the request never crashes.
* PERSISTENT DELIVERY QUEUE: every event is recorded in the MongoDB
  `webhook_deliveries` collection (pending -> sending -> success/failed)
  BEFORE the first attempt.  Pending deliveries are retried by a
  background worker that reads that queue, so nothing is lost when Flask
  restarts - the queue lives in MongoDB, not in memory.
* DUPLICATE PREVENTION: the delivery key is `EVENT:transaction_id` (or
  `EVENT:report_date` etc.).  An event already confirmed as successfully
  delivered is never sent again, so a retry can never produce a second
  email.  The same key + event is the idempotency key the n8n workflow
  should use as well.
* A webhook failure NEVER crashes the main application and NEVER blocks or
  rolls back a database transaction.
* The app works perfectly when n8n is disabled (empty URL).
"""

import json
import logging
import re
import secrets
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError, PyMongoError

# Read every setting through the config module so an edited .env file is
# picked up without touching this file.
import MAIN as config
from database import get_db

N8N_TIMEOUT = config.N8N_TIMEOUT
N8N_WEBHOOK_URL = config.N8N_WEBHOOK_URL
LIBRARIAN_CC_EMAIL = config.LIBRARIAN_CC_EMAIL
LIBRARIAN_BCC_EMAIL = config.LIBRARIAN_BCC_EMAIL

# Structured logging for automation events
logger = logging.getLogger("autolib.automation")

# The integration contract: JSON POST, 15 second timeout.
DEFAULT_TIMEOUT = 15
# A retryable failure (500 / timeout / network) is logged and retried with
# a delay: the first attempt plus at most TWO retries, i.e. three attempts
# in total.  A 400 VALIDATION_ERROR is never retried at all.
RETRY_DELAY_SECONDS = 5
MAX_DELIVERY_ATTEMPTS = 3
# The background worker scans the persistent queue this often.
DELIVERY_SCAN_SECONDS = 10
# A delivery stuck in `sending` longer than this was interrupted (process
# crash / restart) and is made pending again so it is not lost.
STALE_SENDING_SECONDS = 120
# MongoDB collection holding the persistent delivery queue.
DELIVERY_COLLECTION = "webhook_deliveries"

# The configured timezone (default Asia/Kolkata) is used for every exact
# issue / return time.
IST_ZONE = ZoneInfo(config.TIMEZONE)
IST_LABEL = "%d-%b-%Y %I:%M:%S %p IST"

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# DAILY_LIBRARY_REPORT may only carry these fields (plus the optional
# librarian copies) - never student or book data.
DAILY_REPORT_FIELDS = (
    "report_date",
    "total_books",
    "available_books",
    "issued_books",
    "returned_books",
    "returned_today",
    "total_students",
    "overdue_books",
)


def __getattr__(name):
    """Live module attributes (PEP 562).

    `automation.N8N_ENABLED` keeps working for older callers and for the
    test suites, but is resolved against the CURRENT configuration every
    time instead of freezing the value from import time - a URL pasted
    into .env later must take effect without a restart.  A test may still
    assign `automation.N8N_ENABLED = False` as a kill switch; that
    assignment lives in the module dict and therefore shadows this hook.
    """
    if name == "N8N_ENABLED":
        return bool(config.N8N_ENABLED)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class DeliveryResult:
    """
    Outcome of a webhook delivery attempt.

    Truthy only when n8n accepted the event (HTTP 200) OR when the event
    was already delivered earlier (duplicate suppressed), so existing
    `if send_...( ):` call sites keep working unchanged, while
    `result.errors` exposes the VALIDATION_ERROR list when n8n (or the
    pre-send validator) rejected the payload.
    """

    def __init__(self, ok=False, status=None, errors=None, error_message="",
                 configured=True, already_delivered=False, in_flight=False,
                 delivery_key=None):
        self.ok = bool(ok)
        self.status = status
        self.errors = [str(e) for e in (errors or [])]
        self.error_message = error_message or ""
        self.configured = bool(configured)
        self.already_delivered = bool(already_delivered)
        self.in_flight = bool(in_flight)
        self.delivery_key = delivery_key

    def __bool__(self):
        return self.ok

    def __repr__(self):                              # pragma: no cover
        return (f"<DeliveryResult ok={self.ok} status={self.status} "
                f"errors={self.errors}>")


# ---------------------------------------------------------------------------
# Payload validation (runs in Flask BEFORE anything is sent to n8n)
# ---------------------------------------------------------------------------
def _present(value):
    """True when a field carries a usable value (0 is a usable value)."""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return True


def _validate_payload(event_type, payload):
    """
    Validate a payload against the n8n contract.

    Returns a list of human readable errors - an empty list means the
    payload is safe to send.  Bad requests are caught here so they never
    reach the webhook.
    """
    errors = []

    def require(field):
        if not _present(payload.get(field)):
            errors.append(f"{field} is required.")

    def require_email(field):
        value = (payload.get(field) or "").strip()
        if not value:
            errors.append(f"{field} is required.")
        elif not _EMAIL_RE.match(value):
            errors.append(f"{field} must be a valid email address.")

    def require_date(field):
        """Required and must be YYYY-MM-DD."""
        if not _present(payload.get(field)):
            errors.append(f"{field} is required (YYYY-MM-DD).")
        elif not _ISO_DATE_RE.match(str(payload[field]).strip()):
            errors.append(f"{field} must use YYYY-MM-DD format.")

    def optional_date(field):
        """Optional, but YYYY-MM-DD when present."""
        if _present(payload.get(field)) and not _ISO_DATE_RE.match(
            str(payload[field]).strip()
        ):
            errors.append(f"{field} must use YYYY-MM-DD format.")

    def require_date_or_timestamp(date_field, ts_field):
        """One of the two is required; the date form must be YYYY-MM-DD."""
        if not _present(payload.get(date_field)) and not _present(
            payload.get(ts_field)
        ):
            errors.append(f"{date_field} or {ts_field} is required.")
        optional_date(date_field)

    if event_type == "BOOK_ISSUED":
        require_email("student_email")
        for field in ("student_name", "student_roll_number", "book_id",
                      "book_name", "expected_return_date"):
            require(field)
        require_date_or_timestamp("issue_date", "issue_timestamp")
        optional_date("expected_return_date")

    elif event_type == "BOOK_RETURNED":
        require_email("student_email")
        for field in ("student_name", "student_roll_number", "book_id",
                      "book_name"):
            require(field)
        require_date_or_timestamp("actual_return_date", "return_timestamp")
        optional_date("actual_return_date")
        optional_date("issue_date")

    elif event_type == "DAILY_LIBRARY_REPORT":
        require_date("report_date")
        for field in DAILY_REPORT_FIELDS[1:]:
            value = payload.get(field)
            if not _present(value):
                errors.append(f"{field} is required.")
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                errors.append(f"{field} must be a number.")
            elif value < 0:
                errors.append(f"{field} must be a non-negative number.")
        # This event must never carry student or book data.
        forbidden = [k for k in payload
                     if k not in DAILY_REPORT_FIELDS
                     and k not in ("event", "transaction_id",
                                   "librarian_cc_email",
                                   "librarian_bcc_email")]
        if forbidden:
            errors.append(
                "DAILY_LIBRARY_REPORT must not carry student or book "
                f"fields: {', '.join(sorted(forbidden))}."
            )

    return errors


def _trim_strings(payload):
    """Trim whitespace from every top-level string value.

    Required fields are never sent with surrounding whitespace, and a
    value that is only whitespace becomes empty - which the validator
    then reports as missing and _omit_empty drops instead of sending.
    """
    trimmed = {}
    for key, value in payload.items():
        if isinstance(value, str):
            value = value.strip()
        trimmed[key] = value
    return trimmed


def _omit_empty(payload):
    """Drop empty optional fields instead of sending them as \"\"/null."""
    clean = {}
    for key, value in payload.items():
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        clean[key] = value
    return clean


def _ensure_transaction_id(event_type, payload):
    """Every event carries one unique transaction_id.

    Generated exactly once per event and then frozen into the delivery
    queue document, so every retry of that event reuses the SAME id - it
    is also what the logs, the error messages and the n8n idempotency
    check are keyed on.  The daily report gets a stable per-day id so the
    same report is always recognised as the same event.
    """
    if _present(payload.get("transaction_id")):
        return
    if event_type == "DAILY_LIBRARY_REPORT":
        report_date = str(payload.get("report_date") or "").strip()
        if _ISO_DATE_RE.match(report_date):
            payload["transaction_id"] = f"REPORT-{report_date}"
            return
    stamp = datetime.now(IST_ZONE).strftime("%Y%m%d%H%M%S")
    payload["transaction_id"] = f"TXN-{stamp}-{secrets.token_hex(3)}"


# ---------------------------------------------------------------------------
# Request helpers
# ---------------------------------------------------------------------------
def _timeout():
    """Current webhook timeout from .env (default 15 seconds)."""
    try:
        value = int(config.N8N_TIMEOUT)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT
    return value if value > 0 else DEFAULT_TIMEOUT


def _auth_headers():
    """
    Headers for the outgoing webhook request.

    Content-Type is always application/json.  When N8N_WEBHOOK_TOKEN is
    configured it is attached through the configured authentication header
    (default `Authorization: Bearer <token>`).  The token is read from
    .env at call time and is NEVER written to any log or response - only
    the request itself carries it.
    """
    headers = {"Content-Type": "application/json"}
    token = (config.N8N_WEBHOOK_TOKEN or "").strip()
    if token:
        name = (getattr(config, "N8N_WEBHOOK_TOKEN_HEADER", "")
                or "Authorization").strip() or "Authorization"
        prefix = getattr(config, "N8N_WEBHOOK_TOKEN_PREFIX", "Bearer ")
        if prefix is None:
            prefix = "Bearer "
        headers[name] = f"{prefix}{token}"
    return headers


def _post_event(url, body, timeout):
    """One JSON POST attempt. Returns the requests response."""
    return requests.post(url, json=body, headers=_auth_headers(),
                         timeout=timeout)


def _response_json(response):
    """Parse a webhook response body, tolerating non-JSON replies."""
    try:
        data = response.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        try:
            data = json.loads(response.text or "")
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}


def _response_errors(response):
    """Extract the `errors` list a 400 VALIDATION_ERROR response carries."""
    data = _response_json(response)
    errors = data.get("errors")
    if isinstance(errors, list) and errors:
        return [str(e) for e in errors]
    message = data.get("error_message") or data.get("error") or ""
    if message:
        return [str(message)]
    return ["n8n rejected the payload (no error details returned)."]


# ---------------------------------------------------------------------------
# Persistent delivery queue (MongoDB `webhook_deliveries`)
#
# One document per event key:
#     _id      "BOOK_ISSUED:TXN-20261213-abc123"  (idempotency key)
#     event    "BOOK_ISSUED"
#     payload  the exact JSON that is (re)sent - frozen, so retries are
#              byte-identical and reuse the same transaction_id
#     url      webhook URL the event belongs to
#     status   pending | sending | success | failed
#     attempts how many sends have been started (max MAX_DELIVERY_ATTEMPTS)
#     errors / http_status / last_error / next_attempt_at / timestamps
# ---------------------------------------------------------------------------
_index_ready = False


def _deliveries():
    """The delivery queue collection (index created once, idempotent)."""
    global _index_ready
    coll = get_db()[DELIVERY_COLLECTION]
    if not _index_ready:
        try:
            coll.create_index([("status", 1), ("next_attempt_at", 1)],
                              name="delivery_queue")
            _index_ready = True
        except PyMongoError:                        # pragma: no cover
            pass                                    # retried on next call
    return coll


def _iso(moment=None):
    """Consistent ISO timestamp (Asia/Kolkata) - sortable as a string."""
    return (moment or datetime.now(IST_ZONE)).isoformat()


def _delivery_key(event_type, body):
    """
    Deterministic idempotency key for an event.

    Issue/return events are keyed by their unique transaction_id, the
    daily report by its report_date - so the same logical event always
    maps to the same queue document, no matter how often it is attempted.
    """
    if event_type in ("BOOK_ISSUED", "BOOK_RETURNED"):
        return f"{event_type}:{body.get('transaction_id') or secrets.token_hex(8)}"
    if event_type == "DAILY_LIBRARY_REPORT":
        return f"{event_type}:{body.get('report_date') or secrets.token_hex(8)}"
    if event_type == "BOOK_ADDED":
        return f"{event_type}:{body.get('book_id') or secrets.token_hex(8)}"
    if event_type == "STUDENT_ADDED":
        return f"{event_type}:{body.get('student_id') or secrets.token_hex(8)}"
    if event_type == "BOOK_OVERDUE":
        return (f"{event_type}:{body.get('book_id')}:"
                f"{body.get('student_id')}:{body.get('issue_date')}")
    return f"{event_type}:{secrets.token_hex(8)}"


# Sentinel: an attempt for this key is running in another thread/process.
_IN_FLIGHT = object()


def _untracked_doc(key, event_type, body, url):
    """Placeholder used when the delivery log itself is unavailable."""
    return {"_id": key, "event": event_type, "payload": body, "url": url,
            "attempts": 1, "untracked": True}


def _claim_delivery(key, event_type, body, url):
    """
    Reserve `key` for sending.

    Returns
    -------
    dict        - this caller owns the attempt: send it now.
    None        - the event was already delivered successfully; the
                  duplicate is suppressed (no second email).
    _IN_FLIGHT  - another attempt for this key is running right now.
    """
    now = _iso()
    try:
        coll = _deliveries()
    except Exception as exc:                        # pragma: no cover
        logger.warning("delivery log unavailable (%s) - sending untracked",
                       exc)
        return _untracked_doc(key, event_type, body, url)

    fields = {"event": event_type, "payload": body, "url": url,
              "status": "sending", "updated_at": now,
              "next_attempt_at": now}
    try:
        doc = coll.find_one_and_update(
            {"_id": key, "status": {"$nin": ["success", "sending"]}},
            {"$set": fields, "$inc": {"attempts": 1},
             "$setOnInsert": {"created_at": now}},
            return_document=ReturnDocument.AFTER,
        )
        if doc is not None:
            return doc
        # Nothing claimable: the key either already succeeded or is
        # currently being sent by someone else.
        existing = coll.find_one({"_id": key}, {"_id": 1, "status": 1})
        if existing is not None:
            if existing.get("status") == "success":
                return None
            return _IN_FLIGHT
        coll.insert_one({"_id": key, "event": event_type, "payload": body,
                         "url": url, "status": "sending", "attempts": 1,
                         "created_at": now, "updated_at": now,
                         "next_attempt_at": now})
        return coll.find_one({"_id": key})
    except DuplicateKeyError:
        # Delivered successfully in the meantime - suppress the duplicate.
        return None
    except Exception as exc:                        # pragma: no cover
        logger.warning("delivery log write failed (%s) - sending untracked",
                       exc)
        return _untracked_doc(key, event_type, body, url)


def _record_validation_failure(key, event_type, body, url, errors):
    """Log a payload that was blocked before sending (audit trail)."""
    try:
        now = _iso()
        _deliveries().update_one(
            {"_id": key, "status": {"$ne": "success"}},
            {"$set": {"event": event_type, "payload": body, "url": url,
                      "status": "failed", "http_status": 400,
                      "errors": [str(e) for e in errors],
                      "last_error": "VALIDATION_ERROR",
                      "updated_at": now, "next_attempt_at": now},
             "$setOnInsert": {"created_at": now, "attempts": 0}},
            upsert=True,
        )
    except DuplicateKeyError:
        pass                                        # already delivered
    except Exception as exc:                        # pragma: no cover
        logger.warning("could not record validation failure: %s", exc)


def _record_delivery(doc, status, http_status=None, errors=None,
                     error_message="", next_attempt_at=None):
    """Persist the outcome of one attempt."""
    if doc.get("untracked"):
        return
    now = _iso()
    update = {"$set": {"status": status, "updated_at": now,
                       "last_error": (error_message or "")[:500]}}
    if http_status is not None:
        update["$set"]["http_status"] = http_status
    if errors is not None:
        update["$set"]["errors"] = [str(e) for e in errors]
    if next_attempt_at is not None:
        update["$set"]["next_attempt_at"] = next_attempt_at
    if status == "success":
        update["$set"]["delivered_at"] = now
        update["$set"]["last_error"] = ""
    try:
        _deliveries().update_one({"_id": doc["_id"]}, update)
    except Exception as exc:                        # pragma: no cover
        logger.warning("could not record delivery %s: %s", doc["_id"], exc)


def _attempt_delivery(doc, timeout):
    """POST one delivery from the queue and record its outcome."""
    key = doc["_id"]
    event_type = doc.get("event") or "?"
    url = (doc.get("url") or "").strip()
    body = doc.get("payload") or {}
    attempts = int(doc.get("attempts") or 1)

    if not url:
        _record_delivery(doc, "failed", error_message="no webhook url")
        logger.error("n8n event '%s' has no webhook url", event_type)
        return DeliveryResult(ok=False, error_message="no webhook url",
                              delivery_key=key)

    def _give_up(message, http_status=None, errors=None):
        _record_delivery(doc, "failed", http_status, errors, message)
        return DeliveryResult(ok=False, status=http_status, errors=errors,
                              error_message=message, delivery_key=key)

    def _retry_later(message, http_status=None, errors=None):
        # A retryable failure is retried with a delay, but never more
        # than MAX_DELIVERY_ATTEMPTS - 1 times (two retries), and only
        # while the queue itself can remember the pending delivery.
        if doc.get("untracked") or attempts >= MAX_DELIVERY_ATTEMPTS:
            return _give_up(message, http_status, errors)
        next_at = _iso(datetime.now(IST_ZONE)
                       + timedelta(seconds=RETRY_DELAY_SECONDS))
        _record_delivery(doc, "pending", http_status, errors, message,
                         next_attempt_at=next_at)
        logger.info("n8n event '%s' (%s) queued for retry in %ss "
                    "(attempt %s/%s)", event_type, key, RETRY_DELAY_SECONDS,
                    attempts + 1, MAX_DELIVERY_ATTEMPTS)
        return DeliveryResult(ok=False, status=http_status, errors=errors,
                              error_message=message, delivery_key=key)

    # --- send ----------------------------------------------------------
    try:
        response = _post_event(url, body, timeout)
    except requests.exceptions.Timeout:
        logger.warning("n8n event '%s' (%s) timed out after %ss - the "
                       "library transaction stays saved locally",
                       event_type, key, timeout)
        return _retry_later("timeout")
    except requests.exceptions.RequestException as exc:
        logger.warning("n8n event '%s' (%s) failed: %s - the library "
                       "transaction stays saved locally",
                       event_type, key, exc)
        return _retry_later(str(exc))
    except Exception as exc:                       # never let automation break the app
        logger.error("n8n event '%s' (%s) unexpected error: %s",
                     event_type, key, exc)
        return _retry_later(str(exc))

    status = response.status_code

    # 200 - accepted: log success, Flask shows the confirmation.
    if status == 200:
        _record_delivery(doc, "success", http_status=200)
        logger.info("n8n event '%s' (%s) delivered (HTTP 200)",
                    event_type, key)
        return DeliveryResult(ok=True, status=200, delivery_key=key)

    # 400 - VALIDATION_ERROR: show the errors, NEVER retried.
    if status == 400:
        errors = _response_errors(response)
        _record_delivery(doc, "failed", http_status=400, errors=errors,
                         error_message="VALIDATION_ERROR")
        logger.error("n8n rejected event '%s' (%s) (VALIDATION_ERROR): %s",
                     event_type, key, "; ".join(errors))
        return DeliveryResult(ok=False, status=400, errors=errors,
                              error_message="VALIDATION_ERROR",
                              delivery_key=key)

    # 401 / 403 - the webhook demands authentication.  Retrying cannot
    # fix a missing or wrong token, so the delivery fails immediately
    # with an actionable message instead of burning the retry budget.
    if status in (401, 403):
        detail = _response_json(response).get("error") or response.text or ""
        message = (f"HTTP {status}: webhook authentication required"
                   + (f" ({str(detail)[:120]})" if detail else ""))
        _record_delivery(doc, "failed", http_status=status,
                         error_message=message)
        logger.error("n8n event '%s' (%s) rejected (HTTP %s): %s - set "
                     "N8N_WEBHOOK_TOKEN (and N8N_WEBHOOK_TOKEN_HEADER / "
                     "N8N_WEBHOOK_TOKEN_PREFIX) in .env to match the "
                     "credential configured on the n8n webhook node",
                     event_type, key, status, str(detail)[:120])
        return DeliveryResult(ok=False, status=status,
                              error_message=message, delivery_key=key)

    # 500 (and any other non-200): the event was received but not
    # accepted -> queued for a delayed retry, at most two retries, then
    # marked failed so it is never retried automatically again.
    data = _response_json(response)
    error_type = str(data.get("error_type") or "")
    error_message = str(data.get("error_message") or data.get("error")
                        or f"HTTP {status}")
    logger.error("n8n event '%s' (%s) failed (HTTP %s%s): %s",
                 event_type, key, status,
                 f", {error_type}" if error_type else "", error_message)
    return _retry_later(f"HTTP {status}: {error_message}", http_status=status)


# ---------------------------------------------------------------------------
# Background worker - drains the persistent MongoDB queue
# ---------------------------------------------------------------------------
_worker_state = {"thread": None, "stop": None, "lock": threading.Lock()}


def process_pending_deliveries(as_of=None):
    """
    Send every due pending delivery from the MongoDB queue.

    The queue itself lives in MongoDB, so calling this after an
    application restart resumes exactly the deliveries that were pending
    before the restart - with their original payload and transaction_id.
    Each delivery is attempted AT MOST ONCE per call: a retry always has
    to wait its delay (RETRY_DELAY_SECONDS) before the next scan may pick
    it up again, so one scan can never burn the whole retry budget.
    Safe to call from the worker thread, from tests, or manually.

    Returns the number of events delivered (HTTP 200).
    """
    if as_of is None:
        as_of = datetime.now(IST_ZONE)
    now = _iso(as_of)
    delivered = 0
    tried = []
    try:
        coll = _deliveries()
        # Crash recovery: an attempt interrupted mid-flight (process died
        # while status was `sending`) becomes pending again instead of
        # being lost forever.
        stale = _iso(as_of - timedelta(seconds=STALE_SENDING_SECONDS))
        coll.update_many(
            {"status": "sending", "updated_at": {"$lt": stale}},
            {"$set": {"status": "pending", "next_attempt_at": now,
                      "updated_at": now}},
        )
        while True:
            doc = coll.find_one_and_update(
                {"status": "pending",
                 "attempts": {"$lt": MAX_DELIVERY_ATTEMPTS},
                 "next_attempt_at": {"$lte": now},
                 "_id": {"$nin": tried}},
                {"$set": {"status": "sending", "updated_at": now},
                 "$inc": {"attempts": 1}},
                return_document=ReturnDocument.AFTER,
            )
            if doc is None:
                break
            tried.append(doc["_id"])
            result = _attempt_delivery(doc, _timeout())
            if result:
                delivered += 1
    except Exception as exc:
        logger.error("pending delivery scan failed: %s", exc)
    return delivered


def start_delivery_worker(interval=DELIVERY_SCAN_SECONDS):
    """
    Start the background delivery worker (idempotent, daemon thread).

    Started by app.py at start-up, which is what makes pending
    deliveries resume automatically after a Flask restart.  Duplicate
    sends are impossible even with several workers: every attempt claims
    its queue document atomically in MongoDB.
    """
    with _worker_state["lock"]:
        thread = _worker_state["thread"]
        if thread is not None and thread.is_alive():
            return False
        stop = threading.Event()

        def _loop():
            while not stop.wait(interval):
                try:
                    process_pending_deliveries()
                except Exception as exc:            # pragma: no cover
                    logger.error("delivery worker error: %s", exc)

        thread = threading.Thread(target=_loop, daemon=True,
                                  name="autolib-n8n-delivery")
        thread.start()
        _worker_state["thread"] = thread
        _worker_state["stop"] = stop
        logger.info("n8n delivery worker started (queue scan every %ss)",
                    interval)
        return True


def stop_delivery_worker():
    """Stop the background worker (used by tests / clean shutdown)."""
    with _worker_state["lock"]:
        stop = _worker_state["stop"]
        if stop is not None:
            stop.set()
        _worker_state["thread"] = None
        _worker_state["stop"] = None


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
def trigger_n8n(event_type, payload):
    """
    Send a JSON event to the configured n8n Webhook URL.

    The event is first written to the persistent delivery queue, then
    attempted once inline (so the librarian sees the outcome right away).
    Retryable failures stay pending in MongoDB and are retried with a
    delay at most twice by the background worker - never after a
    success, and always with the same payload and transaction_id.

    Parameters
    ----------
    event_type : str
        One of the supported automation events, e.g. "BOOK_ISSUED".
    payload : dict
        Real database information to send along with the event.

    Returns
    -------
    DeliveryResult
        Truthy only when n8n accepted the event (or it was already
        delivered).  Never raises an exception to the caller, and never
        blocks or rolls back a database write.
    """
    body = _trim_strings({"event": event_type, **(payload or {})})
    _ensure_transaction_id(event_type, body)

    # --- n8n disabled? ------------------------------------------------
    # Re-read the configuration every time so .env edits apply immediately.
    # globals().get() additionally honours a test's explicit
    # `automation.N8N_ENABLED = False` kill switch without freezing the
    # normal (live) behaviour when nobody assigned it.
    url = (config.N8N_WEBHOOK_URL or "").strip()
    if (not url or not config.N8N_ENABLED
            or not globals().get("N8N_ENABLED", True)):
        logger.info("n8n disabled. Skipped event: %s", event_type)
        return DeliveryResult(ok=False, configured=False)

    timeout = _timeout()

    # --- validate BEFORE sending --------------------------------------
    # A bad request is caught here so it never reaches n8n; the errors are
    # handed back to Flask to show to the librarian.
    errors = None
    if event_type in ("BOOK_ISSUED", "BOOK_RETURNED",
                      "DAILY_LIBRARY_REPORT"):
        errors = _validate_payload(event_type, body)

    body = _omit_empty(body)
    key = _delivery_key(event_type, body)

    if errors:
        logger.error("n8n event '%s' (%s) blocked before sending: %s",
                     event_type, key, "; ".join(errors))
        _record_validation_failure(key, event_type, body, url, errors)
        return DeliveryResult(ok=False, status=400, errors=errors,
                              error_message="VALIDATION_ERROR",
                              delivery_key=key)

    # --- reserve the event in the persistent queue ---------------------
    claim = _claim_delivery(key, event_type, body, url)
    if claim is None:
        # Already confirmed as delivered: never send it a second time.
        logger.info("n8n event '%s' already delivered (%s) - duplicate "
                    "suppressed", event_type, key)
        return DeliveryResult(ok=True, status=200, already_delivered=True,
                              delivery_key=key)
    if claim is _IN_FLIGHT:
        logger.info("n8n event '%s' delivery already in progress (%s)",
                    event_type, key)
        return DeliveryResult(ok=True, in_flight=True, delivery_key=key)

    return _attempt_delivery(claim, timeout)


# ---------------------------------------------------------------------------
# Convenience wrappers - each builds a real payload from database data
# ---------------------------------------------------------------------------
def send_book_added(book):
    """Trigger BOOK_ADDED when a new book is registered."""
    return trigger_n8n("BOOK_ADDED", {
        "book_id": book.get("book_id"),
        "book_name": book.get("name"),
        "author": book.get("author"),
        "isbn": book.get("isbn"),
        "category": book.get("category"),
        "condition": book.get("condition"),
        "added_at": book.get("created_at"),
    })


# ---------------------------------------------------------------------------
# Notification email construction
#
# The exact subject/body are built here from real database values so the
# n8n Email node only has to send them - the format cannot drift.
# ---------------------------------------------------------------------------
def _recipients(student_email):
    """
    Build the CC / BCC mapping for a notification email.

    TO  = the student's registered email (sent as `student_email`)
    CC  = librarian email (only when configured)
    BCC = additional librarian email (only when configured)
    """
    recipients = {}

    cc = (config.LIBRARIAN_CC_EMAIL or "").strip()
    if cc:
        recipients["librarian_cc_email"] = cc

    bcc = (config.LIBRARIAN_BCC_EMAIL or "").strip()
    if bcc:
        recipients["librarian_bcc_email"] = bcc

    return recipients


def format_ist(timestamp):
    """
    Render an ISO-8601 timestamp as a human-readable Asia/Kolkata time,
    e.g. 09-Dec-2026 10:32:20 PM IST.

    Naive timestamps are interpreted as Asia/Kolkata; unparseable or empty
    values are returned as-is (never invented).
    """
    if not timestamp:
        return ""
    try:
        dt = datetime.fromisoformat(str(timestamp))
    except (ValueError, TypeError):
        return str(timestamp)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST_ZONE)
    return dt.astimezone(IST_ZONE).strftime(IST_LABEL)


def build_issue_email(book, student, issue_date, issue_timestamp, return_date):
    """
    Build the 'book issued' notification email.

    Returns (subject, body) built entirely from real records.
    """
    subject = "AUTOLIB | Book Issued Successfully"

    body = f"""Hello {student.get('name', '')},

This email confirms that you have successfully borrowed a book from the college library.

BOOK DETAILS

Book Name: {book.get('name', '')}
Book ID: {book.get('book_id', '')}
Author: {book.get('author', '')}
Category: {book.get('category', '')}

ISSUE DETAILS

Student Roll Number: {student.get('student_id', '')}
Student Name: {student.get('name', '')}
Department: {student.get('department', '')}
Issue Date: {issue_date}
Exact Issue Time: {format_ist(issue_timestamp)}
Expected Return Date: {return_date}

Please ensure that the book is returned on or before the expected return date.

Thank you for using AUTOLIB.

College Library Management System.
"""
    return subject, body


def build_return_email(book, student, issue_date, expected_return_date,
                       actual_return_date, return_timestamp):
    """
    Build the 'book returned' notification email.

    Returns (subject, body) built entirely from real records.
    """
    subject = "AUTOLIB | Book Returned Successfully"

    body = f"""Hello {student.get('name', '')},

This email confirms that your borrowed book has been successfully returned to the college library.

BOOK DETAILS

Book Name: {book.get('name', '')}
Book ID: {book.get('book_id', '')}
Author: {book.get('author', '')}

STUDENT DETAILS

Student Name: {student.get('name', '')}
Roll Number: {student.get('student_id', '')}
Department: {student.get('department', '')}

RETURN DETAILS

Issue Date: {issue_date}
Expected Return Date: {expected_return_date}
Actual Return Date: {actual_return_date}
Exact Return Time: {format_ist(return_timestamp)}

Status: RETURNED

Thank you for using AUTOLIB.

College Library Management System.
"""
    return subject, body


def send_book_issued(book, student, issue_date, return_date, transaction_id,
                     issue_timestamp=""):
    """
    Trigger BOOK_ISSUED when a book is issued to a student.

    Field names follow the n8n contract exactly (student_roll_number,
    author_name, librarian_cc_email, librarian_bcc_email).  Empty optional
    fields are omitted by trigger_n8n rather than sent as "".
    """
    subject, body = build_issue_email(book, student, issue_date,
                                      issue_timestamp, return_date)
    recipients = _recipients(student.get("email"))

    return trigger_n8n("BOOK_ISSUED", {
        # --- required by the n8n contract ---
        "student_email": student.get("email"),
        "student_name": student.get("name"),
        "student_roll_number": student.get("student_id"),
        "book_id": book.get("book_id"),
        "book_name": book.get("name"),
        "issue_date": issue_date,
        "issue_timestamp": issue_timestamp,
        "expected_return_date": return_date,
        # --- optional ---
        "transaction_id": transaction_id,
        "department": student.get("department"),
        "author_name": book.get("author"),
        "librarian_cc_email": recipients.get("librarian_cc_email"),
        "librarian_bcc_email": recipients.get("librarian_bcc_email"),
        # --- notification content used by the email node ---
        "category": book.get("category"),
        "email_subject": subject,
        "email_body": body,
    })


def send_book_returned(book, student, issue_date, expected_return_date,
                       actual_return_date, return_timestamp, transaction_id):
    """
    Trigger BOOK_RETURNED when a book is returned.

    Same contract as BOOK_ISSUED plus the actual return date and the exact
    return timestamp, so the two events stay distinguishable by `event`.
    """
    subject, body = build_return_email(
        book, student, issue_date, expected_return_date,
        actual_return_date, return_timestamp,
    )
    recipients = _recipients(student.get("email"))

    return trigger_n8n("BOOK_RETURNED", {
        # --- required by the n8n contract ---
        "student_email": student.get("email"),
        "student_name": student.get("name"),
        "student_roll_number": student.get("student_id"),
        "book_id": book.get("book_id"),
        "book_name": book.get("name"),
        "actual_return_date": actual_return_date,
        "return_timestamp": return_timestamp,
        # --- optional ---
        "transaction_id": transaction_id,
        "department": student.get("department"),
        "author_name": book.get("author"),
        "issue_date": issue_date,
        "expected_return_date": expected_return_date,
        "librarian_cc_email": recipients.get("librarian_cc_email"),
        "librarian_bcc_email": recipients.get("librarian_bcc_email"),
        # --- notification content used by the email node ---
        "category": book.get("category"),
        "email_subject": subject,
        "email_body": body,
    })


def send_book_overdue(book, student, issue_date, expected_return_date, overdue_days):
    """Trigger BOOK_OVERDUE for an overdue transaction."""
    return trigger_n8n("BOOK_OVERDUE", {
        "book_id": book.get("book_id"),
        "book_name": book.get("name"),
        "student_id": student.get("student_id"),
        "student_name": student.get("name"),
        "issue_date": issue_date,
        "expected_return_date": expected_return_date,
        "overdue_days": overdue_days,
    })


def send_student_added(student):
    """Trigger STUDENT_ADDED when a new student record is created."""
    return trigger_n8n("STUDENT_ADDED", {
        "student_id": student.get("student_id"),
        "student_name": student.get("name"),
        "department": student.get("department"),
        "year": student.get("year"),
        "section": student.get("section"),
        "email": student.get("email"),
        "phone": student.get("phone"),
    })


def send_daily_report(stats):
    """
    Trigger DAILY_LIBRARY_REPORT with a real summary of the database.

    Only the report fields are ever sent - student and book data is
    excluded by construction, as the n8n contract requires.
    """
    payload = {field: (stats or {}).get(field)
               for field in DAILY_REPORT_FIELDS}
    return trigger_n8n("DAILY_LIBRARY_REPORT", payload)
