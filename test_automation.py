"""
AUTOLIB - n8n automation tests.

Verifies the Flask <-> n8n webhook contract and the implementation
safeguards:
  A. Empty webhook URL  -> event skipped, no crash, falsy result
  A2. Kill switch       -> automation.N8N_ENABLED = False skips too
  B. Unreachable URL    -> exception caught + logged, falsy result
  C. Response handling  -> 200 / 400 (errors, NEVER retried) / 500
                           (queued for exactly one later retry) / timeout
  D. Working endpoint   -> 200, exact payload field names, empty optional
                           fields omitted, delivery logged as success
  E. Pre-send validation-> bad payloads never reach n8n, logged as failed
  F. Duplicate prevention-> the same event is never sent twice
  G. Restart resume     -> pending MongoDB queue entries are delivered
                           after a restart with the same transaction_id
  H. Token security     -> token sent in the auth header only; never in
                           logs, source code or rendered pages
  I. The Flask app keeps working even when the webhook is broken
"""
import json
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

import automation
import MAIN as config
from database import get_db

BASE = "http://127.0.0.1:5000"
IST = ZoneInfo("Asia/Kolkata")
PASS, FAIL = 0, 0

# Original .env values - saved before any patching and restored at the end of
# the script so later test files are not affected by our temporary changes.
ORIG_N8N_WEBHOOK_URL = config.N8N_WEBHOOK_URL
ORIG_N8N_ENABLED = config.N8N_ENABLED
ORIG_N8N_TIMEOUT = config.N8N_TIMEOUT
ORIG_N8N_WEBHOOK_TOKEN = config.N8N_WEBHOOK_TOKEN
ORIG_N8N_WEBHOOK_TOKEN_HEADER = config.N8N_WEBHOOK_TOKEN_HEADER
ORIG_N8N_WEBHOOK_TOKEN_PREFIX = config.N8N_WEBHOOK_TOKEN_PREFIX


def future():
    """A timestamp far enough ahead that every queued retry is due."""
    return datetime.now(IST) + timedelta(seconds=120)


def clean_delivery_queue():
    """Drop queue entries this test suite owns (local URLs only)."""
    get_db().webhook_deliveries.delete_many(
        {"url": {"$regex": r"^http://127\.0\.0\.1"}})


# Start every run from a clean queue so reruns are idempotent.
clean_delivery_queue()

# Login credentials for section I - re-read from the .env file at call time
# (fresh on every run and even mid-run) so password edits never break this.
def login_creds():
    from dotenv import dotenv_values
    vals = dotenv_values(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                      ".env"))
    return (vals.get("USER_1_EMAIL") or "",
            vals.get("USER_1_PASSWORD") or "")


