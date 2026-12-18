"""
AUTOLIB - send one sample event of each type to the n8n webhook.

Usage
-----
    python send_sample_events.py               # N8N_WEBHOOK_URL from .env
    python send_sample_events.py --url <URL>   # send somewhere else
    python send_sample_events.py --payloads    # print the JSON only, send nothing

For every event type (BOOK_ISSUED, BOOK_RETURNED, DAILY_LIBRARY_REPORT)
the script prints the transaction_id, the HTTP status code and the
response body returned by the webhook, so the contract can be verified by
hand:

    200 -> {"status": "success", "email_sent": true, ...}
    400 -> {"status": "error", "error_type": "VALIDATION_ERROR",
            "errors": [...]}        (never retried - fix the payload)
    500 -> {"status": "error", "error_type": "EMAIL_DELIVERY_ERROR"}
           (the app itself would retry this with a delay, twice)

The payloads are samples: nothing is written to the library database and
the daily-report counts are read live from MongoDB when it is reachable
(so the numbers in the report are real).  The webhook call itself is
non-blocking - a failure here never touches a saved transaction.
"""

import argparse
import json
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

import MAIN as config
from automation import _auth_headers      # the exact header the app sends

TIMEOUT = 15                              # requests.post(..., timeout=15)


def _day(offset=0):
    """A YYYY-MM-DD date in the configured timezone."""
    tz = ZoneInfo(getattr(config, "TIMEZONE", "Asia/Kolkata"))
    return (datetime.now(tz) + timedelta(days=offset)).strftime("%Y-%m-%d")


def _counts():
    """Live database counts for the daily report (sample numbers if the
    database is unreachable)."""
    fallback = {"total_books": 0, "available_books": 0, "issued_books": 0,
                "returned_books": 0, "returned_today": 0, "total_students": 0,
                "overdue_books": 0}
    try:
        from database import get_db
        db = get_db()
        return {
            "total_books": db.books.count_documents({}),
            "available_books": db.books.count_documents({"available": 1}),
            "issued_books": db.transactions.count_documents(
                {"status": "Issued"}),
            "returned_books": db.transactions.count_documents(
                {"status": "Returned"}),
            "returned_today": db.transactions.count_documents(
                {"status": "Returned", "actual_return_date": _day()}),
            "total_students": db.students.count_documents({}),
            "overdue_books": 0,
        }
    except Exception:
        return fallback


def _recipients():
    """Librarian copies, only when they are configured in .env."""
    extra = {}
    cc = (getattr(config, "LIBRARIAN_CC_EMAIL", "") or "").strip()
    bcc = (getattr(config, "LIBRARIAN_BCC_EMAIL", "") or "").strip()
    if cc:
        extra["librarian_cc_email"] = cc
    if bcc:
        extra["librarian_bcc_email"] = bcc
    return extra


def sample_payloads():
    """One well-formed payload per event type, all fields top level."""
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    recipients = _recipients()

    issued = {
        "event": "BOOK_ISSUED",
        "transaction_id": f"TXN-SAMPLE-ISSUE-{stamp}",
        "student_email": "student@example.com",
        "student_name": "Sample Student",
        "student_roll_number": "SAMPLE001",
        "book_id": "SAMPLE-BOOK-001",
        "book_name": "Sample Book Title",
        "issue_date": _day(),
        "expected_return_date": _day(14),
        "department": "Computer Science",
        "author_name": "Sample Author",
        **recipients,
    }

    returned = {
        "event": "BOOK_RETURNED",
        "transaction_id": f"TXN-SAMPLE-RETURN-{stamp}",
        "student_email": "student@example.com",
        "student_name": "Sample Student",
        "student_roll_number": "SAMPLE001",
        "book_id": "SAMPLE-BOOK-001",
        "book_name": "Sample Book Title",
        "issue_date": _day(-14),
        "expected_return_date": _day(),
        "actual_return_date": _day(),
        "department": "Computer Science",
        "author_name": "Sample Author",
        **recipients,
    }

    report = {
        "event": "DAILY_LIBRARY_REPORT",
        "transaction_id": f"REPORT-{_day()}",
        "report_date": _day(),
        **_counts(),
        **recipients,
    }

    return [issued, returned, report]


def send(url, payload):
    """POST one payload as JSON and print the outcome.

    Returns True when the webhook answered HTTP 200.  Never raises: a
    timeout or connection error is printed and the next event is tried.
    """
    event = payload.get("event")
    txn = payload.get("transaction_id")
    print(f"\n--- {event}  (transaction_id: {txn})")
    print(f"    POST {url}")
    print(f"    payload: {json.dumps(payload)}")
    try:
        response = requests.post(url, json=payload, headers=_auth_headers(),
                                 timeout=TIMEOUT)
    except requests.exceptions.Timeout:
        print("    ERROR: no response within "
              f"{TIMEOUT}s (timeout)")
        return False
    except requests.exceptions.RequestException as exc:
        print(f"    ERROR: connection failed: {exc}")
        return False

    print(f"    status : {response.status_code}")
    body = response.text or ""
    try:
        body = json.dumps(response.json(), indent=2)
    except ValueError:
        pass
    print(f"    body   : {body}")
    return response.status_code == 200


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Send one sample event of each type to the n8n webhook.")
    parser.add_argument("--url", default=None,
                        help="override N8N_WEBHOOK_URL from .env")
    parser.add_argument("--payloads", action="store_true",
                        help="print the sample payloads without sending")
    args = parser.parse_args(argv)

    url = (args.url or getattr(config, "N8N_WEBHOOK_URL", "") or "").strip()
    payloads = sample_payloads()

    if args.payloads:
        for payload in payloads:
            print(json.dumps(payload, indent=2))
        return 0

    if not url:
        print("N8N_WEBHOOK_URL is not set - nothing to send.")
        return 1

    print(f"Sending {len(payloads)} sample events to {url} "
          f"(timeout {TIMEOUT}s)")
    results = [send(url, payload) for payload in payloads]
    ok = sum(results)
    print(f"\n{ok}/{len(results)} events accepted with HTTP 200")
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
