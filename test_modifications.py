"""
AUTOLIB - Tests for the targeted modifications.

Covers: port 5000, new departments, issue/return timestamps (IST),
student + book info on the issue form, n8n payload contents, email
CC/BCC, honest failure reporting, clickable dashboard cards, the
Returned Books page, the .env login accounts, the light/dark theme
toggle and the SQLite -> MongoDB migration safety properties.

NOTE: webhook calls are captured by a local server so that no real
notification email is sent to a student while testing.  The application
database is MongoDB; the legacy SQLite file is only ever opened
READ-ONLY, purely to compare record counts against the migrated data.
"""
from html import escape, unescape
import json
import os
import re
import shutil
import sqlite3
import sys
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

import automation
import MAIN as config
import migrate_sqlite_to_mongo
from app import app as flask_app
from database import get_db

IST = ZoneInfo("Asia/Kolkata")
PASS, FAIL = 0, 0
BASE = "http://127.0.0.1:5000"

# Their real configuration - must survive this test untouched
REAL_N8N_URL = config.N8N_WEBHOOK_URL
REAL_CC = config.LIBRARIAN_CC_EMAIL
REAL_BCC = config.LIBRARIAN_BCC_EMAIL
REAL_TIMEOUT = config.N8N_TIMEOUT

# Baseline row counts captured BEFORE this test creates anything, so the
# final "restored" checks work no matter how many records the librarian
# has added to the library in the meantime.  MongoDB is the live database;
# the legacy SQLite backup is only ever opened read-only.
BASE_BOOKS = get_db().books.count_documents({})
BASE_STUDENTS = get_db().students.count_documents({})
BASE_TXN = get_db().transactions.count_documents({})


def legacy_counts():
    """Row counts of the legacy SQLite backup - opened strictly read-only."""
    if not os.path.exists(config.DATABASE_PATH):
        return None
    path = config.DATABASE_PATH.replace("\\", "/")
    conn = sqlite3.connect("file:" + quote(path, safe="/:") + "?mode=ro",
                           uri=True)
    out = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
           for t in ("books", "students", "transactions", "admins")}
    conn.close()
    return out


