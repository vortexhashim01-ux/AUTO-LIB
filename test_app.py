"""
AUTOLIB - End-to-end test script.
Exercises every major feature against the running server.
"""
import os
import re
import sys
from datetime import date, timedelta

import requests

# Override with AUTOLIB_TEST_BASE when running against a sandbox instance
BASE = os.environ.get("AUTOLIB_TEST_BASE", "http://127.0.0.1:5000")
PASS, FAIL = 0, 0
s = requests.Session()

# The three authorized accounts live in .env (see MAIN.AUTHORIZED_USERS).
# Login is by email + password; there is no public registration any more.
# Credentials are re-read from .env at every login so an edit made to .env
# while this suite runs is always picked up.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import MAIN as _config  # noqa: E402  (loads .env into os.environ)
from dotenv import dotenv_values  # noqa: E402

ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")


def accounts():
    """(email, password) pairs currently in .env - read fresh on every call."""
    vals = dotenv_values(ENV_FILE)
    pairs = [(vals.get(f"USER_{i}_EMAIL") or "",
              vals.get(f"USER_{i}_PASSWORD") or "") for i in (1, 2, 3)]
    pairs = [(e, p) for e, p in pairs if e and p]
    if not pairs:
        sys.exit("No authorized accounts found in .env")
    return pairs


def login_creds():
    """The primary account, re-read from .env at call time."""
    return accounts()[0]


def day(offset):
    """A YYYY-MM-DD date `offset` days from today, so the loan windows used
    below stay valid whenever the suite is run."""
    return (date.today() + timedelta(days=offset)).isoformat()


# ---------------------------------------------------------------------------
# MongoDB - discover real records and purge leftovers from earlier runs.
# Only the IDs owned by this test are ever touched here; real data is never
# deleted (and everything this test creates is removed again at the end).
# ---------------------------------------------------------------------------
sys.path.insert(0, r"E:\COLLEGE\AUTOLIB")
from database import get_db  # noqa: E402

db = get_db()

TEST_BOOK_IDS = ["B001", "B002", "B003", "B004", "B005"]
TEST_STUDENT_IDS = ["S001", "S002"]

db.transactions.delete_many({"book_id": {"$in": TEST_BOOK_IDS}})
db.transactions.delete_many({"student_id": {"$in": TEST_STUDENT_IDS}})
db.books.delete_many({"book_id": {"$in": TEST_BOOK_IDS}})
db.students.delete_many({"student_id": {"$in": TEST_STUDENT_IDS}})

# A real book from the shared database, used by the optional
# "Find Existing Book" flow exercised in section 7.
EXISTING_BOOK = db.books.find_one({"available": 1}) or db.books.find_one({})


