"""Final smoke test: hit every route and the static stylesheet."""
import os
import re
import sys

import requests

BASE = "http://127.0.0.1:5000"

# Real record IDs are discovered from MongoDB - never assumed (there is no
# B001 / S001 any more; IDs look like LIB001..LIB012, "20", roll numbers...).
sys.path.insert(0, r"E:\COLLEGE\AUTOLIB")
import MAIN as _config  # noqa: E402  (loads .env into os.environ)
from database import get_db  # noqa: E402

# Credentials come from .env so password edits never break this suite.
from dotenv import dotenv_values  # noqa: E402
_ENV = dotenv_values(os.path.join(r"E:\COLLEGE\AUTOLIB", ".env"))
LOGIN_EMAIL = _ENV.get("USER_1_EMAIL") or ""
LOGIN_PASSWORD = _ENV.get("USER_1_PASSWORD") or ""

db = get_db()
BOOK_ID = (db.books.find_one({}) or {}).get("book_id", "NOPE")
STUDENT_ID = (db.students.find_one({}) or {}).get("student_id", "NOPE")

# Throwaway records: created below and deleted again by POST_ROUTES, so the
# destructive delete routes only ever touch records this test created -
# real books / students are never posted to.
TMP_BOOK = "SMOKE-BOOK-DELETE"
TMP_STUDENT = "SMOKE-STUDENT-DELETE"
db.transactions.delete_many({"book_id": TMP_BOOK})
db.transactions.delete_many({"student_id": TMP_STUDENT})
db.books.delete_one({"book_id": TMP_BOOK})
db.students.delete_one({"student_id": TMP_STUDENT})

s = requests.Session()


def csrf(path):
    r = s.get(BASE + path)
    m = re.search(r'name="csrf_token" value="([^"]+)"', r.text)
    return m.group(1) if m else ""


def login():
    s.post(BASE + "/login", data={"csrf_token": csrf("/login"),
                                  "username": LOGIN_EMAIL,
                                  "password": LOGIN_PASSWORD})


login()

GET_ROUTES = [
    "/", "/dashboard", "/books", "/books/add", f"/books/{BOOK_ID}",
    f"/books/{BOOK_ID}/edit", "/students", "/students/add",
    f"/students/{STUDENT_ID}", f"/students/{STUDENT_ID}/edit", "/issue",
    "/issued", "/return", "/returned", "/overdue", "/reports/daily",
    "/transactions", "/transactions?status=Issued",
    "/returned?when=today",
    "/logout", "/does-not-exist",
]
POST_ROUTES = [f"/books/{TMP_BOOK}/delete", f"/students/{TMP_STUDENT}/delete"]

bad = []

print("GET routes")
for path in GET_ROUTES:
    r = s.get(BASE + path, allow_redirects=False)
    ok = r.status_code in (200, 302, 404)
    print(f"  {'OK ' if ok else 'BAD'}  {r.status_code:>3}  {path}")
    if not ok:
        bad.append(path)

# re-login after /logout above
login()

# Create the throwaway records the destructive POSTs below are allowed to
# delete (a missing record makes the delete 404, which is reported as BAD).
s.post(BASE + "/books/add", data={
    "csrf_token": csrf("/books/add"), "book_id": TMP_BOOK,
    "name": "Smoke Test Book", "author": "Nobody", "isbn": "",
    "category": "Other", "condition": "New", "available": "1",
    "description": "throwaway record created by test_routes.py"},
    allow_redirects=False)
s.post(BASE + "/students/add", data={
    "csrf_token": csrf("/students/add"), "student_id": TMP_STUDENT,
    "name": "Smoke Test Student", "department": "Other", "year": "1st Year",
    "section": "A", "email": "", "phone": ""},
    allow_redirects=False)

print("POST routes")
for path in POST_ROUTES:
    r = s.post(BASE + path, data={"csrf_token": csrf("/books")},
               allow_redirects=False)
    ok = r.status_code in (200, 302)
    print(f"  {'OK ' if ok else 'BAD'}  {r.status_code:>3}  {path}")
    if not ok:
        bad.append(path)

css = s.get(BASE + "/static/css/style.css")
print(f"  {'OK ' if css.status_code == 200 else 'BAD'}  {css.status_code:>3}  "
      f"/static/css/style.css ({len(css.text)} bytes)")
if css.status_code != 200:
    bad.append("css")

print()
print("ALL ROUTES OK" if not bad else f"FAILURES: {bad}")
sys.exit(1 if bad else 0)