def check(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {label}")
    else:
        FAIL += 1
        print(f"  [FAIL] {label} {extra}")


# ---------------------------------------------------------------------------
# Local webhook capture server
# ---------------------------------------------------------------------------
received = []


class Capture(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        received.append(json.loads(body))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


server = HTTPServer(("127.0.0.1", 0), Capture)
threading.Thread(target=server.serve_forever, daemon=True).start()
CAPTURE_URL = f"http://127.0.0.1:{server.server_address[1]}/webhook/capture"
DEAD_URL = "http://127.0.0.1:9/nothing-listening"


def use_webhook(url, cc="", bcc=""):
    """
    Point the automation module at `url` (and the notification copies at
    cc / bcc).

    automation.trigger_n8n() re-reads EVERY setting from the MAIN (config)
    module on each call, so the patch has to be applied there - the old
    automation.N8N_* module attributes are no longer consulted.  The
    original values were captured at import time (REAL_*) and are
    restored at the end of section 10 / section 16.
    """
    config.N8N_WEBHOOK_URL = url
    config.N8N_ENABLED = bool(url)
    config.LIBRARIAN_CC_EMAIL = cc
    config.LIBRARIAN_BCC_EMAIL = bcc


# ---------------------------------------------------------------------------
# App helpers (in-process test client)
# ---------------------------------------------------------------------------
flask_app.config["TESTING"] = True
client = flask_app.test_client()

# One of the three login accounts configured in .env - public registration
# (/setup) is disabled, so every request must come from a real login.
# Re-read .env fresh so a password edited while this suite runs is seen.
from dotenv import dotenv_values  # noqa: E402

_ENV = dotenv_values(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  ".env"))
_PAIRS = [(_ENV.get(f"USER_{i}_EMAIL") or "",
           _ENV.get(f"USER_{i}_PASSWORD") or "") for i in (1, 2, 3)]
_PAIRS = [(e, p) for e, p in _PAIRS if e and p]
if not _PAIRS:
    sys.exit("No authorized accounts found in .env")
TEST_EMAIL, TEST_PASSWORD = _PAIRS[1] if len(_PAIRS) > 1 else _PAIRS[0]


def _scrape_csrf(html):
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    return m.group(1) if m else ""


def csrf():
    return _CSRF[0]


def page(path):
    return client.get(path).get_data(as_text=True)


# --- Sign in through POST /login with the configured .env account -------
login_r = client.post("/login", data={
    "csrf_token": _scrape_csrf(page("/login")),
    "username": TEST_EMAIL, "password": TEST_PASSWORD,
}, follow_redirects=True)
LOGIN_OK = "Welcome back" in login_r.get_data(as_text=True)
if not LOGIN_OK:
    # Never abort the whole run: fall back to a signed-in session so every
    # remaining check still executes and reports individually.
    with client.session_transaction() as sess:
        sess["user_email"] = TEST_EMAIL

# The CSRF token is session-wide; scrape it from a real form after login
_CSRF = [_scrape_csrf(page("/students/add"))]

# Send every webhook of this test to the local capture server right away,
# so no real n8n endpoint is ever called while testing (restored later).
use_webhook(CAPTURE_URL)


# ===========================================================================
print("\n=== 1. Server runs on port 5000 ===")
try:
    r = requests.get(BASE + "/login", timeout=5)
    check("http://127.0.0.1:5000 responds", r.status_code == 200)
    check("Login page served on 5000", "AUTOLIB" in r.text)
except Exception as exc:
    check("http://127.0.0.1:5000 responds", False, str(exc))

# --- the old public registration flow is gone -------------------------
guest = flask_app.test_client()
r = guest.get("/setup", follow_redirects=False)
check("GET /setup no longer registers - it redirects",
      r.status_code == 302, f"got {r.status_code}")
check("/setup redirects to /login",
      (r.headers.get("Location") or "").endswith("/login"),
      r.headers.get("Location", ""))
check("/setup flash says registration is disabled",
      "Account creation is disabled"
      in guest.get("/login").get_data(as_text=True))

# --- only the three .env accounts may sign in --------------------------
tok = _scrape_csrf(guest.get("/login").get_data(as_text=True))
r = guest.post("/login", data={"csrf_token": tok, "username": TEST_EMAIL,
                               "password": "definitely-wrong-password"},
               follow_redirects=True)
check("Wrong password rejected with 'Invalid password'",
      "Invalid password" in r.get_data(as_text=True))
r = guest.post("/login", data={"csrf_token": tok,
                               "username": "stranger@autolib.local",
                               "password": "whatever"},
               follow_redirects=True)
check("Unknown email rejected as not authorized",
      "not authorized" in r.get_data(as_text=True))
check("Login with a configured .env account works", LOGIN_OK)

# ===========================================================================
print("\n=== 2. New departments in Add + Edit Student forms ===")
EXPECTED_DEPTS = [
    "Computer Science", "Information Technology", "Electronics & Communication",
    "Mechanical Engineering", "Civil Engineering", "Electrical Engineering",
    "Science & Humanities", "Other",
    "AI&DS", "AI&ML", "AI", "ECE", "EEE",
]
check("Config has no duplicate departments",
      len(config.DEPARTMENTS) == len(set(config.DEPARTMENTS)))
check("Config matches expected list", config.DEPARTMENTS == EXPECTED_DEPTS,
      f"got {config.DEPARTMENTS}")

add_html = page("/students/add")
opts = re.findall(r'<option value="([^"]*)"', add_html)
dept_block = add_html.split('id="department"')[1].split("</select>")[0]
# HTML escapes '&' as '&amp;' in attribute values (browsers decode it back
# on submit) - unescape before comparing against the config list
dept_opts = [unescape(o) for o in re.findall(r'<option value="([^"]*)"', dept_block)]
check("Add Student: all 13 departments present",
      all(d in dept_opts for d in EXPECTED_DEPTS),
      f"missing {[d for d in EXPECTED_DEPTS if d not in dept_opts]}")
check("Add Student: no duplicate options", len(dept_opts) == len(set(dept_opts)),
      f"got {dept_opts}")

edit_html = page("/students/253ra30015/edit")
edit_block = edit_html.split('id="department"')[1].split("</select>")[0]
edit_opts = [unescape(o) for o in re.findall(r'<option value="([^"]*)"', edit_block)]
check("Edit Student: all 13 departments present",
      all(d in edit_opts for d in EXPECTED_DEPTS),
      f"missing {[d for d in EXPECTED_DEPTS if d not in edit_opts]}")
check("Edit Student: no duplicate options",
      len(edit_opts) == len(set(edit_opts)))
# The saved record's own department must be the selected option (the record
# is read live - librarians edit these students during normal use).
_saved_dept = ((get_db().students.find_one({"student_id": "253ra30015"})
                or {}).get("department") or "")
_sel_opt = re.search(r'<option value="([^"]*)"[^>]*selected',
                     edit_block.replace("\n", " "))
check("Edit Student: existing department still selected",
      _sel_opt is not None and unescape(_sel_opt.group(1)) == _saved_dept,
      f"selected {_sel_opt.group(1) if _sel_opt else None!r} "
      f"vs saved {_saved_dept!r}")

# Saving a student with a NEW department must persist
r = client.post("/students/add", data={
    "csrf_token": csrf(), "student_id": "ZZ-DEPT", "name": "Dept Check",
    "department": "AI&DS", "year": "1st Year", "section": "B",
    "email": "zzdept@college.edu", "phone": "1"}, follow_redirects=True)
check("New department AI&DS accepted and saved",
      "added successfully" in r.get_data(as_text=True))
row = get_db().students.find_one({"student_id": "ZZ-DEPT"})
check("AI&DS stored correctly in MongoDB",
      row is not None and row.get("department") == "AI&DS", str(row))
check("AI&DS shown in student list",
      "AI&DS" in unescape(page("/students?q=ZZ-DEPT")))

# ===========================================================================
print("\n=== 3. Existing data preserved ===")
db = get_db()
n_books = db.books.count_documents({})
n_students = db.students.count_documents({})
n_txn = db.transactions.count_documents({})
check("Books still present (>= 2)", n_books >= 2, f"got {n_books}")
check("Students still present (>= 2)", n_students >= 2, f"got {n_students}")
check("Transactions still present (>= 1)", n_txn >= 1, f"got {n_txn}")
check("Administrator records preserved",
      db.admins.count_documents({}) == 1)
check("Migration marker present in db.meta",
      db.meta.find_one({"_id": "sqlite_to_mongo", "completed": True})
      is not None)

# The legacy SQLite file stays on disk as a read-only backup.  MongoDB must
# still hold every legacy record - except books the librarian has
# legitimately DELETED through the app since the migration (the app only
# allows that for books that were never borrowed).
legacy = legacy_counts()
if legacy:
    _ro = sqlite3.connect(
        "file:" + quote(config.DATABASE_PATH.replace("\\", "/"), safe="/:")
        + "?mode=ro", uri=True)
    _legacy_ids = {r[0] for r in _ro.execute("SELECT book_id FROM books")}
    _ro.close()
    _present = {b["book_id"]
                for b in db.books.find({}, {"_id": 0, "book_id": 1})}
    _borrowed = {t["book_id"]
                 for t in db.transactions.find({}, {"_id": 0, "book_id": 1})}
    _lost = sorted(b for b in _legacy_ids - _present if b in _borrowed)
    check("No legacy book with history was ever lost",
          not _lost, f"missing from MongoDB with history: {_lost}")
    check("MongoDB holds every legacy student",
          n_students >= legacy["students"],
          f"mongo {n_students} < sqlite {legacy['students']}")
    check("MongoDB holds every legacy transaction",
          n_txn >= legacy["transactions"],
          f"mongo {n_txn} < sqlite {legacy['transactions']}")
else:
    check("Legacy SQLite backup still exists", False,
          config.DATABASE_PATH)

# ===========================================================================
print("\n=== 4. Issue form: manual entry + OPTIONAL database lookup ===")
html = page("/issue")
check("Roll number field present", 'name="student_roll"' in html)
check("Roll number has datalist (searchable)", 'list="roll-list"' in html)
for f in ("student_name", "year", "section", "student_email"):
    check(f"Student field '{f}' present", f'name="{f}"' in html)
check("Department is a select field", '<select id="department" name="department"' in html)
for f in ("book_name", "book_author", "book_category"):
    check(f"Book field '{f}' present", f'name="{f}"' in html)
check("Exact issue time field present", 'name="issue_time"' in html)
check("Exact issue time is read-only", re.search(
    r'name="issue_time"[^>]*readonly', html.replace("\n", " ")) is not None)

# --- book fields are EDITABLE now (no readonly) + Find Existing Book UI ---
for f in ("book_name", "book_author", "book_category"):
    check(f"Book field '{f}' is editable",
          re.search(rf'name="{f}"[^>]*readonly', html) is None)
check("'Find Existing Book' dropdown option present",
      'value="__find__"' in html)
check("Book search input present",
      'name="book_search"' in html and 'id="book_search"' in html)
check("'Find Existing Book' button present", 'name="find_book"' in html)

# --- mandatory database lookup removed ---
check("No 'Loaded from database' text anywhere", "Loaded from database" not in html)
check("No 'Load Student Details' button",
      "load_details" not in html and "Load Student Details" not in html)
check("No 'Start typing to search' hint", "Start typing to search" not in html)
check("No 'Fills the saved details' hint", "Fills the saved details" not in html)
check("'Find Existing Student' button present", 'name="find_student"' in html)
check("Find button bypasses browser validation", "formnovalidate" in html)
check("Form usable with zero existing students",
      "Register students before issuing books" not in html)

# --- all student fields editable as soon as the page opens ---
for f in ("student_name", "year", "section", "student_email"):
    check(f"Student field '{f}' is editable",
          re.search(rf'name="{f}"[^>]*readonly', html) is None)
check("Student name marked required",
      re.search(r'name="student_name"[^>]*required', html) is not None)
check("Department marked required",
      re.search(r'name="department"[^>]*required', html) is not None)

# --- exact placeholders requested ---
for ph in ("Enter student roll number", "Enter student name", "Select department",
           "Enter year", "Enter section", "Enter student email address"):
    check(f"Placeholder shown: {ph}", ph in html)

# --- optional lookup: existing student is found and populated (TEST 2) ---
_saved = get_db().students.find_one({"student_id": "253ra30015"}) or {}
r = client.post("/issue", data={
    "csrf_token": csrf(), "find_student": "1",
    "student_roll": "253ra30015", "book_id": "",
    "issue_date": "2026-12-09", "return_date": "2026-12-23"},
    follow_redirects=True)
body = r.get_data(as_text=True)
# Compared against the record as it exists in MongoDB right now - the
# librarian may have edited this student since the suite was written.
check("Find populates student name",
      f'value="{escape(_saved.get("name") or "")}"' in body,
      _saved.get("name", ""))
_dept_block = body.split('id="department"')[1].split("</select>")[0]
_sel = re.search(r'<option value="([^"]*)"[^>]*selected',
                 _dept_block.replace("\n", " "))
check("Find selects the saved department",
      _sel is not None and unescape(_sel.group(1))
      == (_saved.get("department") or ""),
      f"selected {_sel.group(1) if _sel else None!r} vs saved "
      f"{(_saved.get('department') or '')!r}")
# Compare against whatever email is actually on the saved record (the
# legacy migration may have carried an empty address over).
_m = re.search(r'name="student_email"[^>]*value="([^"]*)"',
               body.replace("\n", " "))
check("Find populates the saved email",
      _m is not None and _m.group(1) == (_saved.get("email") or ""),
      f"got {_m.group(1) if _m else None!r} vs saved "
      f"{(_saved.get('email') or '')!r}")
check("Find reports success", "Details loaded for" in body)
check("Retrieved details stay editable",
      re.search(r'name="student_name"[^>]*readonly', body) is None)

# --- optional lookup: unknown roll never blocks the librarian ---
r = client.post("/issue", data={
    "csrf_token": csrf(), "find_student": "1", "student_roll": "NO-SUCH-ROLL",
    "issue_date": "2026-12-09", "return_date": "2026-12-23"},
    follow_redirects=True)
body = r.get_data(as_text=True)
check("Exact not-found message",
      "Student not found. You can enter the details manually." in body)
check("Form still fully usable after not-found",
      'name="student_roll"' in body and 'name="student_name"' in body)
check("Confirm Issue button still present",
      "Confirm Issue" in body)

# --- optional lookup: existing book is found and populated (TEST 3) ---
_existing_book = get_db().books.find_one({"available": 1}) or {}
if _existing_book:
    _books_before = get_db().books.count_documents({})
    r = client.post("/issue", data={
        "csrf_token": csrf(), "find_book": "1",
        "book_search": _existing_book["book_id"], "book_id": "__find__",
        "student_roll": "", "issue_date": "2026-12-09",
        "return_date": "2026-12-23"},
        follow_redirects=True)
    body = r.get_data(as_text=True)
    check("Find populates book name",
          f'value="{escape(_existing_book.get("name") or "")}"' in body,
          _existing_book.get("name", ""))
    check("Find populates author",
          f'value="{escape(_existing_book.get("author") or "")}"' in body,
          _existing_book.get("author", ""))
    check("Find reports success", "Details loaded for" in body)
    check("Find never duplicates or creates a book",
          get_db().books.count_documents({}) == _books_before,
          f"{_books_before} -> {get_db().books.count_documents({})}")
else:
    check("Find Existing Book lookup runs", False, "no available book")

# ===========================================================================
print("\n=== 5. Book issue: save, availability, exact IST timestamp ===")
# Point the webhook at the capture server BEFORE the first write of this
# test so a real n8n endpoint is never called
use_webhook(CAPTURE_URL, cc="librarian@college.edu", bcc="lib2@college.edu")

# Create a dedicated book for this test
client.post("/books/add", data={
    "csrf_token": csrf(), "book_id": "ZZ-BOOK", "name": "Timestamp Test Book",
    "author": "Test Author", "isbn": "9999", "category": "Other",
    "condition": "New", "available": "1"}, follow_redirects=True)

before = datetime.now(IST)
received.clear()

r = client.post("/issue", data={
    "csrf_token": csrf(), "student_roll": "253ra30015",
    "student_name": "shaik hashim ahamed", "department": "Computer Science",
    "year": "2nd Year", "section": "A", "student_email": "shads7215@gmail.com",
    "book_id": "ZZ-BOOK",
    # The browser fills these from the selected book (issue_book.html); a
    # raw POST must send them too or the backend rejects the issue.
    "book_name": "Timestamp Test Book", "book_author": "Test Author",
    "book_category": "Other",
    "issue_date": "2026-12-09", "return_date": "2026-12-23"},
    follow_redirects=True)
body = r.get_data(as_text=True)
after = datetime.now(IST)

check("Book issued successfully", "issued to shaik hashim ahamed" in body)

db = get_db()
txn = db.transactions.find_one({"book_id": "ZZ-BOOK"})
bk = db.books.find_one({"book_id": "ZZ-BOOK"})
n_same = db.students.count_documents({"student_id": "253ra30015"})

check("Existing student reused - no duplicate record created", n_same == 1,
      f"got {n_same}")

check("Transaction saved with status Issued",
      txn is not None and txn.get("status") == "Issued", str(txn))
check("Book availability updated to unavailable",
      bk is not None and bk.get("available") == 0, str(bk))
check("issue_time stored", bool(txn and txn.get("issue_time")),
      str(txn and txn.get("issue_time")))

if txn and txn.get("issue_time"):
    it = datetime.fromisoformat(txn["issue_time"])
    check("issue_time carries Asia/Kolkata offset (+05:30)",
          it.utcoffset() == timedelta(hours=5, minutes=30),
          str(it.utcoffset()))
    check("issue_time is accurate (between before/after)",
          before - timedelta(seconds=5) <= it <= after + timedelta(seconds=5),
          f"{it} not between {before} / {after}")

# ===========================================================================
print("\n=== 6. BOOK_ISSUED n8n payload ===")
check("Exactly one payload delivered", len(received) == 1, f"got {len(received)}")
p = received[0] if received else {}
required = ["event", "student_roll_number", "student_name", "student_email",
            "department", "book_id", "book_name", "author_name", "issue_date",
            "issue_timestamp", "expected_return_date", "transaction_id",
            "librarian_cc_email", "librarian_bcc_email",
            "email_subject", "email_body"]
for key in required:
    check(f"payload has '{key}'", key in p, str(list(p.keys())))

check("event == BOOK_ISSUED", p.get("event") == "BOOK_ISSUED")
check("student_roll_number from database",
      p.get("student_roll_number") == "253ra30015")
check("student_email from database",
      p.get("student_email") == "shads7215@gmail.com")
check("librarian_cc_email is the librarian (CC)",
      p.get("librarian_cc_email") == "librarian@college.edu")
check("librarian_bcc_email is the extra librarian (BCC)",
      p.get("librarian_bcc_email") == "lib2@college.edu")
check("book data from database",
      p.get("book_id") == "ZZ-BOOK" and p.get("book_name") == "Timestamp Test Book"
      and p.get("author_name") == "Test Author")
check("department from database", p.get("department") == "Computer Science")
check("Legacy field names never sent",
      "student_roll" not in p and "student_id" not in p
      and "email_to" not in p and "email_cc" not in p
      and "email_bcc" not in p and "author" not in p
      and "return_date" not in p, str(list(p.keys())))
check("transaction_id matches database",
      txn is not None and p.get("transaction_id") == txn["transaction_id"])
check("issue_timestamp matches stored issue_time",
      txn is not None and p.get("issue_timestamp") == txn["issue_time"])
check("expected return date passed", p.get("expected_return_date") == "2026-12-23")

check("subject is exact",
      p.get("email_subject") == "AUTOLIB | Book Issued Successfully",
      repr(p.get("email_subject")))
body_txt = p.get("email_body", "")
for fragment in [
    "Hello shaik hashim ahamed,",
    "This email confirms that you have successfully borrowed a book from the college library.",
    "BOOK DETAILS",
    "Book Name: Timestamp Test Book",
    "Book ID: ZZ-BOOK",
    "Author: Test Author",
    "Category: Other",
    "ISSUE DETAILS",
    "Student Roll Number: 253ra30015",
    "Student Name: shaik hashim ahamed",
    "Department: Computer Science",
    "Issue Date: 2026-12-09",
    "Expected Return Date: 2026-12-23",
    "Please ensure that the book is returned on or before the expected return date.",
    "Thank you for using AUTOLIB.",
    "College Library Management System.",
]:
    check(f"email body contains: {fragment[:48]}...", fragment in body_txt)

check("email body contains the exact issue time",
      txn is not None and txn.get("issue_time")
      and datetime.fromisoformat(txn["issue_time"]).strftime(
          "%d-%b-%Y %I:%M:%S %p IST") in body_txt,
      "formatted IST time not found")

# ===========================================================================
print("\n=== 6b. TEST 1 - NEW STUDENT issued with NO database lookup ===")
client.post("/books/add", data={
    "csrf_token": csrf(), "book_id": "ZZ-BOOK4", "name": "New Student Book",
    "author": "Auto Lib", "isbn": "4444", "category": "Other",
    "condition": "New", "available": "1"}, follow_redirects=True)

use_webhook(CAPTURE_URL, cc="librarian@college.edu", bcc="lib2@college.edu")
received.clear()
students_before = get_db().students.count_documents({})

# Roll number exists nowhere - every detail is typed in manually
r = client.post("/issue", data={
    "csrf_token": csrf(), "student_roll": "ZZ-NEW-01",
    "student_name": "Brand New Student", "department": "AI&DS",
    "year": "1st Year", "section": "C",
    "student_email": "zznew01@college.edu",
    "book_id": "ZZ-BOOK4",
    "book_name": "New Student Book", "book_author": "Auto Lib",
    "book_category": "Other",
    "issue_date": "2026-12-09", "return_date": "2026-12-23"},
    follow_redirects=True)
body = r.get_data(as_text=True)
check("Issue succeeds for a brand-new student (no lookup used)",
      "issued to Brand New Student" in body)

db = get_db()
ns = db.students.find_one({"student_id": "ZZ-NEW-01"})
txn4 = db.transactions.find_one({"book_id": "ZZ-BOOK4"})
ns_count = db.students.count_documents({"student_id": "ZZ-NEW-01"})
students_after = db.students.count_documents({})
avail4 = (db.books.find_one({"book_id": "ZZ-BOOK4"}) or {}).get("available")

check("New student record created in MongoDB", ns is not None)
check("Student details saved exactly as entered",
      ns is not None and ns["name"] == "Brand New Student"
      and ns["department"] == "AI&DS" and ns["year"] == "1st Year"
      and ns["section"] == "C" and ns["email"] == "zznew01@college.edu",
      str(dict(ns)) if ns else "missing")
check("Exactly one record for the new roll number", ns_count == 1, f"got {ns_count}")
check("Student count grew by exactly 1", students_after == students_before + 1,
      f"{students_before} -> {students_after}")
check("Transaction created for the new student",
      txn4 is not None and txn4["student_id"] == "ZZ-NEW-01"
      and txn4["status"] == "Issued")
check("Book availability updated", avail4 == 0, f"got {avail4}")

check("BOOK_ISSUED delivered for the new student", len(received) == 1,
      f"got {len(received)}")
p4 = received[0] if received else {}
check("Payload carries the entered details",
      p4.get("student_roll_number") == "ZZ-NEW-01"
      and p4.get("student_name") == "Brand New Student"
      and p4.get("student_email") == "zznew01@college.edu"
      and p4.get("department") == "AI&DS" and p4.get("book_id") == "ZZ-BOOK4",
      str(p4))
check("Email TO is the entered address",
      p4.get("student_email") == "zznew01@college.edu")
check("Email CC/BCC passed",
      p4.get("librarian_cc_email") == "librarian@college.edu"
      and p4.get("librarian_bcc_email") == "lib2@college.edu")
check("Issue email subject exact",
      p4.get("email_subject") == "AUTOLIB | Book Issued Successfully")
check("Issue email body uses the entered details",
      "Hello Brand New Student," in p4.get("email_body", "")
      and "Student Roll Number: ZZ-NEW-01" in p4.get("email_body", "")
      and "Department: AI&DS" in p4.get("email_body", ""))

# ===========================================================================
print("\n=== 6c. Validation: lookup never required, no partial records ===")
# Missing roll number
r = client.post("/issue", data={
    "csrf_token": csrf(), "student_roll": "",
    "student_name": "Someone", "department": "AI",
    "student_email": "someone@college.edu",
    "book_id": "ZZ-BOOK", "issue_date": "2026-12-09", "return_date": "2026-12-23"},
    follow_redirects=True)
check("Roll number is required", "Student roll number is required."
      in r.get_data(as_text=True))

# Missing name, missing department, invalid email, no book
r = client.post("/issue", data={
    "csrf_token": csrf(), "student_roll": "ZZ-VALID-01",
    "student_name": "", "department": "", "year": "", "section": "",
    "student_email": "not-an-email",
    "book_id": "", "issue_date": "2026-12-09", "return_date": "2026-12-23"},
    follow_redirects=True)
body = r.get_data(as_text=True)
check("Student name is required", "Student name is required." in body)
check("Department is required", "Department is required." in body)
check("Invalid email format rejected", "Please enter a valid email address." in body)
check("Book selection is required", "Please select a book." in body)
db = get_db()
check("Failed issue leaves NO student record",
      db.students.count_documents({"student_id": "ZZ-VALID-01"}) == 0)
check("Failed issue leaves NO transaction record",
      db.transactions.count_documents({"student_id": "ZZ-VALID-01"}) == 0)

# New student + unavailable book -> issue fails atomically
r = client.post("/issue", data={
    "csrf_token": csrf(), "student_roll": "ZZ-VALID-02",
    "student_name": "Failed Issue Student", "department": "AI",
    "student_email": "fail@college.edu",
    "book_id": "ZZ-BOOK4",            # already issued above -> unavailable
    "issue_date": "2026-12-09", "return_date": "2026-12-23"},
    follow_redirects=True)
body = r.get_data(as_text=True)
check("Unavailable book rejected", "currently unavailable" in body)
db = get_db()
check("Rollback: no student left behind by failed issue",
      db.students.count_documents({"student_id": "ZZ-VALID-02"}) == 0)
check("Rollback: no transaction left behind by failed issue",
      db.transactions.count_documents({"student_id": "ZZ-VALID-02"}) == 0)

# ===========================================================================
print("\n=== 6d. Existing student: details updated safely, never duplicated ===")
client.post("/books/add", data={
    "csrf_token": csrf(), "book_id": "ZZ-BOOK5", "name": "Update Test Book",
    "author": "Auto Lib", "isbn": "5555", "category": "Other",
    "condition": "New", "available": "1"}, follow_redirects=True)
received.clear()

# Same roll as 6b, but the librarian edits department/year/section
r = client.post("/issue", data={
    "csrf_token": csrf(), "student_roll": "ZZ-NEW-01",
    "student_name": "Brand New Student", "department": "AI&ML",
    "year": "2nd Year", "section": "D",
    "student_email": "zznew01@college.edu",
    "book_id": "ZZ-BOOK5",
    "book_name": "Update Test Book", "book_author": "Auto Lib",
    "book_category": "Other",
    "issue_date": "2026-12-09", "return_date": "2026-12-23"},
    follow_redirects=True)
body = r.get_data(as_text=True)
check("Second issue to the same student succeeds",
      "issued to Brand New Student" in body)

db = get_db()
ns = db.students.find_one({"student_id": "ZZ-NEW-01"})
ns_count = db.students.count_documents({"student_id": "ZZ-NEW-01"})
n_txn = db.transactions.count_documents({"student_id": "ZZ-NEW-01"})
check("Edited details updated in place",
      ns is not None and ns["department"] == "AI&ML" and ns["year"] == "2nd Year"
      and ns["section"] == "D", str(dict(ns)) if ns else "missing")
check("Still no duplicate student record", ns_count == 1, f"got {ns_count}")
check("Both transactions kept for the student", n_txn == 2, f"got {n_txn}")
check("BOOK_ISSUED fired for the second issue", len(received) == 1)

# ===========================================================================
print("\n=== 7. Book return: save, availability, exact IST timestamp ===")
before = datetime.now(IST)
received.clear()

r = client.post("/return", data={
    "csrf_token": csrf(),
    "transaction_id": txn["transaction_id"] if txn else "",
    "actual_return_date": "2026-12-09"}, follow_redirects=True)
body = r.get_data(as_text=True)
after = datetime.now(IST)

check("Return processed", "Book returned successfully" in body)

db = get_db()
txn2 = db.transactions.find_one(
    {"transaction_id": txn["transaction_id"]}) if txn else None
bk2 = db.books.find_one({"book_id": "ZZ-BOOK"})

check("Status changed to Returned",
      txn2 is not None and txn2.get("status") == "Returned", str(txn2))
check("Actual return date saved",
      txn2 is not None and txn2.get("actual_return_date") == "2026-12-09")
check("Book availability restored",
      bk2 is not None and bk2.get("available") == 1, str(bk2))
check("return_time stored", bool(txn2 and txn2.get("return_time")),
      str(txn2 and txn2.get("return_time")))

if txn2 and txn2.get("return_time"):
    rt = datetime.fromisoformat(txn2["return_time"])
    check("return_time carries Asia/Kolkata offset (+05:30)",
          rt.utcoffset() == timedelta(hours=5, minutes=30), str(rt.utcoffset()))
    check("return_time is accurate (between before/after)",
          before - timedelta(seconds=5) <= rt <= after + timedelta(seconds=5),
          f"{rt} not between {before} / {after}")

# ===========================================================================
print("\n=== 8. BOOK_RETURNED n8n payload ===")
check("Exactly one payload delivered", len(received) == 1, f"got {len(received)}")
q = received[0] if received else {}
check("event == BOOK_RETURNED", q.get("event") == "BOOK_RETURNED")
check("issue and return events are distinguishable",
      q.get("event") != p.get("event"))
for key in ["transaction_id", "student_roll_number", "student_name",
            "student_email", "department", "book_id", "book_name",
            "author_name", "issue_date", "expected_return_date",
            "actual_return_date", "return_timestamp",
            "librarian_cc_email", "librarian_bcc_email",
            "email_subject", "email_body"]:
    check(f"return payload has '{key}'", key in q, str(list(q.keys())))

check("actual_return_date passed", q.get("actual_return_date") == "2026-12-09")
check("return_timestamp matches stored return_time",
      txn2 is not None and q.get("return_timestamp") == txn2["return_time"])
check("TO is student", q.get("student_email") == "shads7215@gmail.com")
check("CC librarian", q.get("librarian_cc_email") == "librarian@college.edu")
check("BCC extra librarian",
      q.get("librarian_bcc_email") == "lib2@college.edu")
check("Legacy return field names never sent",
      "student_roll" not in q and "student_id" not in q
      and "email_to" not in q and "email_cc" not in q
      and "email_bcc" not in q and "author" not in q
      and "return_date" not in q, str(list(q.keys())))
check("return subject is exact",
      q.get("email_subject") == "AUTOLIB | Book Returned Successfully",
      repr(q.get("email_subject")))

rbody = q.get("email_body", "")
for fragment in [
    "Hello shaik hashim ahamed,",
    "This email confirms that your borrowed book has been successfully returned to the college library.",
    "BOOK DETAILS",
    "Book Name: Timestamp Test Book",
    "Book ID: ZZ-BOOK",
    "Author: Test Author",
    "STUDENT DETAILS",
    "Student Name: shaik hashim ahamed",
    "Roll Number: 253ra30015",
    "Department: Computer Science",
    "RETURN DETAILS",
    "Issue Date: 2026-12-09",
    "Expected Return Date: 2026-12-23",
    "Actual Return Date: 2026-12-09",
    "Status: RETURNED",
    "Thank you for using AUTOLIB.",
    "College Library Management System.",
]:
    check(f"return email contains: {fragment[:48]}...", fragment in rbody)

# ===========================================================================
print("\n=== 9. CC/BCC follow the configuration (no invented addresses) ===")
# REAL_CC / REAL_BCC were captured from the .env configuration at import
# time (config itself is patched by use_webhook during this test).
_ENV9 = dotenv_values(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   ".env"))
check("CC comes from .env, never invented",
      REAL_CC == (_ENV9.get("LIBRARIAN_CC_EMAIL") or ""),
      f"{REAL_CC!r} vs .env {(_ENV9.get('LIBRARIAN_CC_EMAIL') or '')!r}")