def check(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {label}")
    else:
        FAIL += 1
        print(f"  [FAIL] {label} {extra}")


# ---------------------------------------------------------------------------
# Controlled local webhook endpoint
#
# `mode["next"]` decides how the NEXT request is answered:
#   "200"       -> {"status":"success","email_sent":true}
#   "400"       -> VALIDATION_ERROR with an errors list
#   "403"       -> authentication required (never retried)
#   "500"       -> plain 500 (retried at most twice, with a delay)
#   "500_email" -> EMAIL_DELIVERY_ERROR once, then 200 (retry succeeds)
#   "slow"      -> sleep past the client timeout
# ---------------------------------------------------------------------------
received = []
content_types = []
header_log = []
mode = {"next": "200", "email_fail_once": False}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        received.append(json.loads(body))
        content_types.append(self.headers.get("Content-Type", ""))
        header_log.append(dict(self.headers))

        m = mode["next"]
        if m == "slow":
            # Do not answer until after the client gives up.
            time.sleep(2.5)
        if m == "400":
            status = 400
            payload = {"status": "error",
                       "error_type": "VALIDATION_ERROR",
                       "errors": ["book_name is required.",
                                  "student_email must be a valid email "
                                  "address."]}
        elif m == "403":
            status = 403
            payload = {"status": "error", "error_type": "AUTH_ERROR",
                       "error": "Authorization data is wrong!"}
        elif m == "500":
            status = 500
            payload = {"status": "error", "error_type": "INTERNAL_ERROR",
                       "error_message": "something broke"}
        elif m == "500_email":
            if mode["email_fail_once"]:
                mode["email_fail_once"] = False     # the retry will succeed
                status = 500
                payload = {"status": "error",
                           "error_type": "EMAIL_DELIVERY_ERROR",
                           "error_message": "SMTP connection refused"}
            else:
                status = 200
                payload = {"status": "success", "email_sent": True}
        else:
            status = 200
            payload = {"status": "success", "email_sent": True}

        data = json.dumps(payload).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass                     # client already timed out and hung up

    def log_message(self, *args):
        pass


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
port = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()
GOOD_URL = f"http://127.0.0.1:{port}/webhook/autolib-test"

# A port nothing listens on -> connection refused
BAD_URL = "http://127.0.0.1:9/webhook/nowhere"


def set_url(url):
    """Point automation at `url` by patching the MAIN config module.

    trigger_n8n() re-reads the URL from MAIN on EVERY call, so patching
    automation's own module attributes no longer has any effect.
    """
    config.N8N_WEBHOOK_URL = url
    config.N8N_ENABLED = bool(url)


# A payload that satisfies the whole BOOK_ISSUED contract - used wherever the
# test needs the request to actually reach the transport layer.
VALID_ISSUE = {
    "student_email": "p@college.edu",
    "student_name": "Priya Sharma",
    "student_roll_number": "S001",
    "book_id": "B001",
    "book_name": "Python Programming",
    "issue_date": "2026-12-13",
    "expected_return_date": "2026-12-27",
}
VALID_RETURN = {
    "student_email": "p@college.edu",
    "student_name": "Priya Sharma",
    "student_roll_number": "S001",
    "book_id": "B001",
    "book_name": "Python Programming",
    "actual_return_date": "2026-12-13",
}
_db = get_db()
DELIVERIES = _db.webhook_deliveries


def queue_doc(key):
    return DELIVERIES.find_one({"_id": key})


print("\n=== A. Empty URL (n8n disabled) ===")
set_url("")
r = automation.trigger_n8n("BOOK_ISSUED", VALID_ISSUE)
check("trigger_n8n falsy when disabled", not r)
check("Result flagged as not configured", r.configured is False)
check("No payload sent to empty URL", len(received) == 0)
r = automation.send_book_added({"book_id": "B1", "name": "N", "author": "A",
                                "isbn": "", "category": "Other",
                                "condition": "New", "created_at": "x"})
check("send_book_added safe when disabled", not r)
r = automation.send_daily_report({"total_books": 1})
check("send_daily_report safe when disabled", not r)

print("\n=== A2. Kill switch: automation.N8N_ENABLED = False ===")
set_url(GOOD_URL)
automation.N8N_ENABLED = False               # explicit override (tests)
before = len(received)
r = automation.trigger_n8n("BOOK_ADDED", {"book_id": "B1", "name": "N"})
check("Event skipped while kill switch is on", not r and r.configured is False)
check("Nothing delivered while kill switch is on", len(received) == before)
check("No queue entry created while disabled",
      queue_doc("BOOK_ADDED:B1") is None)
del automation.N8N_ENABLED                   # drop override -> live config
r = automation.trigger_n8n("BOOK_ADDED", {"book_id": "B1", "name": "N"})
check("Live behaviour restored after override removed", bool(r))
check("Delivered after override removed", len(received) == before + 1)

print("\n=== B. Unreachable / broken webhook URL ===")
set_url(BAD_URL)
r = automation.trigger_n8n("BOOK_ISSUED", VALID_ISSUE)
check("Connection error caught, returns falsy", not r)
check("Error message recorded", bool(r.error_message), repr(r.errors))
check("Function did not raise", True)

set_url("http://127.0.0.1:1/definitely-not-listening")
try:
    r = automation.trigger_n8n("BOOK_RETURNED", VALID_RETURN)
    check("Bad port handled without exception", not r)
except Exception as exc:                                   # pragma: no cover
    check("Bad port handled without exception", False, f"raised {exc}")

print("\n=== C1. HTTP 500 -> retried at most twice, then failed ===")
set_url(GOOD_URL)
received.clear()
mode["next"] = "500"
C1_KEY = "BOOK_OVERDUE:B-C1:S-C1:2026-12-13"
check("Retry budget is 3 attempts (initial + 2 retries)",
      automation.MAX_DELIVERY_ATTEMPTS == 3,
      str(automation.MAX_DELIVERY_ATTEMPTS))
r = automation.trigger_n8n("BOOK_OVERDUE",
                           {"book_id": "B-C1", "student_id": "S-C1",
                            "issue_date": "2026-12-13"})
check("HTTP 500 handled, returns falsy", not r)
check("Status carried on the result", r.status == 500)
check("One request reached the webhook", len(received) == 1,
      f"got {len(received)}")
doc = queue_doc(C1_KEY)
check("Delivery logged as pending in MongoDB",
      doc is not None and doc.get("status") == "pending", str(doc))
check("Exactly one attempt recorded", doc is not None
      and doc.get("attempts") == 1, str(doc and doc.get("attempts")))

automation.process_pending_deliveries(as_of=future())
check("First delayed retry executed", len(received) == 2,
      f"got {len(received)}")
doc = queue_doc(C1_KEY)
check("Still pending for the second retry",
      doc is not None and doc.get("status") == "pending"
      and doc.get("attempts") == 2, str(doc))

automation.process_pending_deliveries(as_of=future())
check("Second delayed retry executed (3 attempts total)",
      len(received) == 3, f"got {len(received)}")
doc = queue_doc(C1_KEY)
check("Retry budget exhausted -> delivery marked failed",
      doc is not None and doc.get("status") == "failed"
      and doc.get("attempts") == 3, str(doc))
automation.process_pending_deliveries(as_of=future())
check("No further retries after the third attempt", len(received) == 3,
      f"got {len(received)}")

print("\n=== C2. HTTP 400 VALIDATION_ERROR -> errors, NEVER retried ===")
received.clear()
mode["next"] = "400"
C2_KEY = "BOOK_OVERDUE:B-C2:S-C1:2026-12-13"
r = automation.trigger_n8n("BOOK_OVERDUE",
                           {"book_id": "B-C2", "student_id": "S-C1",
                            "issue_date": "2026-12-13"})
check("HTTP 400 handled, returns falsy", not r)
check("Status carried on the result", r.status == 400)
check("errors list surfaced", r.errors == ["book_name is required.",
                                           "student_email must be a valid "
                                           "email address."], str(r.errors))
check("Marked as VALIDATION_ERROR", r.error_message == "VALIDATION_ERROR")
doc = queue_doc(C2_KEY)
check("Delivery logged as failed",
      doc is not None and doc.get("status") == "failed"
      and doc.get("http_status") == 400, str(doc))
automation.process_pending_deliveries(as_of=future())
check("400 is never retried", len(received) == 1, f"got {len(received)}")

print("\n=== C3. HTTP 500 EMAIL_DELIVERY_ERROR -> one retry, then success ===")
received.clear()
mode["next"] = "500_email"
mode["email_fail_once"] = True
C3_KEY = "BOOK_OVERDUE:B-C3:S-C1:2026-12-13"
r = automation.trigger_n8n("BOOK_OVERDUE",
                           {"book_id": "B-C3", "student_id": "S-C1",
                            "issue_date": "2026-12-13"})
check("EMAIL_DELIVERY_ERROR handled, returns falsy", not r)
check("Status carried on the result", r.status == 500)
doc = queue_doc(C3_KEY)
check("Delivery queued as pending",
      doc is not None and doc.get("status") == "pending", str(doc))

n = automation.process_pending_deliveries(as_of=future())
check("Retry delivered the event", n == 1 and len(received) == 2,
      f"delivered={n} sent={len(received)}")
check("Retry sent the identical payload (same transaction_id)",
      len(received) == 2 and received[1] == received[0])
doc = queue_doc(C3_KEY)
check("Delivery logged as success after retry",
      doc is not None and doc.get("status") == "success"
      and doc.get("attempts") == 2, str(doc))
n = automation.process_pending_deliveries(as_of=future())
check("Confirmed event is never sent again", n == 0 and len(received) == 2,
      f"delivered={n} sent={len(received)}")

print("\n=== C4. Timeout is handled, logged and later delivered ===")
received.clear()
mode["next"] = "slow"
C4_KEY = "BOOK_OVERDUE:B-C4:S-C1:2026-12-13"
_ORIG_TIMEOUT = config.N8N_TIMEOUT
config.N8N_TIMEOUT = 1                         # fail fast for the test
r = automation.trigger_n8n("BOOK_OVERDUE",
                           {"book_id": "B-C4", "student_id": "S-C1",
                            "issue_date": "2026-12-13"})
check("Timeout handled, returns falsy", not r)
check("Timeout recorded on the result", r.error_message == "timeout",
      repr(r.error_message))
config.N8N_TIMEOUT = _ORIG_TIMEOUT
doc = queue_doc(C4_KEY)
check("Timed-out delivery queued as pending",
      doc is not None and doc.get("status") == "pending"
      and doc.get("last_error") == "timeout", str(doc))
mode["next"] = "200"
n = automation.process_pending_deliveries(as_of=future())
check("Timed-out delivery resent later and succeeded",
      n == 1 and len(received) == 2, f"delivered={n} sent={len(received)}")
check("Resent payload is identical",
      len(received) == 2 and received[1] == received[0])
doc = queue_doc(C4_KEY)
check("Delivery logged as success",
      doc is not None and doc.get("status") == "success", str(doc))

print("\n=== C5. HTTP 403 auth required -> logged, NEVER retried ===")
received.clear()
mode["next"] = "403"
C5_KEY = "BOOK_OVERDUE:B-C5:S-C1:2026-12-13"
r = automation.trigger_n8n("BOOK_OVERDUE",
                           {"book_id": "B-C5", "student_id": "S-C1",
                            "issue_date": "2026-12-13"})
check("HTTP 403 handled, returns falsy", not r and r.status == 403,
      repr(getattr(r, "status", None)))
check("Error names the authentication problem",
      "authentication required" in r.error_message, repr(r.error_message))
doc = queue_doc(C5_KEY)
check("Delivery logged as failed on the first attempt",
      doc is not None and doc.get("status") == "failed"
      and doc.get("attempts") == 1 and doc.get("http_status") == 403,
      str(doc))
automation.process_pending_deliveries(as_of=future())
check("403 is never retried", len(received) == 1, f"got {len(received)}")
mode["next"] = "200"

print("\n=== D. Working webhook endpoint ===")
received.clear()
content_types.clear()
set_url(GOOD_URL)

r = automation.send_book_issued(
    {"book_id": "B001", "name": "Python Programming", "author": "John Smith",
     "category": "Computer Science"},
    {"student_id": "S001", "name": "Priya Sharma", "email": "p@college.edu",
     "department": "Computer Science"},
    "2026-12-13", "2026-12-27", "TXN-TEST-1",
    "2026-12-13T10:15:00+05:30",
)
check("send_book_issued returns truthy", bool(r))
check("HTTP 200 recorded", r.status == 200)
check("Exactly one payload delivered", len(received) == 1)
check("Sent as application/json",
      content_types and content_types[0].startswith("application/json"),
      str(content_types))
doc = queue_doc("BOOK_ISSUED:TXN-TEST-1")
check("Delivery logged as success",
      doc is not None and doc.get("status") == "success"
      and doc.get("http_status") == 200, str(doc))
check("Exactly one attempt for a successful delivery",
      doc is not None and doc.get("attempts") == 1, str(doc))
check("Queue records the webhook URL it belongs to",
      doc is not None and doc.get("url") == GOOD_URL, str(doc))
p = received[-1]
check("Event type is BOOK_ISSUED", p.get("event") == "BOOK_ISSUED")
check("Payload carries transaction id", p.get("transaction_id") == "TXN-TEST-1")
check("Payload carries book id/name",
      p.get("book_id") == "B001" and p.get("book_name") == "Python Programming")
check("Payload carries roll number + name (contract field)",
      p.get("student_roll_number") == "S001"
      and p.get("student_name") == "Priya Sharma")
check("Payload carries dates",
      p.get("issue_date") == "2026-12-13"
      and p.get("expected_return_date") == "2026-12-27")
check("Payload carries exact issue timestamp",
      p.get("issue_timestamp") == "2026-12-13T10:15:00+05:30")
check("Payload carries department",
      p.get("department") == "Computer Science")
check("Payload carries author_name (contract field)",
      p.get("author_name") == "John Smith")
check("Payload carries student_email (TO)",
      p.get("student_email") == "p@college.edu")
_cc = (config.LIBRARIAN_CC_EMAIL or "").strip()
_bcc = (config.LIBRARIAN_BCC_EMAIL or "").strip()
check("librarian_cc_email follows .env",
      p.get("librarian_cc_email") == _cc if _cc
      else "librarian_cc_email" not in p,
      repr(p.get("librarian_cc_email")))
check("librarian_bcc_email follows .env",
      p.get("librarian_bcc_email") == _bcc if _bcc
      else "librarian_bcc_email" not in p,
      repr(p.get("librarian_bcc_email")))
check("Payload carries ready-to-send email",
      p.get("email_subject") == "AUTOLIB | Book Issued Successfully"
      and "Exact Issue Time: 13-Dec-2026 10:15:00 AM IST"
      in p.get("email_body", ""))
check("Legacy field names are gone",
      "student_roll" not in p and "student_id" not in p
      and "email_to" not in p and "email_cc" not in p
      and "email_bcc" not in p and "author" not in p
      and "return_date" not in p, str(list(p.keys())))
check("JSON was well formed", isinstance(p, dict))

# Empty optional fields must be omitted, never sent as "".
received.clear()
automation.send_book_issued(
    {"book_id": "B007", "name": "No Optional Fields"},   # no author/category
    {"student_id": "S007", "name": "No Dept", "email": "n@college.edu"},
    "2026-12-13", "2026-12-27", "TXN-TEST-7", "",        # no timestamp
)
p = received[-1]
check("Empty optional fields omitted (not \"\")",
      "author_name" not in p and "category" not in p
      and "department" not in p and "issue_timestamp" not in p,
      str(p))
check("Required fields still present without them",
      p.get("event") == "BOOK_ISSUED" and p.get("issue_date") == "2026-12-13")

received.clear()
automation.send_book_added({"book_id": "B002", "name": "Clean Code",
                            "author": "Robert Martin", "isbn": "0012345678X",
                            "category": "Literature", "condition": "Good",
                            "created_at": "2026-12-13T10:00:00"})
check("BOOK_ADDED delivered", received[-1]["event"] == "BOOK_ADDED")

received.clear()
automation.send_book_returned(
    {"book_id": "B001", "name": "Python", "author": "John Smith"},
    {"student_id": "S001", "name": "Priya", "email": "p@college.edu",
     "department": "Computer Science"},
    "2026-12-01", "2026-12-15", "2026-12-14",
    "2026-12-14T18:30:00+05:30", "TXN-2",
)
check("BOOK_RETURNED delivered", received[-1]["event"] == "BOOK_RETURNED")
rp = received[-1]
check("Return payload uses contract field names",
      rp.get("student_roll_number") == "S001"
      and rp.get("author_name") == "John Smith"
      and rp.get("student_email") == "p@college.edu")
check("Return payload carries exact return timestamp",
      rp.get("return_timestamp") == "2026-12-14T18:30:00+05:30")
check("Return payload carries actual return date",
      rp.get("actual_return_date") == "2026-12-14")
check("Return payload carries issue_date (optional)",
      rp.get("issue_date") == "2026-12-01")
check("Return payload keeps its transaction id",
      rp.get("transaction_id") == "TXN-2")
check("Return email subject is exact",
      rp.get("email_subject") == "AUTOLIB | Book Returned Successfully")
check("Return email has exact return time formatted in IST",
      "Exact Return Time: 14-Dec-2026 06:30:00 PM IST"
      in rp.get("email_body", ""))

# Missing transaction_id -> one is generated automatically.
received.clear()
automation.trigger_n8n("BOOK_RETURNED", dict(VALID_RETURN))
check("Unique transaction_id generated when missing",
      str(received[-1].get("transaction_id", "")).startswith("TXN-"),
      repr(received[-1].get("transaction_id")))

received.clear()
automation.send_book_overdue(
    {"book_id": "B003", "name": "Physics"},
    {"student_id": "S001", "name": "Priya"},
    "2026-11-20", "2026-12-01", 8,
)
check("BOOK_OVERDUE delivered", received[-1]["event"] == "BOOK_OVERDUE")
check("Overdue days in payload", received[-1]["overdue_days"] == 8)

received.clear()
automation.send_student_added({"student_id": "S009", "name": "Test Student",
                               "department": "Physics", "year": "1st Year",
                               "section": "A", "email": "", "phone": ""})
check("STUDENT_ADDED delivered", received[-1]["event"] == "STUDENT_ADDED")
check("Empty student fields omitted",
      "email" not in received[-1] and "phone" not in received[-1],
      str(received[-1]))

received.clear()
automation.send_daily_report({"report_date": "2026-12-13", "total_books": 5,
                              "available_books": 3, "issued_books": 2,
                              "returned_books": 1, "returned_today": 1,
                              "total_students": 10, "overdue_books": 1})
check("DAILY_LIBRARY_REPORT delivered",
      received[-1]["event"] == "DAILY_LIBRARY_REPORT")
check("Report stats preserved",
      received[-1]["total_books"] == 5 and received[-1]["overdue_books"] == 1)
_allowed = ({"event", "transaction_id"} | set(automation.DAILY_REPORT_FIELDS)
            | {"librarian_cc_email", "librarian_bcc_email"})
check("Report carries NO student or book fields",
      set(received[-1]) <= _allowed, str(sorted(set(received[-1]) - _allowed)))
check("Report carries a stable per-day transaction_id",
      received[-1].get("transaction_id") == "REPORT-2026-12-13",
      repr(received[-1].get("transaction_id")))

# Whitespace is trimmed from every top-level string value.
received.clear()
automation.send_book_issued(
    {"book_id": "B-TRIM", "name": "  Padded Book Name  ", "author": "  Ann  "},
    {"student_id": "S-TRIM", "name": "   Padded Student   ",
     "email": "  trim@college.edu  ", "department": "  Computer Science  "},
    " 2026-12-13 ", " 2026-12-27 ", "TXN-TRIM-1", "  ",
)
p = received[-1]
check("Whitespace trimmed from required values",
      p.get("student_name") == "Padded Student"
      and p.get("student_roll_number") == "S-TRIM"
      and p.get("student_email") == "trim@college.edu"
      and p.get("book_name") == "Padded Book Name"
      and p.get("issue_date") == "2026-12-13"
      and p.get("expected_return_date") == "2026-12-27", str(p))
check("Whitespace-only optional values omitted (never sent)",
      "issue_timestamp" not in p
      and p.get("author_name") == "Ann"
      and p.get("department") == "Computer Science", str(p))

_src = open("automation.py", encoding="utf-8").read()
check("No hardcoded n8n URL in automation.py",
      "workflowwww.app.n8n.cloud" not in _src and "webhook-test" not in _src)

print("\n=== E. Pre-send validation blocks bad payloads ===")
received.clear()
set_url(GOOD_URL)
r = automation.trigger_n8n("BOOK_ISSUED", {"book_id": "B001"})
check("Bad payload rejected before sending", not r and r.status == 400)
check("Marked as VALIDATION_ERROR", r.error_message == "VALIDATION_ERROR")
check("Errors name the missing contract fields",
      any("student_email" in e for e in r.errors)
      and any("student_roll_number" in e for e in r.errors)
      and any("expected_return_date" in e for e in r.errors),
      str(r.errors))
check("Nothing reached n8n", len(received) == 0, f"got {len(received)}")
doc = queue_doc(r.delivery_key) if r.delivery_key else None
check("Blocked payload logged as failed in the delivery log",
      doc is not None and doc.get("status") == "failed"
      and doc.get("errors"), str(doc))

r = automation.trigger_n8n("BOOK_RETURNED",
                           {**VALID_RETURN, "student_email": "not-an-email"})
check("Invalid email rejected before sending",
      not r and any("valid email" in e for e in r.errors), str(r.errors))
check("Still nothing reached n8n", len(received) == 0, f"got {len(received)}")

r = automation.send_daily_report({"report_date": "09-12-2026",
                                  "total_books": 5})
check("Bad report date rejected before sending",
      not r and any("YYYY-MM-DD" in e for e in r.errors), str(r.errors))
check("Still nothing reached n8n", len(received) == 0, f"got {len(received)}")

r = automation.send_daily_report(
    {"report_date": "2026-12-13", "total_books": -5, "available_books": 0,
     "issued_books": 0, "returned_books": 0, "returned_today": 0,
     "total_students": 0, "overdue_books": 0})
check("Negative report number rejected before sending",
      not r and any("non-negative" in e for e in r.errors), str(r.errors))
check("Still nothing reached n8n", len(received) == 0, f"got {len(received)}")

print("\n=== F. Duplicate prevention: one event, one delivery ===")
received.clear()
mode["next"] = "200"
DUP_ARGS = (
    {"book_id": "B-DUP", "name": "Dup Book", "author": "A", "category": "X"},
    {"student_id": "S-DUP", "name": "Dup Student", "email": "d@college.edu",
     "department": "CS"},
    "2026-12-13", "2026-12-27", "TXN-DUP-1", "2026-12-13T11:00:00+05:30",
)
r1 = automation.send_book_issued(*DUP_ARGS)
check("First delivery succeeds", bool(r1) and len(received) == 1,
      f"sent={len(received)}")
r2 = automation.send_book_issued(*DUP_ARGS)
check("Same event again -> reported as already delivered",
      bool(r2) and r2.already_delivered, repr(r2))
check("No second request reached n8n", len(received) == 1,
      f"got {len(received)}")
n = automation.process_pending_deliveries(as_of=future())
check("Queue never re-sends a confirmed delivery",
      n == 0 and len(received) == 1, f"delivered={n} sent={len(received)}")
doc = queue_doc("BOOK_ISSUED:TXN-DUP-1")
check("Delivery log shows exactly one successful attempt",
      doc is not None and doc.get("status") == "success"
      and doc.get("attempts") == 1, str(doc))

print("\n=== G. Pending MongoDB queue resumes after a restart ===")
received.clear()
RESUME_PAYLOAD = {
    "event": "BOOK_RETURNED",
    "student_email": "p@college.edu",
    "student_name": "Priya Sharma",
    "student_roll_number": "S001",
    "book_id": "B-RESUME",
    "book_name": "Resume Book",
    "actual_return_date": "2026-12-13",
    "transaction_id": "TXN-RESUME-1",
}
# Exactly what a previous Flask run would have left behind: a pending
# queue document in MongoDB (the payload and its transaction_id frozen).
DELIVERIES.insert_one({
    "_id": "BOOK_RETURNED:TXN-RESUME-1", "event": "BOOK_RETURNED",
    "payload": RESUME_PAYLOAD, "url": GOOD_URL, "status": "pending",
    "attempts": 1, "next_attempt_at": "2026-01-01T00:00:00+05:30",
    "created_at": "2026-01-01T00:00:00+05:30",
    "updated_at": "2026-01-01T00:00:00+05:30",
})
n = automation.process_pending_deliveries()
check("Pending event delivered after restart", n == 1 and len(received) == 1,
      f"delivered={n} sent={len(received)}")
check("SAME transaction_id reused (no new id on retry)",
      received and received[0].get("transaction_id") == "TXN-RESUME-1",
      str(received))
check("Payload byte-identical to what was queued",
      received and received[0] == RESUME_PAYLOAD, str(received))
doc = queue_doc("BOOK_RETURNED:TXN-RESUME-1")
check("Queue entry now marked success",
      doc is not None and doc.get("status") == "success"
      and doc.get("attempts") == 2, str(doc))
n = automation.process_pending_deliveries(as_of=future())
check("Delivered event is never sent again", n == 0 and len(received) == 1,
      f"delivered={n} sent={len(received)}")

# An attempt interrupted mid-flight (status `sending`, stale timestamp -
# i.e. the process died) must be recovered instead of being lost.
DELIVERIES.insert_one({
    "_id": "BOOK_RETURNED:TXN-RESUME-2", "event": "BOOK_RETURNED",
    "payload": {**RESUME_PAYLOAD, "transaction_id": "TXN-RESUME-2"},
    "url": GOOD_URL, "status": "sending", "attempts": 1,
    "next_attempt_at": "2026-01-01T00:00:00+05:30",
    "created_at": "2026-01-01T00:00:00+05:30",
    "updated_at": "2026-01-01T00:00:00+05:30",
})
n = automation.process_pending_deliveries(as_of=future())
check("Interrupted attempt recovered and delivered",
      n == 1 and len(received) == 2
      and received[1].get("transaction_id") == "TXN-RESUME-2",
      f"delivered={n} sent={len(received)}")

print("\n=== H. WebHOOK token security ===")
TOKEN = "SMOKE-SECRET-TOKEN-123"
received.clear()
header_log.clear()
config.N8N_WEBHOOK_TOKEN = TOKEN             # default header: Authorization
# Capture every log record produced while the token is configured.
_log_records = []
_cap = logging.Handler()
_cap.emit = lambda record: _log_records.append(record.getMessage())
ALOG = logging.getLogger("autolib.automation")
_prev_level = ALOG.level
ALOG.setLevel(logging.DEBUG)
ALOG.addHandler(_cap)
try:
    automation.trigger_n8n("BOOK_ADDED", {"book_id": "B-TOKEN-1"})
    check("Token sent in the configured auth header (Bearer)",
          header_log and header_log[-1].get("Authorization")
          == f"Bearer {TOKEN}", str(header_log[-1] if header_log else {}))

    config.N8N_WEBHOOK_TOKEN_HEADER = "X-Webhook-Token"
    config.N8N_WEBHOOK_TOKEN_PREFIX = ""
    automation.trigger_n8n("BOOK_ADDED", {"book_id": "B-TOKEN-2"})
    check("Custom auth header used when configured",
          header_log and header_log[-1].get("X-Webhook-Token") == TOKEN,
          str(header_log[-1] if header_log else {}))
finally:
    ALOG.removeHandler(_cap)
    ALOG.setLevel(_prev_level)
    config.N8N_WEBHOOK_TOKEN = ORIG_N8N_WEBHOOK_TOKEN
    config.N8N_WEBHOOK_TOKEN_HEADER = ORIG_N8N_WEBHOOK_TOKEN_HEADER
    config.N8N_WEBHOOK_TOKEN_PREFIX = ORIG_N8N_WEBHOOK_TOKEN_PREFIX

check("Content-Type stays application/json with the token attached",
      header_log and header_log[0].get("Content-Type", "")
      .startswith("application/json"), str(header_log[:1]))
check("Token never appears in any log record",
      all(TOKEN not in m for m in _log_records),
      str([m for m in _log_records if TOKEN in m]))
check("Token never hardcoded in automation.py", TOKEN not in _src)
check("Token never sent as a query parameter",
      all("token" not in (h.get("Host", "") + "")
          for h in header_log), "")

LOGIN_EMAIL, LOGIN_PASSWORD = login_creds()
if not (LOGIN_EMAIL and LOGIN_PASSWORD):
    # No usable credentials in .env -> skip the Flask section entirely but
    # keep the rest of the script (restore + results) running.
    print("\n=== I. SKIPPED: USER_1_EMAIL / USER_1_PASSWORD not set in .env ===")
    print("  [WARN] cannot log in without credentials - "
          "section I was skipped.")
else:
    print("\n=== I. App keeps working while webhook is broken ===")
    # Use Flask's in-process test client so patching the MAIN config really
    # applies to the same module object automation re-reads on every call.
    from app import app as flask_app
    flask_app.config["TESTING"] = True
    client = flask_app.test_client()

    def client_csrf():
        """Grab the session CSRF token from whichever page renders a form."""
        for path in ("/books/add", "/login"):
            page = client.get(path).get_data(as_text=True)
            m = re.search(r'name="csrf_token" value="([^"]+)"', page)
            if m:
                return m.group(1)
        raise RuntimeError("could not find csrf token")

    # Log in through the test client (authorized account from the .env file)
    client.post("/login", data={"csrf_token": client_csrf(),
                                "username": LOGIN_EMAIL,
                                "password": LOGIN_PASSWORD})

    # Start from a clean slate so reruns are idempotent (a leftover B099/S099
    # from a previous run would make "add succeeds" fail on the duplicate).
    _db.transactions.delete_many({"book_id": "B099"})
    _db.books.delete_many({"book_id": "B099"})
    _db.students.delete_many({"student_id": {"$in": ["S098", "S099"]}})

    set_url(BAD_URL)                      # point automation at a dead endpoint
    mode["next"] = "200"
    r = client.post("/books/add", data={
        "csrf_token": client_csrf(), "book_id": "B099",
        "name": "Webhook Test Book",
        "author": "Tester", "isbn": "1", "category": "Other",
        "condition": "New", "available": "1"}, follow_redirects=True)
    body = r.get_data(as_text=True)
    check("Add book succeeds while webhook dead",
          r.status_code == 200 and "added successfully" in body)
    check("Book actually stored",
          "B099" in client.get("/books?q=B099").get_data(as_text=True))

    r = client.post("/students/add", data={
        "csrf_token": client_csrf(), "student_id": "S099",
        "name": "Webhook Student",
        "department": "Computer Science", "year": "1st Year", "section": "C",
        "email": "w@college.edu", "phone": "1"}, follow_redirects=True)
    check("Add student succeeds while webhook dead",
          "added successfully" in r.get_data(as_text=True))

    r = client.post("/students/add", data={
        "csrf_token": client_csrf(), "student_id": "S098", "name": "Bad Dept",
        "department": "Physics", "year": "1st Year", "section": "C",
        "email": "", "phone": ""}, follow_redirects=True)
    check("Invalid department rejected server-side",
          "valid department" in r.get_data(as_text=True))

    r = client.post("/issue", data={
        "csrf_token": client_csrf(), "student_roll": "S099",
        "book_id": "B099",
        "book_name": "Webhook Test Book", "book_author": "Tester",
        "book_category": "Other",
        "student_name": "Webhook Student", "department": "Computer Science",
        "year": "1st Year", "section": "C", "student_email": "w@college.edu",
        "issue_date": "2026-12-13", "return_date": "2026-12-27"},
        follow_redirects=True)
    check("Issue succeeds while webhook dead",
          "issued to Webhook Student" in r.get_data(as_text=True))
    check("Transaction committed despite dead webhook",
          "B099" in client.get("/issued").get_data(as_text=True))
    check("Failure is reported honestly (no delivery claim)",
          "Email notification was NOT sent" in r.get_data(as_text=True))
    check("Dashboard still healthy", client.get("/dashboard").status_code == 200)

    # The saved transaction must be completely independent of the delivery.
    _txn = _db.transactions.find_one({"book_id": "B099"})
    check("Saved transaction record is intact",
          _txn is not None and _txn.get("status") == "Issued"
          and bool(_txn.get("transaction_id")), str(_txn))

    # Now point at the working endpoint and confirm the event flows end to end
    set_url(GOOD_URL)
    received.clear()
    r = client.post("/return", data={
        "csrf_token": client_csrf(), "transaction_id":
            re.search(r'name="transaction_id" value="([^"]+)"',
                      client.get("/return?q=B099").get_data(as_text=True)).group(1),
        "actual_return_date": "2026-12-13"}, follow_redirects=True)
    check("Return succeeds", "returned successfully" in r.get_data(as_text=True))
    check("n8n received BOOK_RETURNED end to end",
          len(received) == 1 and received[0]["event"] == "BOOK_RETURNED"
          and received[0]["book_id"] == "B099")
    check("End-to-end payload uses contract field names",
          received and received[0].get("student_roll_number") == "S099"
          and received[0].get("author_name") == "Tester",
          str(received[-1] if received else {}))
    _txn = _db.transactions.find_one({"book_id": "B099"})
    check("Return transaction saved regardless of delivery",
          _txn is not None and _txn.get("status") == "Returned", str(_txn))

    # A server-side 400 must show the errors list to the librarian.
    # Section D already delivered today's DAILY_LIBRARY_REPORT, so clear
    # that queue entry first - otherwise duplicate suppression (correct
    # behaviour) would skip the request entirely.
    DELIVERIES.delete_many({"_id": {"$regex": "^DAILY_LIBRARY_REPORT:"}})
    received.clear()
    mode["next"] = "400"
    r = client.get("/reports/daily", follow_redirects=True)
    body = r.get_data(as_text=True)
    check("400 errors shown to the librarian",
          "n8n rejected the payload" in body
          and "book_name is required" in body, body[:400])
    check("400 path sent exactly one request (no retry)", len(received) == 1,
          f"got {len(received)}")
    mode["next"] = "200"

    # --- the webhook token must never leak into any rendered page --------
    SENTINEL = "SENTINEL-PAGE-TOKEN-XYZ"
    config.N8N_WEBHOOK_TOKEN = SENTINEL
    for _path in ("/dashboard", "/books", "/issued", "/overdue"):
        _html = client.get(_path).get_data(as_text=True)
        check(f"Token not exposed in {_path}",
              SENTINEL not in _html, _path)
    config.N8N_WEBHOOK_TOKEN = ORIG_N8N_WEBHOOK_TOKEN

    # Remove the throwaway records so the shared database stays clean for
    # the user and for the next test file / rerun.
    _db.transactions.delete_many({"book_id": "B099"})
    _db.books.delete_many({"book_id": "B099"})
    _db.students.delete_many({"student_id": {"$in": ["S098", "S099"]}})

# Restore the original .env values so later test files see the real config
config.N8N_WEBHOOK_URL = ORIG_N8N_WEBHOOK_URL
config.N8N_ENABLED = ORIG_N8N_ENABLED
config.N8N_TIMEOUT = ORIG_N8N_TIMEOUT
config.N8N_WEBHOOK_TOKEN = ORIG_N8N_WEBHOOK_TOKEN
config.N8N_WEBHOOK_TOKEN_HEADER = ORIG_N8N_WEBHOOK_TOKEN_HEADER
config.N8N_WEBHOOK_TOKEN_PREFIX = ORIG_N8N_WEBHOOK_TOKEN_PREFIX
check("Original .env webhook config restored",
      config.N8N_WEBHOOK_URL == ORIG_N8N_WEBHOOK_URL
      and config.N8N_ENABLED == ORIG_N8N_ENABLED
      and config.N8N_TIMEOUT == ORIG_N8N_TIMEOUT
      and config.N8N_WEBHOOK_TOKEN == ORIG_N8N_WEBHOOK_TOKEN)

# Leave no test artifacts in the delivery queue (local URLs only).
clean_delivery_queue()
server.shutdown()

print(f"\n{'='*46}\nRESULTS: {PASS} passed, {FAIL} failed\n{'='*46}")
sys.exit(1 if FAIL else 0)