def check(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {label}")
    else:
        FAIL += 1
        print(f"  [FAIL] {label} {extra}")


def csrf():
    """CSRF token is session-wide; grab it from a page that always has a form."""
    r = s.get(BASE + "/books/add")
    m = re.search(r'name="csrf_token" value="([^"]+)"', r.text)
    return m.group(1) if m else None


print("\n=== 1. Server & routing ===")
r = s.get(BASE + "/", allow_redirects=False)
check("GET / redirects away from raw root", r.status_code in (302, 303))
r = s.get(BASE + "/setup", allow_redirects=False)
check("GET /setup redirects to login (registration disabled)",
      r.status_code in (302, 303) and "/login" in r.headers["Location"])
check("GET /login reachable", s.get(BASE + "/login").status_code == 200)
r = s.get(BASE + "/dashboard", allow_redirects=False)
check("Unauthenticated /dashboard blocked -> login",
      r.status_code == 302 and "/login" in r.headers["Location"])

print("\n=== 2. Registration disabled ===")
r = s.get(BASE + "/setup")                # follows the redirect to /login
check("Setup flash explains registration is disabled",
      "Account creation is disabled" in r.text)
check("No registration form offered",
      'name="confirm"' not in r.text and 'name="email"' not in r.text)
r = s.post(BASE + "/setup", data={
    "csrf_token": csrf(), "username": "newlib", "email": "newlib@college.edu",
    "password": "secret123", "confirm": "secret123",
}, allow_redirects=False)
check("POST /setup cannot create an account",
      r.status_code in (302, 303) and "login" in r.headers["Location"])
check("Login page renders", "AUTOLIB" in s.get(BASE + "/login").text)

print("\n=== 3. Login security ===")
r = s.post(BASE + "/login", data={"csrf_token": csrf(),
                                  "username": login_creds()[0],
                                  "password": "wrong"},
           allow_redirects=False)
check("Wrong password rejected",
      r.status_code == 200 and "Invalid password" in r.text)
r = s.post(BASE + "/login", data={"csrf_token": csrf(),
                                  "username": "intruder@college.edu",
                                  "password": "secret123"},
           allow_redirects=False)
check("Unauthorized email rejected",
      r.status_code == 200 and "not authorized" in r.text)
r = s.get(BASE + "/dashboard", allow_redirects=False)
check("Still not logged in", r.status_code == 302)

for email, password in accounts():
    r = s.post(BASE + "/login", data={"csrf_token": csrf(), "username": email,
                                      "password": password},
               allow_redirects=False)
    check(f"Login accepted for {email}",
          r.status_code == 302 and "dashboard" in r.headers["Location"])
    s.get(BASE + "/logout")

LOGIN_EMAIL, LOGIN_PASSWORD = login_creds()
r = s.post(BASE + "/login", data={"csrf_token": csrf(), "username": LOGIN_EMAIL,
                                  "password": LOGIN_PASSWORD},
           allow_redirects=False)
check("Correct login accepted",
      r.status_code == 302 and "dashboard" in r.headers["Location"])
check("Dashboard loads when authed", "Total Books" in s.get(BASE + "/dashboard").text)

print("\n=== 4. CSRF protection ===")
r = s.post(BASE + "/books/add", data={"book_id": "X1", "name": "n", "author": "a",
                                      "category": "Other", "condition": "New"},
           allow_redirects=False)
check("POST without CSRF token rejected",
      r.status_code == 302 and "dashboard" in r.headers["Location"])

print("\n=== 5. Book management ===")
def add_book(bid, name, author, cat="Computer Science", cond="New", avail=True,
             isbn="0012345678X"):
    data = {"csrf_token": csrf(), "book_id": bid, "name": name, "author": author,
            "isbn": isbn, "category": cat, "condition": cond, "description": "test"}
    if avail:
        data["available"] = "1"
    return s.post(BASE + "/books/add", data=data, allow_redirects=False)

r = add_book("B001", "Python Programming", "John Smith")
check("Add book B001", r.status_code == 302 and "books" in r.headers["Location"])
check("B001 saved with ISBN leading zeros",
      "0012345678X" in s.get(BASE + "/books/B001").text)

r = add_book("B001", "Duplicate", "X")
check("Duplicate Book ID rejected", r.status_code == 200 and "already exists" in r.text)

add_book("B002", "Clean Code", "Robert Martin", cat="Literature", cond="Good")
add_book("B003", "Physics Vol 1", "Halliday", cat="Physics", cond="Damaged")
add_book("B004", "AI Basics", "Russell", cat="Artificial Intelligence", cond="New")

r = s.get(BASE + "/books?q=python")
check("Search by name", "Python Programming" in r.text and "Clean Code" not in r.text)
r = s.get(BASE + "/books?category=Physics")
check("Filter by category", "Physics Vol 1" in r.text and "Clean Code" not in r.text)
r = s.get(BASE + "/books?availability=available&q=B001")
check("Filter available", "B001" in r.text)
r = s.get(BASE + "/books?q=zzzz")
check("Empty state shown", "No books found" in r.text)
r = s.get(BASE + "/books?q=0012345678X")
check("Search by ISBN", "Python Programming" in r.text)

r = s.post(BASE + "/books/B001/edit", data={
    "csrf_token": csrf(), "book_id": "B001", "name": "Python Programming 3rd Ed",
    "author": "John Smith", "isbn": "0012345678X", "category": "Computer Science",
    "condition": "Good", "available": "1", "description": "updated"},
    allow_redirects=False)
check("Edit book", r.status_code == 302
      and "Python Programming 3rd Ed" in s.get(BASE + "/books?q=B001").text)
check("Book detail page", "Borrowing History" in s.get(BASE + "/books/B001").text)

print("\n=== 6. Student management ===")
def add_student(sid, name, dept="Computer Science"):
    data = {"csrf_token": csrf(), "student_id": sid, "name": name,
            "department": dept, "year": "2nd Year", "section": "A",
            "email": f"{sid.lower()}@college.edu", "phone": "9876543210"}
    return s.post(BASE + "/students/add", data=data, allow_redirects=False)

r = add_student("S001", "Priya Sharma")
check("Add student S001", r.status_code == 302)
r = add_student("S001", "Duplicate")
check("Duplicate Student ID rejected", r.status_code == 200 and "already exists" in r.text)
add_student("S002", "Rahul Verma", dept="Mechanical Engineering")
s.get(BASE + "/students")                      # consume any pending flash

r = s.get(BASE + "/students?q=priya")
check("Search students", "Priya Sharma" in r.text and "Rahul Verma" not in r.text)
r = s.get(BASE + "/students?department=Mechanical Engineering")
check("Filter by department", "Rahul Verma" in r.text and "Priya Sharma" not in r.text)

r = s.post(BASE + "/students/S001/edit", data={
    "csrf_token": csrf(), "student_id": "S001", "name": "Priya Sharma",
    "department": "Computer Science", "year": "3rd Year", "section": "B",
    "email": "priya@college.edu", "phone": "1111111111"}, allow_redirects=False)
check("Edit student", r.status_code == 302
      and "3rd Year" in s.get(BASE + "/students").text)
check("Student detail page", "Borrowing History" in s.get(BASE + "/students/S001").text)

print("\n=== 7. Issue book ===")
# Student details are entered manually now (the database lookup is optional).
# These values match what sections 5/6 stored, so no record gets modified.
STUDENT_DETAILS = {
    "S001": {"student_name": "Priya Sharma", "department": "Computer Science",
             "year": "3rd Year", "section": "B", "student_email": "priya@college.edu"},
    "S002": {"student_name": "Rahul Verma", "department": "Mechanical Engineering",
             "year": "2nd Year", "section": "A", "student_email": "s002@college.edu"},
}


def issue(sid, bid, idate, rdate):
    # The browser auto-fills Book Name / Author / Category from the selected
    # book (see the <script> in issue_book.html), so the raw POST below must
    # send them too - the backend requires them on every issue.
    b = db.books.find_one({"book_id": bid}) or {}
    data = {"csrf_token": csrf(), "student_roll": sid, "book_id": bid,
            "issue_date": idate, "return_date": rdate,
            "book_name": b.get("name", ""),
            "book_author": b.get("author", ""),
            "book_category": b.get("category", "")}
    data.update(STUDENT_DETAILS[sid])
    return s.post(BASE + "/issue", data=data, allow_redirects=False)

# The Book Name / Author / Category fields on the issue form are all
# editable now - none of them may be readonly.
page = s.get(BASE + "/issue").text
tags = re.findall(r'<input[^>]*name="book_(?:name|author|category)"[^>]*>', page)
check("Book fields editable (not readonly)",
      len(tags) == 3 and all("readonly" not in t for t in tags),
      f"got {len(tags)} fields")

# The optional "Find Existing Book" flow loads a real MongoDB record.
find_target = (EXISTING_BOOK or {}).get("book_id", "B001")
r = s.post(BASE + "/issue", data={
    "csrf_token": csrf(), "student_roll": "", "book_id": "__find__",
    "book_search": find_target, "find_book": "1",
    "issue_date": day(0), "return_date": day(14)}, allow_redirects=False)
check("Find Existing Book loads record",
      r.status_code == 200 and "Details loaded for" in r.text)

r = issue("S001", "B001", day(-11), day(1))
check("Issue B001 to S001", r.status_code == 302 and "issued" in r.headers["Location"])
check("Book now unavailable", "Unavailable" in s.get(BASE + "/books?q=B001").text)

r = issue("S002", "B001", day(-10), day(16))
check("Issuing unavailable book blocked", "unavailable" in r.text.lower())

r = issue("S002", "B002", day(4), day(-2))
check("Return date before issue date rejected", "cannot be before" in r.text)

# Two rapid issues in the same second - regression test for txn ID collision
r1 = issue("S002", "B002", day(-10), day(18))
r2 = issue("S001", "B003", day(-22), day(-11))   # deliberately overdue
check("Issue B002 to S002", r1.status_code == 302 and "issued" in r1.headers["Location"])
check("Issue B003 to S001 (same second)", r2.status_code == 302 and "issued" in r2.headers["Location"])
s.get(BASE + "/issued")

issued = s.get(BASE + "/issued").text
check("Issued table shows all records",
      "Python Programming 3rd Ed" in issued and "Clean Code" in issued
      and "Physics Vol 1" in issued)
check("Issued table has status badge", "Issued" in issued)
r = s.get(BASE + "/issued?q=S001")
check("Search issued by student ID",
      "Priya Sharma" in r.text and "Rahul Verma" not in r.text)

print("\n=== 8. Overdue detection ===")
r = s.get(BASE + "/overdue")
check("Overdue page lists past-due loan",
      "Priya Sharma" in r.text and "Physics Vol 1" in r.text)
check("Overdue days computed", re.search(r"\d+ days", r.text) is not None)
check("Future-due loan NOT flagged overdue", "Python Programming 3rd Ed" not in r.text)
check("Rahul's future loan NOT overdue", "Clean Code" not in r.text)

print("\n=== 9. Return book ===")
r = s.get(BASE + "/return?q=TXN")
check("Search returns active txns", "Python Programming 3rd Ed" in r.text)
r = s.get(BASE + "/return?q=S001")
check("Search by student ID", "Priya Sharma" in r.text)

page = s.get(BASE + "/return?q=B001").text
m = re.findall(r'name="transaction_id" value="([^"]+)"', page)
check("Found B001 transaction id", len(m) == 1, f"got {len(m)}")
tid_b001 = m[0]

r = s.post(BASE + "/return", data={"csrf_token": csrf(), "transaction_id": tid_b001,
                                   "actual_return_date": day(0)},
           allow_redirects=True)
check("Process return", "returned successfully" in r.text)
check("Book available again after return",
      re.search(r"B001.*?Available",
                s.get(BASE + "/books?q=B001").text, re.S) is not None)

returned = s.get(BASE + "/returned").text
check("Returned table has record",
      "Python Programming 3rd Ed" in returned and day(0) in returned)
check("Returned status badge", "Returned" in returned)

r = s.post(BASE + "/return", data={"csrf_token": csrf(), "transaction_id": tid_b001,
                                   "actual_return_date": day(0)},
           allow_redirects=True)
check("Duplicate return blocked", "already been returned" in r.text)

# Return the overdue loan too (B003), then Rahul's loan (B002)
for bid in ("B003", "B002"):
    page = s.get(BASE + f"/return?q={bid}").text
    m = re.findall(r'name="transaction_id" value="([^"]+)"', page)
    if not m:
        check(f"Active txn found for {bid}", False, "not on return page")
        continue
    r = s.post(BASE + "/return", data={"csrf_token": csrf(), "transaction_id": m[0],
                                       "actual_return_date": day(0)},
               allow_redirects=True)
    check(f"Return {bid}", "returned successfully" in r.text)

check("Overdue cleared after return", "Priya Sharma" not in s.get(BASE + "/overdue").text)

print("\n=== 10. Dashboard stats (real DB values) ===")
d = s.get(BASE + "/dashboard").text
for label in ["Total Books", "Available Books", "Issued Books", "Total Students",
              "Overdue Books", "Returned Today"]:
    check(f"Dashboard stat: {label}", label in d)
check("Recent transactions shown", "TXN-" in d)
check("Category statistics present", "Computer Science" in d)
check("Quick actions present", "Quick Actions" in d)

print("\n=== 11. n8n behaviour ===")
# The webhook URL is now configured by default, so assert the indicator is
# present and that both notification paths stay safe whether n8n answers or
# not (never crash, never lie about delivery).
check("n8n indicator present",
      "n8n connected" in d or "n8n not configured" in d)
r = s.get(BASE + "/reports/daily", allow_redirects=True)
check("Daily report works",
      "Daily library report sent to n8n." in r.text
      or "n8n webhook is not configured" in r.text
      or "n8n rejected the payload" in r.text
      or "n8n is unavailable or returned an error" in r.text, r.text[:200])
r = s.get(BASE + "/overdue?notify=1", allow_redirects=True)
check("Overdue notify safe",
      "overdue notification" in r.text
      or "n8n webhook is not configured" in r.text
      or "n8n is unavailable or returned an error" in r.text, r.text[:200])

print("\n=== 12. Deletion rules ===")
r = s.post(BASE + "/books/B001/delete", data={"csrf_token": csrf()},
           allow_redirects=True)
check("Book with history not deleted", "borrowing history" in r.text)
r = s.post(BASE + "/students/S002/delete", data={"csrf_token": csrf()},
           allow_redirects=True)
check("Student with history deactivated", "deactivated" in r.text)

r = add_book("B005", "Temp Book", "Nobody", cat="Other")
check("Add temp book", r.status_code == 302)
r = s.post(BASE + "/books/B005/delete", data={"csrf_token": csrf()},
           allow_redirects=True)
# Match the exact book link - a plain "B005" substring also matches other
# real records such as LIB005, which would report a false failure.
check("Clean book deleted",
      "/books/B005" not in s.get(BASE + "/books").text
      and "deleted" in r.text)

print("\n=== 13. Logout & route protection ===")
s.get(BASE + "/logout")
for path in ("/dashboard", "/books", "/students", "/issue", "/overdue"):
    r = s.get(BASE + path, allow_redirects=False)
    check(f"{path} blocked after logout", r.status_code == 302)

print("\n=== 14. 404 ===")
LOGIN_EMAIL, LOGIN_PASSWORD = login_creds()
s.post(BASE + "/login", data={"csrf_token": csrf(), "username": LOGIN_EMAIL,
                              "password": LOGIN_PASSWORD})
r = s.get(BASE + "/books/NOPE")
check("Unknown book -> 404 page", r.status_code == 404 and "404" in r.text)
r = s.get(BASE + "/students/NOPE")
check("Unknown student -> 404 page", r.status_code == 404)

# ---------------------------------------------------------------------------
# Cleanup - remove every record this test created so the shared MongoDB is
# left exactly as it was found (real data is never touched).
# ---------------------------------------------------------------------------
db.transactions.delete_many({"book_id": {"$in": TEST_BOOK_IDS}})
db.transactions.delete_many({"student_id": {"$in": TEST_STUDENT_IDS}})
db.books.delete_many({"book_id": {"$in": TEST_BOOK_IDS}})
db.students.delete_many({"student_id": {"$in": TEST_STUDENT_IDS}})

print(f"\n{'='*46}\nRESULTS: {PASS} passed, {FAIL} failed\n{'='*46}")
sys.exit(1 if FAIL else 0)