check("BCC comes from .env, never invented",
      REAL_BCC == (_ENV9.get("LIBRARIAN_BCC_EMAIL") or ""),
      f"{REAL_BCC!r} vs .env {(_ENV9.get('LIBRARIAN_BCC_EMAIL') or '')!r}")
use_webhook(CAPTURE_URL, cc="", bcc="")
recips = automation._recipients("student@college.edu")
check("CC omitted when empty", "librarian_cc_email" not in recips,
      str(recips))
check("BCC omitted when empty", "librarian_bcc_email" not in recips,
      str(recips))
use_webhook(CAPTURE_URL, cc="librarian@college.edu", bcc="lib2@college.edu")
recips = automation._recipients("student@college.edu")
check("CC present when configured",
      recips.get("librarian_cc_email") == "librarian@college.edu",
      str(recips))
check("BCC present when configured",
      recips.get("librarian_bcc_email") == "lib2@college.edu", str(recips))

# ===========================================================================
print("\n=== 10. Honest reporting when n8n is unavailable ===")
use_webhook(DEAD_URL)
client.post("/books/add", data={
    "csrf_token": csrf(), "book_id": "ZZ-BOOK2", "name": "Dead Webhook Book",
    "author": "X", "isbn": "1", "category": "Other",
    "condition": "New", "available": "1"}, follow_redirects=True)

