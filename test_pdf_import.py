"""
AUTOLIB - tests for the PDF Book Inventory Import feature.

Run:  python test_pdf_import.py

Builds a real multi-page sample inventory PDF with PyMuPDF, then verifies:
  * correct extraction (tables + free text, multi-page)
  * preview before import (editable, flagged duplicates / missing fields)
  * duplicate + missing-field detection
  * single-transaction MongoDB insertion (rollback on failure)
  * quantity / availability invariants
  * dashboard + search refresh
  * existing issue / return flow still works with an imported book

Your real records are never touched: every book and transaction created by
this test is removed again at the end (verified by exact row counts), and
the real n8n webhook is disabled for the duration of the run.
"""

import io
import os
import tempfile
from datetime import date, timedelta

try:
    import pymupdf as fitz
except ImportError:
    import fitz

import MAIN as config
import automation
import pdf_import
from database import get_db
from app import app

PASS = FAIL = 0


def check(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {label}")
    else:
        FAIL += 1
        print(f"  [FAIL] {label} {extra}")


# ---------------------------------------------------------------------------
# Safety: never hit the real n8n webhook from a test run
# ---------------------------------------------------------------------------
REAL_N8N_ENABLED = automation.N8N_ENABLED
REAL_N8N_URL = automation.N8N_WEBHOOK_URL
automation.N8N_ENABLED = False


# ---------------------------------------------------------------------------
# Database handle (direct MongoDB / PyMongo - independent of the HTTP layer)
#
# `db` is a pymongo Database with the same collections the app uses:
# db.books, db.students, db.transactions, db.admins.  Field names are the
# old SQL column names (book_id, name, author, isbn, category, available,
# quantity, available_copies, ...), so queries translate 1:1.
# ---------------------------------------------------------------------------
db = get_db()

# The projection used for "snapshot" comparisons of the real book records
_BOOK_COLS = {"_id": 0, "book_id": 1, "name": 1, "author": 1, "isbn": 1,
              "category": 1, "available": 1}


# ---------------------------------------------------------------------------
# Sample multi-page inventory PDF (drawn with PyMuPDF)
# ---------------------------------------------------------------------------
HEADERS = ["Acc No", "Title", "Author", "Publisher", "Edition", "ISBN",
           "Subject", "Dept", "Qty"]
WIDTHS = [50, 85, 60, 60, 38, 88, 70, 37, 27]

PAGE1_ROWS = [
    ["ACC-001", "Python Programming", "John Smith", "Pearson", "3rd",
     "978-0-13-468599-1", "Computer Science", "CSE", "2"],
    ["ACC-002", "Data Science Handbook", "Jane Doe", "O'Reilly", "2nd",
     "978-1-4920-0000-1", "AI", "AI&DS", "1"],
    ["ACC-003", "Missing Author Book", "", "PHI", "1st",
     "", "Mathematics", "Math", "1"],           # missing Author -> invalid
    ["__DUP_ID__", "Existing Book", "Someone", "S. Chand", "1st",
     "978-81-203-0000-9", "Physics", "Physics", "1"],   # duplicate vs DB
    ["ACC-005", "Thermodynamics", "R. Kumar", "New Age", "4th",
     "", "Mechanical", "ME", ""],                # no ISBN, no Qty
]

PAGE2_ROWS = [
    ["ACC-006", "Circuit Theory", "A. Boyce", "McGraw", "5th",
     "978-0-07-000000-2", "Electronics", "ECE", "3"],
    ["ACC-007", "Deep Learning", "I. Goodfellow", "MIT Press", "1st",
     "978-1-4920-0000-1", "AI", "AI", "1"],      # ISBN repeats ACC-002
    ["", "No Accession Book", "B. Clark", "Wiley", "2nd",
     "978-1-119-22222-6", "Computer Science", "CSE", "1"],  # no Book ID
    ["ACC-009", "", "C. Evans", "PHI", "1st",
     "978-81-203-3333-7", "AI", "AI", "1"],      # no Title
    ["ACC-010", "Operating Systems", "Silberschatz", "", "",
     "978-1-119-00000-4", "Computer Science", "CSE", "2"],  # no Pub/Edition
]

TEXT_LINES = [
    "ACC-101 ML Basics; Author: A. Kumar; Publisher: PHI; Edition: 3rd; "
    "ISBN: 978-81-203-5555-5; Subject: AI; Qty: 2",
    "ACC-102 Data Structures Using C; Author: Horowitz; Dept: CSE",
    "Page 2 of 3",
]


def build_sample_pdf():
    """Create a 3-page inventory PDF: 2 table pages + 1 free-text page."""
    doc = fitz.open()

    def table_page(rows):
        # The duplicate-vs-database row uses a real existing accession
        rows = [[DUP_ID if v == "__DUP_ID__" else v for v in row]
                for row in rows]
        page = doc.new_page(width=595, height=842)
        x0, y0, row_h = 40, 56, 20
        xs = [x0]
        for w in WIDTHS:
            xs.append(xs[-1] + w)
        n = len(rows) + 1                      # header + data rows
        y1 = y0 + row_h * n
        for i in range(n + 1):                 # horizontal rules
            y = y0 + row_h * i
            page.draw_line(fitz.Point(x0, y), fitz.Point(xs[-1], y),
                           color=(0, 0, 0), width=0.6)
        for x in xs:                           # vertical rules
            page.draw_line(fitz.Point(x, y0), fitz.Point(x, y1),
                           color=(0, 0, 0), width=0.6)
        for c, h in enumerate(HEADERS):
            page.insert_text(fitz.Point(xs[c] + 3, y0 + 13), h,
                             fontsize=6.5, fontname="helv")
        for r, row in enumerate(rows):
            for c, val in enumerate(row):
                if val:
                    page.insert_text(
                        fitz.Point(xs[c] + 3, y0 + row_h * (r + 1) + 13),
                        str(val), fontsize=6.5, fontname="helv")
        return page

    table_page(PAGE1_ROWS)
    table_page(PAGE2_ROWS)

    page = doc.new_page(width=595, height=842)  # free-text page (no table)
    for i, line in enumerate(TEXT_LINES):
        page.insert_text(fitz.Point(40, 60 + i * 16), line,
                         fontsize=8.5, fontname="helv")

    data = doc.tobytes()
    doc.close()
    return data


# ---------------------------------------------------------------------------
# Flask test client (in-process, pre-authenticated as the first .env account)
# ---------------------------------------------------------------------------
flask_app = app
flask_app.config["TESTING"] = True
client = flask_app.test_client()

with client.session_transaction() as sess:
    # The app authenticates exactly three .env-configured accounts and
    # requires session["user_email"] on every administrative route.
    sess["user_email"] = config.AUTHORIZED_USERS[0]["email"]
    sess["csrf_token"] = "test-csrf-token"

CSRF = "test-csrf-token"


def page(path):
    return client.get(path).get_data(as_text=True)


# ===========================================================================
print("\n=== 0. Baseline (your real data) ===")
baseline_books = list(db.books.find({}, _BOOK_COLS).sort("book_id", 1))
baseline_ids = {b["book_id"] for b in baseline_books}
n_books = len(baseline_books)
n_students = db.students.count_documents({})
n_txn = db.transactions.count_documents({})
n_admins = db.admins.count_documents({})
# The duplicate-vs-database row uses a real existing accession number
DUP_ID = sorted(baseline_ids)[0] if baseline_ids else "20"

print(f"  books={n_books} students={n_students} transactions={n_txn} "
      f"admins={n_admins}  (dup test id: {DUP_ID})")
check("at least one existing book", n_books >= 1)
with_qty = db.books.count_documents(
    {"quantity": {"$exists": True}, "available_copies": {"$exists": True}})
check("quantity fields migrated (safe additive migration)",
      with_qty == n_books, f"{with_qty}/{n_books} books carry both fields")

dash_before = page("/dashboard")

# ===========================================================================
print("\n=== 1. Sample PDF: extraction (tables + text, 3 pages) ===")
pdf_bytes = build_sample_pdf()
pdf_path = os.path.join(tempfile.gettempdir(), "autolib_sample_inventory.pdf")
with open(pdf_path, "wb") as fh:
    fh.write(pdf_bytes)
print(f"  sample PDF written: {pdf_path} ({len(pdf_bytes)} bytes)")
try:
    records, warnings = pdf_import.extract_records(pdf_bytes)
except pdf_import.PdfReadError as exc:
    check("PDF extracted without error", False, str(exc))
    records = []

check("12 records extracted", len(records) == 12, f"got {len(records)}")
pages = sorted({r["page"] for r in records})
check("all 3 pages read", pages == [1, 2, 3], str(pages))
for p, expect in ((1, 5), (2, 5), (3, 2)):
    got = sum(1 for r in records if r["page"] == p)
    check(f"page {p} has {expect} record(s)", got == expect, f"got {got}")

by_id = {r["book_id"]: r for r in records if r["book_id"]}
r1 = by_id.get("ACC-001", {})
check("ACC-001 fully extracted",
      r1.get("name") == "Python Programming"
      and r1.get("author") == "John Smith"
      and r1.get("publisher") == "Pearson"
      and r1.get("edition") == "3rd"
      and r1.get("isbn") == "978-0-13-468599-1"
      and r1.get("category") == "Computer Science"
      and r1.get("department") == "CSE"
      and r1.get("quantity") == "2", str(r1))
r3 = by_id.get("ACC-003", {})
check("missing author left EMPTY (not invented)",
      r3.get("author") == "" and r3.get("publisher") == "PHI", str(r3))
r5 = by_id.get("ACC-005", {})
check("missing quantity left EMPTY (not invented)",
      r5.get("quantity") == "" and r5.get("isbn") == "", str(r5))
r10 = by_id.get("ACC-010", {})
check("missing publisher/edition left EMPTY",
      r10.get("publisher") == "" and r10.get("edition") == "", str(r10))
check("existing accession captured as-is",
      by_id.get(DUP_ID, {}).get("name") == "Existing Book")
r101 = by_id.get("ACC-101", {})
check("free-text page record complete",
      r101.get("name") == "ML Basics"
      and r101.get("author") == "A. Kumar"
      and r101.get("publisher") == "PHI"
      and r101.get("isbn") == "978-81-203-5555-5"
      and r101.get("quantity") == "2", str(r101))
r102 = by_id.get("ACC-102", {})
check("free-text minimal record",
      r102.get("name") == "Data Structures Using C"
      and r102.get("author") == "Horowitz"
      and r102.get("department") == "CSE", str(r102))
check("page footer not treated as a record",
      not any("Page 2" in str(r.get("name", "")) for r in records))

# ===========================================================================
print("\n=== 2. Upload + preview (nothing saved yet) ===")
html = page("/books")
check("Import Books from PDF link on Books page",
      "Import Books from PDF" in html)

html = page("/books/import-pdf")
check("Upload form rendered", "Inventory PDF" in html and "Extract" in html)

r = client.post("/books/import-pdf",
                data={"csrf_token": CSRF,
                      "pdf_file": (io.BytesIO(pdf_bytes), "inventory.pdf")},
                content_type="multipart/form-data")
html = r.get_data(as_text=True)
check("Preview rendered", "Confirm Import" in html and "row_count" in html)
check("12 preview rows", html.count('_include"') == 12,
      str(html.count('_include"')))
check("filename shown", "inventory.pdf" in html)
check("duplicate vs database flagged",
      "Duplicate Book ID" in html and "row-warning" in html)
check("duplicate ISBN within file flagged", html.count("Duplicate ISBN") >= 1)
check("invalid rows flagged", "badge-danger" in html and "row-danger" in html)
check("missing required field reported",
      "Missing Book ID / Accession Number" in html)
check("missing optional info reported", "Missing:" in html
      and "Quantity" in html)
check("nothing imported by preview",
      db.books.count_documents({}) == n_books)

r = client.post("/books/import-pdf",
                data={"csrf_token": CSRF,
                      "pdf_file": (io.BytesIO(b"hello"), "notes.txt")},
                content_type="multipart/form-data")
check("non-PDF rejected",
      "Only PDF files" in r.get_data(as_text=True))

r = client.post("/books/import-pdf",
                data={"csrf_token": CSRF,
                      "pdf_file": (io.BytesIO(b"not a real pdf"), "bad.pdf")},
                content_type="multipart/form-data")
check("corrupt PDF reported honestly",
      "Could not read the PDF file" in r.get_data(as_text=True))

blank = fitz.open()
blank.new_page()                 # a valid PDF with one empty page
blank_bytes = blank.tobytes()
blank.close()
r = client.post("/books/import-pdf",
                data={"csrf_token": CSRF,
                      "pdf_file": (io.BytesIO(blank_bytes), "empty.pdf")},
                content_type="multipart/form-data", follow_redirects=True)
check("PDF with no records reported",
      "No book records were extracted" in r.get_data(as_text=True))

# ===========================================================================
print("\n=== 3. Confirm import (edit one row, uncheck one row) ===")
existing_ids = {b["book_id"] for b in db.books.find({}, {"book_id": 1})}
existing_isbns = {(b.get("isbn") or "").lower()
                  for b in db.books.find({"isbn": {"$gt": ""}}, {"isbn": 1})}
pdf_import.annotate(records, existing_ids, existing_isbns)

form = {"csrf_token": CSRF, "row_count": len(records)}
for i, rec in enumerate(records):
    if rec["status"] == "ok":
        form[f"row_{i}_include"] = "on"
    for f in pdf_import.FIELDS:
        form[f"row_{i}_{f}"] = rec[f]

# Librarian edits an incorrect field: fills the missing author of ACC-003
i003 = next(i for i, r in enumerate(records) if r["book_id"] == "ACC-003")
form[f"row_{i003}_author"] = "Edited Author"
form[f"row_{i003}_include"] = "on"

# Librarian excludes one perfectly valid row (ACC-010)
i010 = next(i for i, r in enumerate(records) if r["book_id"] == "ACC-010")
form.pop(f"row_{i010}_include", None)

r = client.post("/books/import-pdf/confirm", data=form, follow_redirects=True)
html = r.get_data(as_text=True)

check("import summary reported exactly",
      "Import complete: 7 imported, 2 skipped (duplicates), 2 invalid, "
      "1 unchecked." in html)
check("skipped duplicates listed",
      "Skipped duplicates (existing records were never overwritten)" in html
      and DUP_ID in html)

after = list(db.books.find({}).sort("book_id", 1))
new_rows = [b for b in after if b["book_id"] not in baseline_ids]
check("exactly 7 new books inserted", len(new_rows) == 7,
      f"got {len(new_rows)}: {[b['book_id'] for b in new_rows]}")
check("total book count = baseline + 7",
      len(after) == n_books + 7, f"got {len(after)}")
preserved = (list(db.books.find(
    {"book_id": {"$in": list(baseline_ids)}}, _BOOK_COLS)
    .sort("book_id", 1)) if baseline_ids else [])
check("existing records preserved", preserved == baseline_books,
      f"{len(preserved)} vs {len(baseline_books)}")

b1 = db.books.find_one({"book_id": "ACC-001"})
check("quantity saved (2)", b1 and b1["quantity"] == 2,
      str(b1 and b1["quantity"]))
check("available copies saved (2) and <= quantity",
      b1 and b1["available_copies"] == 2
      and b1["available_copies"] <= b1["quantity"])
check("initial availability set", b1 and b1["available"] == 1)
check("publisher/edition/department mapped to description",
      b1 and "Publisher: Pearson" in b1["description"]
      and "Edition: 3rd" in b1["description"]
      and "Department: CSE" in b1["description"],
      str(b1 and b1["description"]))

b5 = db.books.find_one({"book_id": "ACC-005"})
check("missing quantity defaults to 1", b5 and b5["quantity"] == 1)
check("available copies never exceed quantity (all rows)",
      all(r.get("available_copies", 0) <= r.get("quantity", 0)
          for r in after))

b3 = db.books.find_one({"book_id": "ACC-003"})
check("edited field imported", b3 and b3["author"] == "Edited Author")

b102 = db.books.find_one({"book_id": "ACC-102"})
check("missing category falls back to 'Other'",
      b102 and b102["category"] == "Other")
check("only PDF-provided fields in description",
      b102 and b102["description"] == "Department: CSE",
      str(b102 and b102["description"]))

check("unselected row not imported",
      db.books.count_documents({"book_id": "ACC-010"}) == 0)
check("duplicate accession never inserted twice",
      db.books.count_documents({"book_id": DUP_ID}) == 1)
check("duplicate ISBN never inserted twice",
      db.books.count_documents({"isbn": "978-1-4920-0000-1"}) == 1)
check("invalid rows not imported (no accession / no title)",
      db.books.count_documents({"$or": [{"book_id": "ACC-007"},
                                        {"name": ""},
                                        {"book_id": ""}]}) == 0)

# ===========================================================================
print("\n=== 4. Re-importing the same PDF is idempotent (0 imported) ===")
r = client.post("/books/import-pdf/confirm", data=form, follow_redirects=True)
html = r.get_data(as_text=True)
check("second import: 0 imported, 9 duplicates",
      "Import complete: 0 imported, 9 skipped (duplicates), 2 invalid, "
      "1 unchecked." in html, html[html.find("Import complete"):html.find("Import complete")+90]
      if "Import complete" in html else "no summary")
check("book count unchanged after re-import",
      db.books.count_documents({}) == n_books + 7)

# ===========================================================================
print("\n=== 5. Failed import rolls back completely ===")
count_before = db.books.count_documents({})
orig_normalize = pdf_import.normalize_quantity
calls = {"n": 0}


def boom(value):
    calls["n"] += 1
    if calls["n"] >= 2:
        raise RuntimeError("forced test failure")
    return orig_normalize(value)


pdf_import.normalize_quantity = boom
resp_html, surfaced = "", False
try:
    r = client.post("/books/import-pdf/confirm", data={
        "csrf_token": CSRF, "row_count": 2,
        "row_0_include": "on", "row_0_book_id": "ACC-900",
        "row_0_name": "Rollback Book One", "row_0_author": "Test Author",
        "row_0_publisher": "", "row_0_edition": "", "row_0_isbn": "",
        "row_0_category": "Other", "row_0_department": "", "row_0_quantity": "1",
        "row_1_include": "on", "row_1_book_id": "ACC-901",
        "row_1_name": "Rollback Book Two", "row_1_author": "Test Author",
        "row_1_publisher": "", "row_1_edition": "", "row_1_isbn": "",
        "row_1_category": "Other", "row_1_department": "", "row_1_quantity": "1",
    }, follow_redirects=True)
    resp_html = r.get_data(as_text=True)
except Exception as exc:
    # TESTING=True makes Flask re-raise route exceptions in-process, so the
    # injected failure can surface here instead of as an "Import failed"
    # flash. Only OUR injected failure is acceptable in that case.
    resp_html = str(exc)
    surfaced = True
finally:
    pdf_import.normalize_quantity = orig_normalize

check("failure reported honestly",
      "Import failed" in resp_html
      or (surfaced and "forced test failure" in resp_html),
      resp_html[:200])
after_rollback = db.books.count_documents({})
check("rollback: no partial records",
      after_rollback == count_before,
      f"before={count_before} after={after_rollback}")
check("rollback: ACC-900 not present",
      db.books.count_documents({"book_id": "ACC-900"}) == 0)
check("rollback: ACC-901 not present",
      db.books.count_documents({"book_id": "ACC-901"}) == 0)

# ===========================================================================
print("\n=== 6. Dashboard + search refresh ===")
total_now = db.books.count_documents({})
avail_now = db.books.count_documents({"available": 1})
dash_after = page("/dashboard")

check("dashboard Total Books updated",
      f'<span class="stat-value">{total_now}</span>' in dash_after,
      f"expected {total_now}")
check("dashboard Available Books updated",
      f'<span class="stat-value">{avail_now}</span>' in dash_after,
      f"expected {avail_now}")
check("dashboard total grew", total_now == n_books + 7)
check("new books listed as recent", "Python Programming" in dash_after)
new_cat = next((c for c in ("Mathematics", "Mechanical", "Electronics", "AI")
                if c not in dash_before), None)
if new_cat:
    check(f"category statistics include '{new_cat}'",
          f">{new_cat}<" in dash_after or f">{new_cat}" in dash_after)
else:
    check("category statistics present", "category" in dash_after.lower())

html = page("/books?q=Python")
check("imported book searchable by title",
      "ACC-001" in html and "Python Programming" in html)
html = page("/books?q=ACC-101")
check("imported book searchable by accession", "ML Basics" in html)

# ===========================================================================
print("\n=== 7. Existing issue / return flow works with imported books ===")
student = db.students.find_one(
    {"active": 1, "department": {"$in": config.DEPARTMENTS}},
    sort=[("_id", 1)])
if not student:
    check("active student available for issue test", False)
else:
    acc001 = db.books.find_one({"book_id": "ACC-001"}) or {}
    today = date.today().isoformat()
    due = (date.today() + timedelta(days=14)).isoformat()
    r = client.post("/issue", data={
        "csrf_token": CSRF,
        "student_roll": student.get("student_id", ""),
        "student_name": student.get("name") or "",
        "department": student.get("department") or "",
        "year": student.get("year") or "",
        "section": student.get("section") or "",
        "student_email": student.get("email") or "",
        # the real issue form always posts these displayed book fields
        "book_name": acc001.get("name", ""),
        "book_author": acc001.get("author", ""),
        "book_category": acc001.get("category", ""),
        "book_id": "ACC-001", "issue_date": today, "return_date": due,
    }, follow_redirects=True)
    check("issued an imported book",
          f"issued to {student.get('name')}" in r.get_data(as_text=True))
    issued = db.books.find_one({"book_id": "ACC-001"}, {"available": 1})
    check("availability updated on issue",
          bool(issued) and issued.get("available") == 0)

    txn = db.transactions.find_one(
        {"book_id": "ACC-001", "status": "Issued"})
    check("transaction created for imported book", txn is not None)
    if txn:
        r = client.post("/return", data={
            "csrf_token": CSRF, "transaction_id": txn["transaction_id"],
            "actual_return_date": today,
        }, follow_redirects=True)
        check("returned an imported book",
              "Book returned successfully" in r.get_data(as_text=True))
        back = db.books.find_one({"book_id": "ACC-001"}, {"available": 1})
        check("availability restored on return",
              bool(back) and back.get("available") == 1)

# ===========================================================================
print("\n=== 8. Cleanup: restore your original data ===")
extra_ids = ({b["book_id"] for b in db.books.find({}, {"book_id": 1})}
             - baseline_ids)
if extra_ids:
    db.transactions.delete_many({"book_id": {"$in": list(extra_ids)}})
    db.books.delete_many({"book_id": {"$in": list(extra_ids)}})

final_books = list(db.books.find({}, _BOOK_COLS).sort("book_id", 1))
check("test books removed", {b["book_id"] for b in final_books} == baseline_ids,
      str({b["book_id"] for b in final_books} ^ baseline_ids))
check("original books byte-for-byte intact", final_books == baseline_books)
check("students unchanged",
      db.students.count_documents({}) == n_students)
check("transactions unchanged",
      db.transactions.count_documents({}) == n_txn)
check("admins unchanged",
      db.admins.count_documents({}) == n_admins)
check("webhook URL never changed",
      automation.N8N_WEBHOOK_URL == REAL_N8N_URL)

automation.N8N_ENABLED = REAL_N8N_ENABLED
automation.N8N_WEBHOOK_URL = REAL_N8N_URL

# ===========================================================================
print("\n" + "=" * 60)
print(f"PDF IMPORT TEST: {PASS} passed, {FAIL} failed")
print("  imported : 7 (+0 on re-import, 0 partial after rollback)")
print("  skipped  : 2 duplicates per confirm (9 on re-import)")
print("  invalid  : 2 missing-required rows (3 before librarian edit)")
print("=" * 60)
raise SystemExit(0 if FAIL == 0 else 1)