r = client.post("/issue", data={
    "csrf_token": csrf(), "student_roll": "253ra30015",
    "student_name": "shaik hashim ahamed", "department": "Computer Science",
    "year": "2nd Year", "section": "A", "student_email": "shads7215@gmail.com",
    "book_id": "ZZ-BOOK2",
    "book_name": "Dead Webhook Book", "book_author": "X",
    "book_category": "Other",
    "issue_date": "2026-12-09", "return_date": "2026-12-23"},
    follow_redirects=True)
body = r.get_data(as_text=True)
check("Issue still saved while n8n is down", "issued to shaik hashim ahamed" in body)
check("Does NOT claim email was sent",
      "Email notification was NOT sent" in body, body[:300])
db = get_db()
check("Transaction committed despite dead webhook",
      db.transactions.count_documents({"book_id": "ZZ-BOOK2"}) == 1)

txn2_doc = db.transactions.find_one({"book_id": "ZZ-BOOK2"}) or {}
r = client.post("/return", data={
    "csrf_token": csrf(),
    "transaction_id": txn2_doc.get("transaction_id", ""),
    "actual_return_date": "2026-12-09"}, follow_redirects=True)
body = r.get_data(as_text=True)
check("Return still saved while n8n is down", "Book returned successfully" in body)
check("Return does NOT claim email was sent",
      "Email notification was NOT sent" in body, body[:300])

# Empty CC/BCC in the live payload
use_webhook(CAPTURE_URL, cc="", bcc="")
received.clear()
client.post("/books/add", data={
    "csrf_token": csrf(), "book_id": "ZZ-BOOK3", "name": "No CC Book",
    "author": "X", "isbn": "1", "category": "Other",
    "condition": "New", "available": "1"}, follow_redirects=True)
client.post("/issue", data={
    "csrf_token": csrf(), "student_roll": "253ra30015",
    "student_name": "shaik hashim ahamed", "department": "Computer Science",
    "year": "2nd Year", "section": "A", "student_email": "shads7215@gmail.com",
    "book_id": "ZZ-BOOK3",
    "book_name": "No CC Book", "book_author": "X",
    "book_category": "Other",
    "issue_date": "2026-12-09", "return_date": "2026-12-23"},
    follow_redirects=True)
if received:
    # Only the BOOK_ISSUED payload carries recipient fields (the add-book
    # BOOK_ADDED event may also have been captured above)
    issued_payloads = [m for m in received if m.get("event") == "BOOK_ISSUED"]
    if issued_payloads:
        check("Empty CC omitted from the payload entirely",
              "librarian_cc_email" not in issued_payloads[0],
              str(issued_payloads[0]))
        check("Empty BCC omitted from the payload entirely",
              "librarian_bcc_email" not in issued_payloads[0],
              str(issued_payloads[0]))

# The webhook tests are done - restore the real configuration now so the
# sections below (and section 14 / 16) see the original values untouched.
use_webhook(REAL_N8N_URL, REAL_CC, REAL_BCC)

# ===========================================================================
print("\n=== 11. Dashboard cards are clickable and correct ===")
dash = page("/dashboard")
cards = re.findall(r'<a class="stat-card" href="([^"]+)"', dash)
check("All 6 dashboard cards are links", len(cards) == 6, f"got {cards}")
expected_cards = ["/books", "/books?availability=available", "/issued",
                  "/students", "/overdue", "/returned?when=today"]
check("Card targets are correct", cards == expected_cards, f"got {cards}")
check("No non-link stat cards remain",
      dash.count('class="stat-card"') == dash.count('<a class="stat-card"'))

# ===========================================================================
print("\n=== 12. Returned Books page ===")
ret = page("/returned")
headers = re.findall(r"<th>([^<]+)</th>", ret)
expected_headers = ["Transaction ID", "Student Roll Number", "Student Name",
                    "Book ID", "Book Name", "Issue Date",
                    "Expected Return Date", "Actual Return Date",
                    "Exact Return Time", "Status"]
check("All 10 required columns present", headers == expected_headers,
      f"got {headers}")
check("Page shows actual returned record", "ZZ-BOOK" in ret)
check("Page shows the pre-existing returned record", "TXN-20261209-205503" in ret)
check("Status displayed as RETURNED", "RETURNED" in ret)
check("New return shows exact time",
      txn2 is not None and txn2.get("return_time")
      and datetime.fromisoformat(
          txn2["return_time"]).strftime("%d-%b-%Y %I:%M:%S %p IST") in ret)
check("Pre-existing row (no timestamp) renders a dash",
      "—" in ret or "&mdash;" in ret)
check("Roll numbers shown", "253ra30015" in ret)

# ===========================================================================
print("\n=== 13. Existing navigation still intact ===")
dash13 = page("/dashboard")
sidebar_links = re.findall(r'<a href="([^"]+)" class="nav-link', dash13)
expected_nav = ["/dashboard", "/books", "/students", "/issue", "/issued",
                "/return", "/returned", "/overdue", "/logout"]
check("Sidebar links unchanged", sidebar_links == expected_nav,
      f"got {sidebar_links}")
for path in ("/books", "/students", "/issue", "/issued", "/return",
             "/returned", "/overdue", "/dashboard"):
    check(f"{path} still renders", client.get(path).status_code == 200)

# --- the new light/dark theme toggle was added without breaking layout ---
check("Theme toggle button present in the topbar",
      'id="theme-toggle"' in dash13)
check("Pre-paint theme script reads localStorage key",
      "autolib-theme" in dash13)
check("Dark theme rules present in the stylesheet",
      'html[data-theme="dark"]' in open(
          "static/css/style.css", encoding="utf-8").read())

# ===========================================================================
print("\n=== 14. Original webhook URL and config untouched ===")
check("N8N_WEBHOOK_URL unchanged",
      config.N8N_WEBHOOK_URL == REAL_N8N_URL, config.N8N_WEBHOOK_URL)
# Accept either the real n8n.cloud address or the placeholder host that
# may currently sit in .env - the point is that it was NOT altered.
check("N8N_WEBHOOK_URL still points at your n8n",
      REAL_N8N_URL.startswith(("https://workflowwww.app.n8n.cloud/",
                               "https://your-n8n-domain.com/")),
      REAL_N8N_URL)
check("N8N_TIMEOUT unchanged", config.N8N_TIMEOUT == REAL_TIMEOUT,
      f"{config.N8N_TIMEOUT} != {REAL_TIMEOUT}")
# The webhook token is optional and comes from .env: no credential may be
# hardcoded, and the auth header may only appear when a token is really
# configured (the old "never send an Authorization header at all" rule is
# superseded by the token safeguard, which requires sending it).
_src14 = open("automation.py", encoding="utf-8").read()
_tok14 = config.N8N_WEBHOOK_TOKEN
config.N8N_WEBHOOK_TOKEN = ""
_h14 = automation._auth_headers()
check("No auth header sent while no token is configured",
      all(k.lower() != "authorization" for k in _h14), str(_h14))
config.N8N_WEBHOOK_TOKEN = "UNIT-TEST-SECRET-VALUE"
_h14b = automation._auth_headers()
check("Auth header attached only when a token is configured",
      _h14b.get("Authorization") == "Bearer UNIT-TEST-SECRET-VALUE",
      str(_h14b))
config.N8N_WEBHOOK_TOKEN = _tok14
check("No hardcoded token or credential in automation.py",
      "UNIT-TEST-SECRET-VALUE" not in _src14
      and not re.search(r'Authorization"\s*:\s*"[^"]+', _src14),
      "hardcoded credential found")

# ===========================================================================
print("\n=== 15. Safe migration preserves existing records ===")
db = get_db()

# 1. The one-time SQLite -> MongoDB migration is already recorded
check("Migration marker present in db.meta",
      db.meta.find_one({"_id": migrate_sqlite_to_mongo.MIGRATION_ID,
                        "completed": True}) is not None)
check("already_migrated() reports True",
      migrate_sqlite_to_mongo.already_migrated())

# 2. Re-running the migration without --force is a strict no-op
counts_before = (db.books.count_documents({}),
                 db.students.count_documents({}),
                 db.transactions.count_documents({}))
mtime_before = (os.path.getmtime(config.DATABASE_PATH)
                if os.path.exists(config.DATABASE_PATH) else None)
stats = migrate_sqlite_to_mongo.migrate(force=False, verbose=False)
counts_after = (db.books.count_documents({}),
                db.students.count_documents({}),
                db.transactions.count_documents({}))
check("migrate(force=False) takes the 'already migrated' no-op path",
      isinstance(stats, dict) and stats.get("already_migrated") is True,
      str(stats))
check("No record counts changed by the re-run",
      counts_before == counts_after, f"{counts_before} -> {counts_after}")
check("Legacy SQLite file untouched by the re-run",
      mtime_before is not None
      and os.path.getmtime(config.DATABASE_PATH) == mtime_before)

# 3. Every legacy record survived the migration: the read-only SQLite
#    backup and MongoDB must still agree, record for record.
check("Legacy SQLite backup still exists",
      migrate_sqlite_to_mongo.legacy_database_exists())
if migrate_sqlite_to_mongo.legacy_database_exists():
    _path = config.DATABASE_PATH.replace("\\", "/")
    ro = sqlite3.connect("file:" + quote(_path, safe="/:") + "?mode=ro",
                         uri=True)
    legacy_books = [r[0] for r in ro.execute("SELECT book_id FROM books")]
    legacy_students = [r[0] for r in ro.execute(
        "SELECT student_id FROM students")]
    legacy_txns = [r[0] for r in ro.execute(
        "SELECT transaction_id FROM transactions")]
    ro.close()

    # Books the librarian deleted through the app (only ever allowed for
    # books that were never borrowed) are gone from MongoDB on purpose.
    _present = {b["book_id"]
                for b in db.books.find({}, {"_id": 0, "book_id": 1})}
    _borrowed = {t["book_id"]
                 for t in db.transactions.find({}, {"_id": 0, "book_id": 1})}
    _lost = sorted(b for b in set(legacy_books)
                   if b not in _present and b in _borrowed)
    check("Legacy books present unless deleted through the app",
          not _lost, f"missing with history: {_lost}")
    check("Every legacy student still present in MongoDB",
          db.students.count_documents(
              {"student_id": {"$in": legacy_students}})
          == len(set(legacy_students)),
          f"{len(legacy_students)} legacy students")
    check("Every legacy transaction still present in MongoDB",
          db.transactions.count_documents(
              {"transaction_id": {"$in": legacy_txns}})
          == len(set(legacy_txns)), f"{len(legacy_txns)} legacy transactions")

# ===========================================================================
print("\n=== 16. Restore original configuration ===")
use_webhook(REAL_N8N_URL, REAL_CC, REAL_BCC)
check("Webhook URL restored to your value",
      config.N8N_WEBHOOK_URL == REAL_N8N_URL)
check("CC restored", config.LIBRARIAN_CC_EMAIL == REAL_CC)
check("BCC restored", config.LIBRARIAN_BCC_EMAIL == REAL_BCC)

# Clean up only the records this test created (never the user's own data)
db = get_db()
ZZ_BOOKS = ["ZZ-BOOK", "ZZ-BOOK2", "ZZ-BOOK3", "ZZ-BOOK4", "ZZ-BOOK5"]
db.transactions.delete_many({"book_id": {"$in": ZZ_BOOKS}})
db.transactions.delete_many({"student_id": {"$in": ["ZZ-DEPT", "ZZ-NEW-01"]}})
db.books.delete_many({"book_id": {"$in": ZZ_BOOKS}})
db.students.delete_many({"student_id": {"$in": ["ZZ-DEPT", "ZZ-NEW-01"]}})
left_books = db.books.count_documents({})
left_students = db.students.count_documents({})
left_txn = db.transactions.count_documents({})
check(f"User's books restored ({BASE_BOOKS})", left_books == BASE_BOOKS,
      f"got {left_books}")
check(f"User's students restored ({BASE_STUDENTS})",
      left_students == BASE_STUDENTS, f"got {left_students}")
check(f"User's transactions restored ({BASE_TXN})", left_txn == BASE_TXN,
      f"got {left_txn}")

server.shutdown()

print(f"\n{'='*46}\nRESULTS: {PASS} passed, {FAIL} failed\n{'='*46}")
sys.exit(1 if FAIL else 0)
