"""
AUTOLIB - College Library Management & Workflow Automation System
Main Flask Application

Routes are grouped by module:
  * Authentication
  * Dashboard
  * Book management
  * Student management
  * Issue / Return / Overdue management

Data layer: MongoDB (PyMongo) - one central database (`autolib`) shared by
every authorized account, so all three logins see exactly the same data.
"""

from datetime import date, datetime, timedelta
from functools import wraps
import re
from zoneinfo import ZoneInfo

from pymongo import ASCENDING, DESCENDING
from pymongo.errors import DuplicateKeyError

from flask import (
    Flask, render_template, request, redirect, url_for,
    session, flash, abort, g, jsonify,
)

import automation
import pdf_import
from MAIN import (
    SECRET_KEY, DEFAULT_LOAN_DAYS, OVERDUE_DANGER_DAYS,
    ITEMS_PER_PAGE, BOOK_CATEGORIES, BOOK_CONDITIONS,
    DEPARTMENTS, YEARS, SECTIONS, N8N_ENABLED,
    TIMEZONE, APP_HOST, APP_PORT, APP_DEBUG, APP_NAME, APP_ENV,
    authenticate, find_authorized_user, reload_env_if_changed,
)
from database import init_database, get_db, run_in_transaction
from migrate_sqlite_to_mongo import auto_migrate_if_needed

# ---------------------------------------------------------------------------
# Timezone - all exact issue / return timestamps use the configured zone
# ---------------------------------------------------------------------------
IST = ZoneInfo(TIMEZONE)
IST_LABEL = "%d-%b-%Y %I:%M:%S %p IST"

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------
app = Flask(__name__)
# The secret key is read once from .env and never regenerated, so the
# signature on every session cookie stays valid across restarts and code
# reloads.  Only an explicit .env edit can invalidate existing sessions.
app.secret_key = SECRET_KEY

# --- Session configuration -------------------------------------------------
# A signed, HttpOnly cookie (nothing in JS can read or forge it) with a long
# 30-day lifetime.  SAMESITE=Lax keeps the cookie on normal top-level
# navigation between AUTOLIB pages, which is what makes "click Issue Book and
# stay logged in" work.  SECURE is enabled only in production so local HTTP
# development on port 5000 still works.
_IS_PRODUCTION = APP_ENV.strip().lower() == "production"
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=_IS_PRODUCTION,
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    SESSION_REFRESH_EACH_REQUEST=True,
)

# ---------------------------------------------------------------------------
# Database bootstrap (runs once at startup)
#   1. connect to MongoDB and make sure every collection/index exists
#   2. copy any legacy SQLite records across (read-only on SQLite, and
#      never overwriting anything already stored in MongoDB)
# Login accounts themselves come from .env - there is no public /setup any
# more, so no default credentials are ever created.
# ---------------------------------------------------------------------------
init_database()
auto_migrate_if_needed()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def today_str():
    return date.today().isoformat()


def now_ist():
    """Current moment in the configured timezone (default Asia/Kolkata)."""
    return datetime.now(IST)


def now_ist_iso():
    """
    Exact issue/return timestamp with offset, stored as ISO-8601,
    e.g. 2026-12-09T20:32:15+05:30
    """
    return now_ist().isoformat(timespec="seconds")


def now_ist_display():
    """Exact current time, formatted for the form."""
    return now_ist().strftime(IST_LABEL)


def make_transaction_id():
    """
    Generate a unique transaction id like TXN-20261209-163512-8f3a21.
    Includes microseconds + random suffix so two issues in the same
    second can never collide on the UNIQUE index.
    """
    import secrets
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
    return f"TXN-{stamp}-{secrets.token_hex(3)}"


def parse_date(value):
    """Parse a YYYY-MM-DD string into a date object, or None."""
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def current_user():
    """
    Return the logged-in authorized account (as configured in .env) or None.

    The email only decides WHO is authenticated - never which data is shown.
    """
    email = session.get("user_email")
    if not email:
        return None
    user = find_authorized_user(email)
    if user is None:
        # The account was removed / changed in .env - force a fresh login.
        return None
    return {
        "id": user["email"],
        "username": user["username"],
        "email": user["email"],
    }


def login_required(view):
    """Protect administrative routes - redirect guests to the login page."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not session.get("user_email"):
            flash("Please log in to access that page.", "warning")
            return redirect(url_for("login", next=request.path))
        g.admin = current_user()
        if g.admin is None:
            session.clear()
            flash("Your account is no longer authorized. "
                  "Please sign in again.", "warning")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapper


# ---------------------------------------------------------------------------
# Small data helpers (MongoDB reads + manual joins)
# ---------------------------------------------------------------------------
def _books_by_id(db, ids):
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {b["book_id"]: b
            for b in db.books.find({"book_id": {"$in": list(ids)}})}


def _students_by_id(db, ids):
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {s["student_id"]: s
            for s in db.students.find({"student_id": {"$in": list(ids)}})}


def enrich_transactions(db, txns):
    """
    Attach the display fields the templates expect (book_name, book_author,
    student_name, sid, roll, student_department) to transaction documents.
    """
    txns = [dict(t) for t in txns]
    books = _books_by_id(db, [t.get("book_id") for t in txns])
    students = _students_by_id(db, [t.get("student_id") for t in txns])

    for row in txns:
        book = books.get(row.get("book_id")) or {}
        student = students.get(row.get("student_id")) or {}
        row["book_name"] = book.get("name", "")
        row["book_author"] = book.get("author", "")
        row["student_name"] = student.get("name", "")
        row["student_department"] = student.get("department", "")
        row["sid"] = student.get("student_id") or row.get("student_id", "")
        row["roll"] = row["sid"]
    return txns


def get_overdue_rows():
    """Return active transactions whose expected return date has passed."""
    db = get_db()
    txns = list(db.transactions.find(
        {"status": "Issued", "return_date": {"$lt": today_str()}}
    ).sort("return_date", ASCENDING))

    rows = enrich_transactions(db, txns)
    for row in rows:
        due = parse_date(row.get("return_date"))
        row["overdue_days"] = max(0, (date.today() - due).days) if due else 0
    return rows


def _search_txns_filter(db, search, include_txn_id=True):
    """
    Build the MongoDB filter that reproduces the old SQL search:

        transaction_id / student_id / book_id LIKE %search%
        OR book.name     LIKE %search%
        OR student.name  LIKE %search%

    Book and student names live in their own collections, so the matching
    identifiers are resolved first and then joined through $in.
    """
    rx = re.compile(re.escape(search), re.IGNORECASE)
    book_ids = [b["book_id"] for b in db.books.find(
        {"$or": [{"name": rx}, {"book_id": rx}]}, {"book_id": 1})]
    student_ids = [s["student_id"] for s in db.students.find(
        {"$or": [{"name": rx}, {"student_id": rx}]}, {"student_id": 1})]

    clauses = [
        {"book_id": rx},
        {"student_id": rx},
        {"book_id": {"$in": book_ids}},
        {"student_id": {"$in": student_ids}},
    ]
    if include_txn_id:
        clauses.append({"transaction_id": rx})
    return {"$or": clauses}


def _find_book(db, key):
    """
    Look a book up by Book ID (exact, case-insensitive), then by exact
    name, then by partial ID / name match.
    """
    key = (key or "").strip()
    if not key:
        return None
    exact_id = {"book_id": {"$regex": f"^{re.escape(key)}$", "$options": "i"}}
    book = db.books.find_one(exact_id)
    if book:
        return book
    book = db.books.find_one(
        {"name": {"$regex": f"^{re.escape(key)}$", "$options": "i"}},
        sort=[("name", ASCENDING)],
    )
    if book:
        return book
    rx = re.compile(re.escape(key), re.IGNORECASE)
    return db.books.find_one({"$or": [{"name": rx}, {"book_id": rx}]},
                             sort=[("name", ASCENDING)])


# ---------------------------------------------------------------------------
# Session persistence
# ---------------------------------------------------------------------------
@app.before_request
def keep_session_alive():
    """
    Sessions are browser-scoped: no "remember me" cookie is issued any more.

    Opening the app therefore asks for credentials again once the browser
    has been closed.  A cookie issued before this change is still flagged
    permanent (30-day) - drop it immediately so the sign-in page comes back
    on the very next click; fresh logins create a normal session cookie
    that simply ends with the browser session.
    """
    if session.get("user_email") and session.permanent:
        # Leaves an empty session behind, so Flask deletes the old cookie
        # and login_required sends the next request to /login.
        session.clear()


# ---------------------------------------------------------------------------
# CSRF protection (simple, session-token based - no JS required)
# ---------------------------------------------------------------------------
@app.before_request
def csrf_protect():
    """Reject any state-changing request that carries an invalid CSRF token."""
    if request.method == "POST":
        token = session.get("csrf_token")
        if not token or request.form.get("csrf_token") != token:
            # Login/setup routes are exempt until a session exists
            if request.endpoint in ("login", "setup", "do_login", "do_setup"):
                return
            flash("Security check failed. Please try again.", "danger")
            return redirect(request.referrer or url_for("dashboard"))


@app.context_processor
def inject_globals():
    """Expose common values to every template."""
    token = session.get("csrf_token")
    if not token:
        import secrets
        session["csrf_token"] = secrets.token_hex(16)
        token = session["csrf_token"]
    return {
        "csrf_token": token,
        "n8n_enabled": N8N_ENABLED,
        "admin": g.get("admin"),
        "today": today_str(),
    }


@app.template_filter("ist")
def format_ist(value):
    """
    Render an ISO timestamp in the configured timezone for display.

    Handles the offset-aware timestamps as well as older naive rows.
    Returns a dash when there is nothing to show (e.g. books never returned).
    """
    if not value:
        return "—"
    try:
        dt = datetime.fromisoformat(str(value))
    except (ValueError, TypeError):
        return str(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)      # legacy rows stored without offset
    return dt.astimezone(IST).strftime(IST_LABEL)


# ---------------------------------------------------------------------------
# AUTHENTICATION - exactly three accounts, configured in .env
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    if session.get("user_email"):
        return redirect(url_for("dashboard"))
    return redirect(url_for("login"))


@app.route("/setup", methods=["GET", "POST"])
def setup():
    """
    Public registration is disabled.

    Authorized accounts are defined by USER_1/2/3_EMAIL and
    USER_1/2/3_PASSWORD in the .env file - no account can be created here.
    """
    flash("Account creation is disabled. Authorized accounts are configured "
          "in the .env file.", "info")
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("user_email"):
        return redirect(url_for("dashboard"))

    # Pick up any .env edit (new / removed / changed account) immediately.
    reload_env_if_changed()

    if request.method == "POST":
        identity = (request.form.get("username") or "").strip().lower()
        password = request.form.get("password", "")

        user = authenticate(identity, password)
        if user is None:
            if find_authorized_user(identity) is None:
                flash("That email address is not authorized to use AUTOLIB.",
                      "danger")
            else:
                flash("Invalid password for this account.", "danger")
        else:
            # Order matters: clear first, then store the identity.  The
            # session is deliberately NOT permanent - it lives until the
            # browser closes, so reopening the app asks for sign-in again.
            session.clear()
            session["user_email"] = user["email"]
            flash(f"Welcome back, {user['username']}!", "success")
            next_url = request.args.get("next", "")
            if next_url.startswith("/") and not next_url.startswith("//"):
                return redirect(next_url)
            return redirect(url_for("dashboard"))

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------
# DASHBOARD
# ---------------------------------------------------------------------------
@app.route("/dashboard")
@login_required
def dashboard():
    db = get_db()
    stats = {
        "total_books": db.books.count_documents({}),
        "available_books": db.books.count_documents({"available": 1}),
        "issued_books": db.transactions.count_documents({"status": "Issued"}),
        "total_students": db.students.count_documents({"active": 1}),
        "returned_today": db.transactions.count_documents(
            {"status": "Returned", "actual_return_date": today_str()}),
        "overdue": len(get_overdue_rows()),
    }

    recent_transactions = enrich_transactions(db, list(
        db.transactions.find({}).sort("created_at", DESCENDING).limit(8)))
    recent_books = list(db.books.find({}).sort("created_at", DESCENDING).limit(6))
    recent_issued = enrich_transactions(db, list(
        db.transactions.find({"status": "Issued"})
        .sort("created_at", DESCENDING).limit(6)))
    recent_returned = enrich_transactions(db, list(
        db.transactions.find({"status": "Returned"})
        .sort("actual_return_date", DESCENDING).limit(6)))

    # Book category statistics (same numbers the SQL GROUP BY produced)
    category_stats = []
    pipeline = [
        {"$group": {
            "_id": "$category",
            "total": {"$sum": 1},
            "available_count": {"$sum": {"$cond": [{"$eq": ["$available", 1]},
                                                   1, 0]}},
        }},
        {"$sort": {"total": -1}},
    ]
    for row in db.books.aggregate(pipeline):
        category_stats.append({
            "category": row["_id"],
            "total": row["total"],
            "available_count": row["available_count"],
        })

    overdue_rows = get_overdue_rows()

    return render_template(
        "dashboard.html",
        stats=stats,
        recent_transactions=recent_transactions,
        recent_books=recent_books,
        recent_issued=recent_issued,
        recent_returned=recent_returned,
        category_stats=category_stats,
        overdue_rows=overdue_rows[:6],
    )


@app.route("/reports/daily")
@login_required
def daily_report():
    """Build and send the DAILY_LIBRARY_REPORT event to n8n."""
    db = get_db()
    stats = {
        "report_date": today_str(),
        "total_books": db.books.count_documents({}),
        "available_books": db.books.count_documents({"available": 1}),
        "issued_books": db.transactions.count_documents({"status": "Issued"}),
        "returned_books": db.transactions.count_documents({"status": "Returned"}),
        "returned_today": db.transactions.count_documents(
            {"status": "Returned", "actual_return_date": today_str()}),
        "total_students": db.students.count_documents({}),
        "overdue_books": len(get_overdue_rows()),
    }
    sent = automation.send_daily_report(stats)
    if sent:
        flash("Daily library report sent to n8n.", "success")
    else:
        detail = "; ".join(getattr(sent, "errors", []) or [])
        if detail:
            flash(
                "Daily report generated locally. n8n rejected the payload - "
                f"{detail}",
                "warning",
            )
        elif getattr(sent, "configured", True):
            flash(
                "Daily report generated locally. n8n is unavailable or "
                "returned an error.",
                "warning",
            )
        else:
            flash("Daily report generated locally. n8n webhook is not "
                  "configured.", "info")
    return redirect(url_for("dashboard"))


# ---------------------------------------------------------------------------
# BOOK MANAGEMENT
# ---------------------------------------------------------------------------
@app.route("/books")
@login_required
def books():
    db = get_db()
    page = request.args.get("page", 1, type=int)
    search = request.args.get("q", "").strip()
    category = request.args.get("category", "").strip()
    availability = request.args.get("availability", "").strip()

    filt = {}
    if search:
        rx = re.compile(re.escape(search), re.IGNORECASE)
        filt["$or"] = [{"name": rx}, {"author": rx},
                       {"book_id": rx}, {"isbn": rx}]
    if category:
        filt["category"] = category
    if availability == "available":
        filt["available"] = 1
    elif availability == "unavailable":
        filt["available"] = 0

    total = db.books.count_documents(filt)

    pages = max(1, (total + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
    page = max(1, min(page, pages))
    offset = (page - 1) * ITEMS_PER_PAGE

    rows = list(db.books.find(filt).sort("name", ASCENDING)
                .skip(offset).limit(ITEMS_PER_PAGE))
    return render_template(
        "books.html", books=rows, total=total, page=page, pages=pages,
        search=search, category=category, availability=availability,
        categories=BOOK_CATEGORIES,
    )


@app.route("/books/add", methods=["GET", "POST"])
@login_required
def add_book():
    db = get_db()
    if request.method == "POST":
        book_id = request.form.get("book_id", "").strip()
        name = request.form.get("name", "").strip()
        author = request.form.get("author", "").strip()
        isbn = request.form.get("isbn", "").strip()
        category = request.form.get("category", "").strip()
        condition = request.form.get("condition", "").strip()
        available = 1 if request.form.get("available") else 0
        description = request.form.get("description", "").strip()

        errors = []
        if not book_id:
            errors.append("Book ID is required.")
        if not name:
            errors.append("Book Name is required.")
        if not author:
            errors.append("Author Name is required.")
        if category not in BOOK_CATEGORIES:
            errors.append("Please select a valid book category.")
        if condition not in BOOK_CONDITIONS:
            errors.append("Please select a valid book condition.")
        if book_id and db.books.find_one({"book_id": book_id}):
            errors.append(f"Book ID '{book_id}' already exists. "
                          f"Please use a unique ID.")

        if errors:
            for msg in errors:
                flash(msg, "danger")
            return render_template(
                "add_book.html", form=request.form,
                categories=BOOK_CATEGORIES, conditions=BOOK_CONDITIONS,
            )

        now = datetime.now().isoformat(timespec="seconds")
        doc = {
            "book_id": book_id,
            "name": name,
            "author": author,
            "isbn": isbn,
            "category": category,
            "condition": condition,
            "available": available,
            "description": description,
            "created_at": now,
            "updated_at": now,
            "quantity": 1,
            "available_copies": 1 if available else 0,
        }
        try:
            db.books.insert_one(doc)
        except DuplicateKeyError:
            flash(f"Book ID '{book_id}' already exists. "
                  f"Please use a unique ID.", "danger")
            return render_template(
                "add_book.html", form=request.form,
                categories=BOOK_CATEGORIES, conditions=BOOK_CONDITIONS,
            )

        book = db.books.find_one({"book_id": book_id})
        automation.send_book_added(book)          # n8n - safe to fail
        flash(f"Book '{name}' added successfully.", "success")
        return redirect(url_for("books"))

    return render_template(
        "add_book.html", form={}, categories=BOOK_CATEGORIES,
        conditions=BOOK_CONDITIONS
    )


@app.route("/books/<book_id>")
@login_required
def book_detail(book_id):
    db = get_db()
    book = db.books.find_one({"book_id": book_id})
    if not book:
        abort(404)
    history = enrich_transactions(db, list(
        db.transactions.find({"book_id": book_id})
        .sort("created_at", DESCENDING)))
    return render_template("book_detail.html", book=book, history=history)


@app.route("/books/<book_id>/edit", methods=["GET", "POST"])
@login_required
def edit_book(book_id):
    db = get_db()
    book = db.books.find_one({"book_id": book_id})
    if not book:
        abort(404)

    if request.method == "POST":
        new_book_id = request.form.get("book_id", "").strip()
        name = request.form.get("name", "").strip()
        author = request.form.get("author", "").strip()
        isbn = request.form.get("isbn", "").strip()
        category = request.form.get("category", "").strip()
        condition = request.form.get("condition", "").strip()
        available = 1 if request.form.get("available") else 0
        description = request.form.get("description", "").strip()

        errors = []
        if not new_book_id:
            errors.append("Book ID is required.")
        if not name:
            errors.append("Book Name is required.")
        if not author:
            errors.append("Author Name is required.")
        if category not in BOOK_CATEGORIES:
            errors.append("Please select a valid book category.")
        if condition not in BOOK_CONDITIONS:
            errors.append("Please select a valid book condition.")
        if new_book_id != book_id and db.books.find_one(
                {"book_id": new_book_id}):
            errors.append(f"Book ID '{new_book_id}' is already used by "
                          f"another book.")
        # Cannot mark available while an active issue exists
        active = db.transactions.count_documents(
            {"book_id": book["book_id"], "status": "Issued"})
        if available and active:
            errors.append("This book has active issues and cannot be marked "
                          "available yet.")

        if errors:
            for msg in errors:
                flash(msg, "danger")
            return render_template(
                "edit_book.html", book=book, form=request.form,
                categories=BOOK_CATEGORIES, conditions=BOOK_CONDITIONS,
            )

        # If the Book ID changed, keep transaction history pointing at the new id
        conn_updated = new_book_id != book_id
        try:
            db.books.update_one({"book_id": book_id}, {"$set": {
                "book_id": new_book_id, "name": name, "author": author,
                "isbn": isbn, "category": category, "condition": condition,
                "available": available, "available_copies":
                    (book.get("quantity", 1) if available else 0),
                "description": description,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }})
            if conn_updated:
                db.transactions.update_many({"book_id": book_id},
                                             {"$set": {"book_id": new_book_id}})
        except DuplicateKeyError:
            flash(f"Book ID '{new_book_id}' is already used by another book.",
                  "danger")
            return render_template(
                "edit_book.html", book=book, form=request.form,
                categories=BOOK_CATEGORIES, conditions=BOOK_CONDITIONS,
            )

        flash("Book updated successfully.", "success")
        return redirect(url_for("books"))

    return render_template(
        "edit_book.html", book=book, form=book,
        categories=BOOK_CATEGORIES, conditions=BOOK_CONDITIONS,
    )


@app.route("/books/<book_id>/delete", methods=["POST"])
@login_required
def delete_book(book_id):
    db = get_db()
    book = db.books.find_one({"book_id": book_id})
    if not book:
        abort(404)

    active_count = db.transactions.count_documents(
        {"book_id": book_id, "status": "Issued"})

    if active_count:
        flash("Cannot delete: this book has active issued transactions. "
              "Return it first.", "danger")
        return redirect(url_for("books"))

    # Keep history: never destroy borrowing records
    history_count = db.transactions.count_documents({"book_id": book_id})
    if history_count:
        flash(
            "Cannot delete: this book has borrowing history. "
            "Deletion would destroy important records.",
            "danger",
        )
        return redirect(url_for("books"))

    db.books.delete_one({"book_id": book_id})
    flash(f"Book '{book['name']}' deleted.", "success")
    return redirect(url_for("books"))


# ---------------------------------------------------------------------------
# PDF BOOK INVENTORY IMPORT
# ---------------------------------------------------------------------------
def _flash_import_report(imported, skipped_dup, skipped_invalid, excluded):
    """Show the final imported / skipped / invalid summary to the librarian."""
    flash(
        f"Import complete: {imported} imported, {len(skipped_dup)} skipped "
        f"(duplicates), {len(skipped_invalid)} invalid, {excluded} unchecked.",
        "success" if imported else "warning",
    )
    if skipped_dup:
        detail = "; ".join(skipped_dup[:10])
        if len(skipped_dup) > 10:
            detail += f" ... and {len(skipped_dup) - 10} more"
        flash(
            "Skipped duplicates (existing records were never overwritten): "
            + detail,
            "warning",
        )
    if skipped_invalid:
        detail = "; ".join(skipped_invalid[:10])
        if len(skipped_invalid) > 10:
            detail += f" ... and {len(skipped_invalid) - 10} more"
        flash("Invalid rows skipped: " + detail, "warning")


def _existing_isbn_set(db):
    return {(r.get("isbn") or "").lower()
            for r in db.books.find({"isbn": {"$gt": ""}}, {"isbn": 1})}


@app.route("/books/import-pdf", methods=["GET", "POST"])
@login_required
def import_books_pdf():
    """
    Upload the college library's book inventory PDF and preview the
    extracted records. Nothing is written to the database here - the
    librarian reviews, edits and confirms the rows first.
    """
    db = get_db()
    if request.method == "POST":
        upload = request.files.get("pdf_file")
        if upload is None or not upload.filename:
            flash("Please choose a PDF file to upload.", "danger")
            return render_template(
                "import_books_pdf.html", records=None, warnings=[],
                filename="", categories=BOOK_CATEGORIES, departments=DEPARTMENTS,
            )
        if not upload.filename.lower().endswith(".pdf"):
            flash("Only PDF files can be imported. Please choose a .pdf file.",
                  "danger")
            return render_template(
                "import_books_pdf.html", records=None, warnings=[],
                filename=upload.filename,
                categories=BOOK_CATEGORIES, departments=DEPARTMENTS,
            )

        data = upload.read()
        try:
            records, warnings = pdf_import.extract_records(data)
        except pdf_import.PdfReadError as exc:
            flash(str(exc), "danger")
            return render_template(
                "import_books_pdf.html", records=None, warnings=[],
                filename=upload.filename,
                categories=BOOK_CATEGORIES, departments=DEPARTMENTS,
            )

        # Duplicate detection happens against the LIVE database and within
        # the uploaded file itself - nothing is imported yet.
        existing_ids = {r["book_id"] for r in
                        db.books.find({}, {"book_id": 1})}
        existing_isbns = _existing_isbn_set(db)
        pdf_import.annotate(records, existing_ids, existing_isbns)

        if not records:
            for msg in warnings:
                flash(msg, "warning")
            flash("No book records were extracted - nothing has been imported.",
                  "warning")
            return redirect(url_for("import_books_pdf"))

        flash(
            f"Extracted {len(records)} record(s) from '{upload.filename}'. "
            "Review, edit and confirm the preview below - nothing has been "
            "saved to the database yet.",
            "info",
        )
        return render_template(
            "import_books_pdf.html",
            records=records, warnings=warnings, filename=upload.filename,
            categories=BOOK_CATEGORIES, departments=DEPARTMENTS,
        )

    return render_template(
        "import_books_pdf.html", records=None, warnings=[], filename="",
        categories=BOOK_CATEGORIES, departments=DEPARTMENTS,
    )


@app.route("/books/import-pdf/confirm", methods=["POST"])
@login_required
def confirm_books_import():
    """
    Import the previewed rows into the `books` collection inside a single
    MongoDB transaction (all rows or nothing). Duplicate accessions/ISBNs
    are skipped (never overwritten) and rows with missing required fields
    are reported as invalid.
    """
    db = get_db()
    row_count = request.form.get("row_count", type=int) or 0
    if row_count <= 0:
        flash("Nothing to import - no preview rows were submitted.", "warning")
        return redirect(url_for("import_books_pdf"))

    existing_ids = {r["book_id"] for r in db.books.find({}, {"book_id": 1})}
    existing_isbns = _existing_isbn_set(db)

    valid_rows, skipped_dup, skipped_invalid = [], [], []
    seen_ids, seen_isbns = set(), set()
    excluded = 0

    for i in range(row_count):
        rec = {f: request.form.get(f"row_{i}_{f}", "").strip()
               for f in pdf_import.FIELDS}

        # Missing required fields are reported even when the row is
        # unchecked - that is exactly what makes it unimportable.
        missing = [pdf_import.FIELD_LABELS[f]
                   for f in pdf_import.REQUIRED_FIELDS if not rec[f]]
        if missing:
            skipped_invalid.append(
                f"Row {i + 1} ({', '.join(missing)} missing)"
            )
            continue

        bid = rec["book_id"]
        isbn_l = rec["isbn"].lower()
        if bid in existing_ids or bid in seen_ids:
            skipped_dup.append(f"{bid} - duplicate Book ID")
            continue
        if isbn_l and (isbn_l in existing_isbns or isbn_l in seen_isbns):
            skipped_dup.append(f"{bid} - duplicate ISBN {rec['isbn']}")
            continue

        # Everything valid - only now does the librarian's choice count.
        if not request.form.get(f"row_{i}_include"):
            excluded += 1
            continue

        seen_ids.add(bid)
        if isbn_l:
            seen_isbns.add(isbn_l)
        valid_rows.append(rec)

    if not valid_rows:
        _flash_import_report(0, skipped_dup, skipped_invalid, excluded)
        return redirect(url_for("books"))

    # ---- Documents to insert ------------------------------------------
    now = datetime.now().isoformat(timespec="seconds")
    docs = []
    for rec in valid_rows:
        quantity = pdf_import.normalize_quantity(rec["quantity"])
        # All imported copies are physically in the library, and the number
        # of available copies can never exceed the total quantity.
        available_copies = quantity
        available = 1 if available_copies > 0 else 0

        # Publisher / edition / department are mapped into the existing
        # description field - only fields the PDF actually contained.
        desc_parts = []
        if rec["publisher"]:
            desc_parts.append(f"Publisher: {rec['publisher']}")
        if rec["edition"]:
            desc_parts.append(f"Edition: {rec['edition']}")
        if rec["department"]:
            desc_parts.append(f"Department: {rec['department']}")

        docs.append({
            "book_id": rec["book_id"],
            "name": rec["name"],
            "author": rec["author"],
            "isbn": rec["isbn"],
            "category": rec["category"] or "Other",
            "condition": "Good",
            "available": available,
            "description": "\n".join(desc_parts),
            "created_at": now,
            "updated_at": now,
            "quantity": quantity,
            "available_copies": available_copies,
        })

    # ---- Single transaction: no partial / inconsistent import possible ----
    def _import_work(db, session):
        inserted = []
        try:
            for doc in docs:
                db.books.insert_one(dict(doc), session=session)
                inserted.append(doc["book_id"])
        except Exception:
            # Fallback path (no transaction support): undo this batch so the
            # "all rows or nothing" guarantee still holds.
            if session is None and inserted:
                db.books.delete_many({"book_id": {"$in": inserted}})
            raise

    try:
        run_in_transaction(_import_work)
    except Exception:
        flash("Import failed - the database rejected the changes, so no "
              "records were saved.", "danger")
        return redirect(url_for("import_books_pdf"))

    _flash_import_report(len(valid_rows), skipped_dup, skipped_invalid, excluded)
    return redirect(url_for("books"))


# ---------------------------------------------------------------------------
# STUDENT MANAGEMENT
# ---------------------------------------------------------------------------
@app.route("/students")
@login_required
def students():
    db = get_db()
    page = request.args.get("page", 1, type=int)
    search = request.args.get("q", "").strip()
    department = request.args.get("department", "").strip()

    filt = {}
    if search:
        rx = re.compile(re.escape(search), re.IGNORECASE)
        filt["$or"] = [{"name": rx}, {"student_id": rx}, {"email": rx}]
    if department:
        filt["department"] = department

    total = db.students.count_documents(filt)
    pages = max(1, (total + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
    page = max(1, min(page, pages))
    offset = (page - 1) * ITEMS_PER_PAGE

    rows = list(db.students.find(filt).sort("name", ASCENDING)
                .skip(offset).limit(ITEMS_PER_PAGE))
    return render_template(
        "students.html", students=rows, total=total, page=page, pages=pages,
        search=search, department=department, departments=DEPARTMENTS,
    )


@app.route("/students/add", methods=["GET", "POST"])
@login_required
def add_student():
    db = get_db()
    if request.method == "POST":
        student_id = request.form.get("student_id", "").strip()
        name = request.form.get("name", "").strip()
        department = request.form.get("department", "").strip()
        year = request.form.get("year", "").strip()
        section = request.form.get("section", "").strip()
        email = request.form.get("email", "").strip()
        phone = request.form.get("phone", "").strip()

        errors = []
        if not student_id:
            errors.append("Student ID is required.")
        if not name:
            errors.append("Student Name is required.")
        if department not in DEPARTMENTS:
            errors.append("Please select a valid department.")
        if year not in YEARS:
            errors.append("Please select a valid year.")
        if section not in SECTIONS:
            errors.append("Please select a valid section.")
        if email and "@" not in email:
            errors.append("Please enter a valid email address.")
        if student_id and db.students.find_one({"student_id": student_id}):
            errors.append(f"Student ID '{student_id}' already exists.")

        if errors:
            for msg in errors:
                flash(msg, "danger")
            return render_template(
                "add_student.html", form=request.form,
                departments=DEPARTMENTS, years=YEARS, sections=SECTIONS,
            )

        doc = {
            "student_id": student_id,
            "name": name,
            "department": department,
            "year": year,
            "section": section,
            "email": email,
            "phone": phone,
            "active": 1,
            "created_at": datetime.now().isoformat(timespec="seconds"),
        }
        try:
            db.students.insert_one(doc)
        except DuplicateKeyError:
            flash(f"Student ID '{student_id}' already exists.", "danger")
            return render_template(
                "add_student.html", form=request.form,
                departments=DEPARTMENTS, years=YEARS, sections=SECTIONS,
            )

        student = db.students.find_one({"student_id": student_id})
        automation.send_student_added(student)
        flash(f"Student '{name}' added successfully.", "success")
        return redirect(url_for("students"))

    return render_template(
        "add_student.html", form={},
        departments=DEPARTMENTS, years=YEARS, sections=SECTIONS,
    )


@app.route("/students/<student_id>")
@login_required
def student_detail(student_id):
    db = get_db()
    student = db.students.find_one({"student_id": student_id})
    if not student:
        abort(404)
    history = enrich_transactions(db, list(
        db.transactions.find({"student_id": student_id})
        .sort("created_at", DESCENDING)))
    active_count = sum(1 for h in history if h["status"] == "Issued")
    return render_template(
        "student_detail.html", student=student, history=history,
        active_count=active_count,
    )


@app.route("/students/<student_id>/edit", methods=["GET", "POST"])
@login_required
def edit_student(student_id):
    db = get_db()
    student = db.students.find_one({"student_id": student_id})
    if not student:
        abort(404)

    if request.method == "POST":
        new_id = request.form.get("student_id", "").strip()
        name = request.form.get("name", "").strip()
        department = request.form.get("department", "").strip()
        year = request.form.get("year", "").strip()
        section = request.form.get("section", "").strip()
        email = request.form.get("email", "").strip()
        phone = request.form.get("phone", "").strip()

        errors = []
        if not new_id:
            errors.append("Student ID is required.")
        if not name:
            errors.append("Student Name is required.")
        if department not in DEPARTMENTS:
            errors.append("Please select a valid department.")
        if year not in YEARS:
            errors.append("Please select a valid year.")
        if section not in SECTIONS:
            errors.append("Please select a valid section.")
        if email and "@" not in email:
            errors.append("Please enter a valid email address.")
        if new_id != student_id and db.students.find_one(
                {"student_id": new_id}):
            errors.append(f"Student ID '{new_id}' is already used by another "
                          f"student.")

        if errors:
            for msg in errors:
                flash(msg, "danger")
            return render_template(
                "edit_student.html", student=student, form=request.form,
                departments=DEPARTMENTS, years=YEARS, sections=SECTIONS,
            )

        try:
            db.students.update_one({"student_id": student_id}, {"$set": {
                "student_id": new_id, "name": name, "department": department,
                "year": year, "section": section, "email": email,
                "phone": phone,
            }})
            if new_id != student_id:
                db.transactions.update_many({"student_id": student_id},
                                             {"$set": {"student_id": new_id}})
        except DuplicateKeyError:
            flash(f"Student ID '{new_id}' is already used by another student.",
                  "danger")
            return render_template(
                "edit_student.html", student=student, form=request.form,
                departments=DEPARTMENTS, years=YEARS, sections=SECTIONS,
            )

        flash("Student updated successfully.", "success")
        return redirect(url_for("students"))

    return render_template(
        "edit_student.html", student=student, form=student,
        departments=DEPARTMENTS, years=YEARS, sections=SECTIONS,
    )


@app.route("/students/<student_id>/delete", methods=["POST"])
@login_required
def delete_student(student_id):
    db = get_db()
    student = db.students.find_one({"student_id": student_id})
    if not student:
        abort(404)

    active = db.transactions.count_documents(
        {"student_id": student_id, "status": "Issued"})
    if active:
        flash("Cannot delete: this student has active issued books. "
              "Return them first.", "danger")
        return redirect(url_for("students"))

    history = db.transactions.count_documents({"student_id": student_id})
    if history:
        # Deactivate instead of destroying borrowing history
        db.students.update_one({"student_id": student_id},
                               {"$set": {"active": 0}})
        flash("Student has borrowing history, so the record was deactivated "
              "instead of deleted.", "info")
    else:
        db.students.delete_one({"student_id": student_id})
        flash(f"Student '{student['name']}' deleted.", "success")
    return redirect(url_for("students"))


# ---------------------------------------------------------------------------
# ISSUE BOOK
# ---------------------------------------------------------------------------
class BookUnavailable(Exception):
    """Raised inside the issue transaction when the book got taken first."""


def render_issue_form(form, student=None, book=None):
    """
    Render the issue form.

    Student details are entered manually by the librarian; the database
    lookup ("Find Existing Student") is completely optional.

    Book details behave the same way: selecting an available book from the
    dropdown still auto-fills Book Name / Author / Category, but every field
    stays editable and "Find Existing Book" loads any existing record
    (available or not) straight from MongoDB.
    """
    db = get_db()

    if book is None:
        book_id = (form.get("book_id") or "").strip()
        if book_id and book_id != "__find__":
            book = db.books.find_one({"book_id": book_id})

    return render_template(
        "issue_book.html",
        form=form,
        student=student,
        book=book,
        books=list(db.books.find({"available": 1}).sort("name", ASCENDING)),
        all_books=list(db.books.find({}).sort("name", ASCENDING)),
        students=list(db.students.find({"active": 1}).sort("name", ASCENDING)),
        categories=BOOK_CATEGORIES,
        departments=DEPARTMENTS,
        form_submitted=request.method == "POST",
        issue_time_display=now_ist_display(),
    )


@app.route("/issue", methods=["GET", "POST"])
@login_required
def issue_book():
    db = get_db()

    if request.method == "POST":
        form = {
            "student_roll": request.form.get("student_roll", "").strip(),
            "student_name": request.form.get("student_name", "").strip(),
            "department": request.form.get("department", "").strip(),
            "year": request.form.get("year", "").strip(),
            "section": request.form.get("section", "").strip(),
            "student_email": request.form.get("student_email", "").strip(),
            "book_id": request.form.get("book_id", "").strip(),
            "book_name": request.form.get("book_name", "").strip(),
            "book_author": request.form.get("book_author", "").strip(),
            "book_category": request.form.get("book_category", "").strip(),
            "book_search": request.form.get("book_search", "").strip(),
            "issue_date": request.form.get("issue_date", "").strip(),
            "return_date": request.form.get("return_date", "").strip(),
        }

        # ---- OPTIONAL database lookup ("Find Existing Student") ----------
        # Never required: the librarian can always continue by typing the
        # student details manually.
        if request.form.get("find_student"):
            if not form["student_roll"]:
                flash("Enter a student roll number first.", "warning")
                return render_issue_form(form)

            found = db.students.find_one(
                {"student_id": form["student_roll"]})
            if found:
                # Fill the form with the saved record - still fully editable
                form["student_name"] = found.get("name") or ""
                form["department"] = found.get("department") or ""
                form["year"] = found.get("year") or ""
                form["section"] = found.get("section") or ""
                form["student_email"] = found.get("email") or ""
                flash(f"Details loaded for {found['name']} "
                      f"({found['student_id']}).", "success")
                return render_issue_form(form, student=found)

            flash("Student not found. You can enter the details manually.",
                  "warning")
            return render_issue_form(form)

        # ---- OPTIONAL database lookup ("Find Existing Book") -------------
        # Loads an existing record (available or not) into the editable
        # Book Name / Author / Category fields. Never required either.
        if request.form.get("find_book"):
            key = form["book_search"]
            if not key and form["book_id"] not in ("", "__find__"):
                key = form["book_id"]
            if not key:
                flash("Enter a Book ID or Book Name to search.", "warning")
                return render_issue_form(form)

            found = _find_book(db, key)
            if found:
                form["book_id"] = found["book_id"]
                form["book_name"] = found.get("name") or ""
                form["book_author"] = found.get("author") or ""
                form["book_category"] = found.get("category") or ""
                flash(f"Details loaded for {found['name']} "
                      f"({found['book_id']}).", "success")
                if not _as_int(found.get("available"), 0):
                    flash(f"Book '{found['name']}' is currently unavailable "
                          "(already issued) and cannot be issued again.",
                          "warning")
                return render_issue_form(form, book=found)

            flash("Book not found. You can enter the details manually - "
                  "confirming will register it as a new book.", "warning")
            return render_issue_form(form)

        # ---- Librarian confirmed the issue: validate everything ----------
        errors = []

        if not form["student_roll"]:
            errors.append("Student roll number is required.")
        if not form["student_name"]:
            errors.append("Student name is required.")
        if not form["department"]:
            errors.append("Department is required.")
        elif form["department"] not in DEPARTMENTS:
            errors.append("Please select a valid department.")
        if form["student_email"] and not re.match(
            r"^[^@\s]+@[^@\s]+\.[^@\s]+$", form["student_email"]
        ):
            errors.append("Please enter a valid email address.")

        # The student may already exist, or may be brand new - both are fine
        student = None
        if form["student_roll"]:
            student = db.students.find_one(
                {"student_id": form["student_roll"]})
            if student and not _as_int(student.get("active"), 1):
                errors.append("This student record is deactivated and cannot "
                              "borrow books.")

        # ---- Book resolution -------------------------------------------
        #  * dropdown value      -> the selected (available) book
        #  * "__find__"          -> found by search, or brand-new manual entry
        book = None
        creating_book = False
        selected = form["book_id"]

        if not selected:
            errors.append("Please select a book.")
        elif selected == "__find__":
            key = form["book_search"]
            if not key:
                errors.append("Select an existing book, or enter a Book ID / "
                              "Book Name to find or create one.")
            else:
                book = _find_book(db, key)
                if book is None:
                    creating_book = True
                    form["book_id"] = key      # the new Book ID
        else:
            book = db.books.find_one({"book_id": selected})
            if not book:
                errors.append("Please select a valid book.")

        if book and not _as_int(book.get("available"), 0):
            errors.append(f"Book '{book.get('name')}' is currently "
                          f"unavailable (already issued).")

        book_name = form["book_name"]
        book_author = form["book_author"]
        book_category = form["book_category"]

        if creating_book:
            if not book_name:
                errors.append("Book Name is required for a new book.")
            if not book_author:
                errors.append("Author Name is required for a new book.")
            if book_category not in BOOK_CATEGORIES:
                errors.append("Please select a valid book category.")
        else:
            # Edits to an EXISTING book update that same record - a duplicate
            # book is never created just because a displayed field was edited.
            if not book_name:
                errors.append("Book Name is required.")
            if not book_author:
                errors.append("Author Name is required.")
            if book_category and book_category not in BOOK_CATEGORIES:
                errors.append("Please select a valid book category.")

        issue_d = parse_date(form["issue_date"])
        return_d = parse_date(form["return_date"])
        if not issue_d:
            errors.append("Please select a valid issue date.")
        if not return_d:
            errors.append("Please select a valid expected return date.")
        if issue_d and return_d and return_d < issue_d:
            errors.append("Expected return date cannot be before the issue "
                          "date.")

        if errors:
            for msg in errors:
                flash(msg, "danger")
            return render_issue_form(form, student=student, book=book)

        # ---- Atomic save: student (new or updated) + book + transaction --
        # Everything commits together inside one MongoDB transaction (or,
        # on servers without transaction support, via atomic conditional
        # updates), so a failed issue can never leave an incomplete student
        # or transaction record behind.
        transaction_id = make_transaction_id()
        issue_timestamp = now_ist_iso()          # backend generated
        now_ts = datetime.now().isoformat(timespec="seconds")
        final_book = dict(book) if book else None
        # Book / student records created by THIS attempt (fallback cleanup)
        created = {"student": None, "book": None}

        def _issue_body(db, session):
            nonlocal student, final_book

            if student:
                # Existing student: use the record, sync only the editable
                # fields that actually changed (no duplicate records).
                changed = (
                    (student.get("name") or "") != form["student_name"]
                    or (student.get("department") or "") != form["department"]
                    or (student.get("year") or "") != form["year"]
                    or (student.get("section") or "") != form["section"]
                    or (student.get("email") or "") != form["student_email"]
                )
                if changed:
                    db.students.update_one(
                        {"student_id": form["student_roll"]},
                        {"$set": {
                            "name": form["student_name"],
                            "department": form["department"],
                            "year": form["year"],
                            "section": form["section"],
                            "email": form["student_email"],
                        }},
                        session=session,
                    )
                student = dict(student)
                student.update(
                    name=form["student_name"], department=form["department"],
                    year=form["year"], section=form["section"],
                    email=form["student_email"],
                )
            else:
                # Brand-new student: register during the book issue
                new_student = {
                    "student_id": form["student_roll"],
                    "name": form["student_name"],
                    "department": form["department"],
                    "year": form["year"],
                    "section": form["section"],
                    "email": form["student_email"],
                    "phone": "",
                    "active": 1,
                    "created_at": now_ts,
                }
                db.students.insert_one(dict(new_student), session=session)
                student = new_student
                created["student"] = form["student_roll"]

            if creating_book:
                # Manual entry of a book that does not exist yet: register it
                # in the `books` collection BEFORE completing the issue.
                new_book = {
                    "book_id": form["book_id"],
                    "name": book_name,
                    "author": book_author,
                    "isbn": "",
                    "category": book_category,
                    "condition": "Good",
                    "available": 1,
                    "description": "",
                    "created_at": now_ts,
                    "updated_at": now_ts,
                    "quantity": 1,
                    "available_copies": 1,
                }
                db.books.insert_one(dict(new_book), session=session)
                final_book = dict(new_book)
                created["book"] = form["book_id"]
            else:
                # Edited display fields update the SAME record (never a copy).
                edits = {}
                if book_name and book_name != book.get("name"):
                    edits["name"] = book_name
                if book_author and book_author != book.get("author"):
                    edits["author"] = book_author
                if book_category and book_category != book.get("category"):
                    edits["category"] = book_category
                if edits:
                    edits["updated_at"] = now_ts
                    db.books.update_one({"book_id": book["book_id"]},
                                        {"$set": edits}, session=session)
                    final_book = dict(book)
                    final_book.update(edits)

            # Atomic availability flip: only succeeds while the book is
            # still available, so two librarians can never issue the same
            # book at the same time.
            flipped = db.books.update_one(
                {"book_id": final_book["book_id"], "available": 1},
                {"$set": {"available": 0,
                          "available_copies": 0,
                          "updated_at": now_ts}},
                session=session,
            )
            if flipped.matched_count == 0:
                raise BookUnavailable(
                    f"Book '{final_book['name']}' is currently unavailable "
                    f"(already issued).")

            try:
                db.transactions.insert_one({
                    "transaction_id": transaction_id,
                    "book_id": final_book["book_id"],
                    "student_id": student["student_id"],
                    "issue_date": form["issue_date"],
                    "return_date": form["return_date"],
                    "actual_return_date": None,
                    "status": "Issued",
                    "created_at": now_ts,
                    "issue_time": issue_timestamp,
                    "return_time": None,
                }, session=session)
            except Exception:
                if session is None:
                    # No transaction support: undo the availability flip so
                    # the stock record can never be left inconsistent.
                    db.books.update_one(
                        {"book_id": final_book["book_id"]},
                        {"$set": {"available": 1,
                                  "available_copies": 1,
                                  "updated_at": now_ts}},
                    )
                raise

        def _issue_work(db, session):
            try:
                _issue_body(db, session)
            except Exception:
                if session is None:
                    # No transaction support: remove anything THIS attempt
                    # created so a failed issue never leaves a partial
                    # student or book record behind.
                    if created["book"]:
                        db.books.delete_one({"book_id": created["book"]})
                    if created["student"]:
                        db.students.delete_one(
                            {"student_id": created["student"]})
                raise

        try:
            run_in_transaction(_issue_work)
        except BookUnavailable as exc:
            flash(str(exc), "danger")
            return render_issue_form(form, student=student, book=book)
        except Exception:
            flash("Could not issue the book due to a database error.", "danger")
            return render_issue_form(form, student=student, book=book)

        book = final_book

        # ---- Transaction is committed: only now trigger the n8n workflow ----
        delivered = automation.send_book_issued(
            book, student, form["issue_date"], form["return_date"],
            transaction_id, issue_timestamp,
        )

        # ---- Report the email outcome honestly ----
        email = (student.get("email") or "").strip()
        if not email:
            flash(
                f"Book '{book['name']}' issued to {student['name']} "
                f"(transaction {transaction_id}). No email was sent because "
                "this student has no email address on record.",
                "warning",
            )
        elif delivered:
            flash(
                f"Book '{book['name']}' issued to {student['name']} "
                f"(transaction {transaction_id}). Notification email sent to "
                f"{email}.",
                "success",
            )
        else:
            detail = "; ".join(getattr(delivered, "errors", []) or [])
            flash(
                f"Book '{book['name']}' issued to {student['name']} "
                f"(transaction {transaction_id}). Email notification was NOT "
                "sent - n8n is unavailable or returned an error."
                + (f" Validation errors: {detail}" if detail else ""),
                "warning",
            )
        return redirect(url_for("issued_books"))

    # Prefill from query string (?book=B001 or ?student=S001).
    # Only the roll number is pre-filled - saved details are loaded solely
    # when the librarian clicks the optional "Find Existing Student" button.
    form = {
        "student_roll": request.args.get("student", ""),
        "student_name": "",
        "department": "",
        "year": "",
        "section": "",
        "student_email": "",
        "book_id": request.args.get("book", ""),
        "book_name": "",
        "book_author": "",
        "book_category": "",
        "book_search": "",
        "issue_date": today_str(),
        "return_date": (date.today() + timedelta(days=DEFAULT_LOAN_DAYS)).isoformat(),
    }
    return render_issue_form(form)


# ---------------------------------------------------------------------------
# ISSUED BOOKS
# ---------------------------------------------------------------------------
@app.route("/issued")
@login_required
def issued_books():
    db = get_db()
    search = request.args.get("q", "").strip()
    page = request.args.get("page", 1, type=int)

    filt = {"status": "Issued"}
    if search:
        filt = {"$and": [{"status": "Issued"},
                         _search_txns_filter(db, search)]}

    total = db.transactions.count_documents(filt)
    pages = max(1, (total + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
    page = max(1, min(page, pages))
    offset = (page - 1) * ITEMS_PER_PAGE

    rows = list(db.transactions.find(filt).sort("created_at", DESCENDING)
                .skip(offset).limit(ITEMS_PER_PAGE))
    rows = enrich_transactions(db, rows)

    return render_template(
        "issued_books.html", rows=rows, total=total, page=page, pages=pages,
        search=search
    )


# ---------------------------------------------------------------------------
# ALL TRANSACTIONS (complete history - the dashboard "View All" target)
# ---------------------------------------------------------------------------
@app.route("/transactions")
@login_required
def transactions():
    """
    Full transaction history across every status.

    The dashboard's Recent Book Transactions panel mixes Issued and Returned
    rows, so its "View all" needs a page that really shows the complete
    history instead of only one status.
    """
    db = get_db()
    search = request.args.get("q", "").strip()
    status = request.args.get("status", "").strip()
    page = request.args.get("page", 1, type=int)

    filt = {}
    if status in ("Issued", "Returned"):
        filt["status"] = status
    if search:
        sfilt = _search_txns_filter(db, search)
        filt = {"$and": [filt, sfilt]} if filt else sfilt

    total = db.transactions.count_documents(filt)
    pages = max(1, (total + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
    page = max(1, min(page, pages))
    offset = (page - 1) * ITEMS_PER_PAGE

    rows = list(db.transactions.find(filt).sort("created_at", DESCENDING)
                .skip(offset).limit(ITEMS_PER_PAGE))
    rows = enrich_transactions(db, rows)

    return render_template(
        "transactions.html", rows=rows, total=total, page=page, pages=pages,
        search=search, status=status,
    )


# ---------------------------------------------------------------------------
# RETURN BOOK
# ---------------------------------------------------------------------------
class AlreadyReturned(Exception):
    """Raised inside the return transaction when the return was processed
    concurrently by somebody else."""


@app.route("/return", methods=["GET", "POST"])
@login_required
def return_book():
    db = get_db()

    if request.method == "POST":
        transaction_id = request.form.get("transaction_id", "").strip()
        actual_return = request.form.get("actual_return_date", "").strip() \
            or today_str()

        txn = db.transactions.find_one({"transaction_id": transaction_id})
        if not txn:
            flash("Transaction not found.", "danger")
            return redirect(url_for("return_book"))
        if txn["status"] != "Issued":
            flash("This transaction has already been returned.", "warning")
            return redirect(url_for("returned_books"))

        actual_d = parse_date(actual_return)
        if not actual_d:
            flash("Please select a valid actual return date.", "danger")
            return redirect(url_for("return_book"))

        # ---- Save the return, restore availability, exact return timestamp
        return_timestamp = now_ist_iso()        # backend generated
        now_ts = datetime.now().isoformat(timespec="seconds")

        def _return_work(db, session):
            # Atomic: only an ACTIVE transaction can be returned, so a
            # duplicate return (or two librarians at once) is impossible.
            updated = db.transactions.update_one(
                {"transaction_id": transaction_id, "status": "Issued"},
                {"$set": {
                    "status": "Returned",
                    "actual_return_date": actual_return,
                    "return_time": return_timestamp,
                }},
                session=session,
            )
            if updated.matched_count == 0:
                raise AlreadyReturned()

            # Make the book available again only if no other active issue
            # exists for it.
            still_out = db.transactions.count_documents(
                {"book_id": txn["book_id"], "status": "Issued"},
                session=session,
            )
            if not still_out:
                db.books.update_one(
                    {"book_id": txn["book_id"]},
                    {"$set": {"available": 1, "available_copies": 1,
                              "updated_at": now_ts}},
                    session=session,
                )

        try:
            run_in_transaction(_return_work)
        except AlreadyReturned:
            flash("This transaction has already been returned.", "warning")
            return redirect(url_for("returned_books"))
        except Exception:
            flash("Could not process the return due to a database error.",
                  "danger")
            return redirect(url_for("return_book"))

        # ---- Transaction is committed: only now trigger the n8n workflow ----
        book = db.books.find_one({"book_id": txn["book_id"]})
        student = db.students.find_one({"student_id": txn["student_id"]})
        delivered = automation.send_book_returned(
            book or {}, student or {}, txn["issue_date"], txn["return_date"],
            actual_return, return_timestamp, transaction_id,
        )

        # ---- Report the email outcome honestly ----
        email = ((student or {}).get("email") or "").strip()
        if not email:
            flash(
                f"Book returned successfully (transaction {transaction_id}). "
                "No email was sent because this student has no email address "
                "on record.",
                "warning",
            )
        elif delivered:
            flash(
                f"Book returned successfully (transaction {transaction_id}). "
                f"Return confirmation email sent to {email}.",
                "success",
            )
        else:
            detail = "; ".join(getattr(delivered, "errors", []) or [])
            flash(
                f"Book returned successfully (transaction {transaction_id}). "
                "Email notification was NOT sent - n8n is unavailable or "
                "returned an error."
                + (f" Validation errors: {detail}" if detail else ""),
                "warning",
            )
        return redirect(url_for("returned_books"))

    # Search for an active transaction
    search = request.args.get("q", "").strip()
    rows = []
    if search:
        filt = {"$and": [{"status": "Issued"},
                         _search_txns_filter(db, search)]}
        txns = list(db.transactions.find(filt)
                    .sort("created_at", DESCENDING))
        rows = enrich_transactions(db, txns)
    return render_template("return_book.html", rows=rows, search=search)


@app.route("/returned")
@login_required
def returned_books():
    db = get_db()
    search = request.args.get("q", "").strip()
    page = request.args.get("page", 1, type=int)
    when = request.args.get("when", "").strip()

    filt = {"status": "Returned"}
    if when == "today":
        # "Returned Today" dashboard card -> only today's returns.
        filt["actual_return_date"] = today_str()
    if search:
        filt = {"$and": [filt, _search_txns_filter(db, search)]}

    total = db.transactions.count_documents(filt)
    pages = max(1, (total + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
    page = max(1, min(page, pages))
    offset = (page - 1) * ITEMS_PER_PAGE

    rows = list(db.transactions.find(filt)
                .sort("actual_return_date", DESCENDING)
                .skip(offset).limit(ITEMS_PER_PAGE))
    rows = enrich_transactions(db, rows)

    return render_template(
        "returned_books.html", rows=rows, total=total, page=page, pages=pages,
        search=search, when=when,
    )


# ---------------------------------------------------------------------------
# OVERDUE TRACKING
# ---------------------------------------------------------------------------
@app.route("/overdue")
@login_required
def overdue_books():
    rows = get_overdue_rows()
    # Allow the librarian to send overdue notifications to n8n
    if request.args.get("notify") == "1":
        sent = 0
        last = None
        for row in rows:
            book = {"book_id": row["book_id"], "name": row["book_name"]}
            student = {"student_id": row["student_id"],
                       "name": row["student_name"]}
            last = automation.send_book_overdue(
                book, student, row["issue_date"], row["return_date"],
                row["overdue_days"]
            )
            if last:
                sent += 1
        if sent:
            flash(f"Sent {sent} overdue notification(s) to n8n.", "success")
        elif last is not None and getattr(last, "configured", True):
            flash("No overdue notifications sent - n8n is unavailable or "
                  "returned an error.", "warning")
        else:
            flash("No overdue notifications sent - n8n webhook is not "
                  "configured.", "info")
        return redirect(url_for("overdue_books"))

    return render_template("overdue_books.html", rows=rows,
                           danger_days=OVERDUE_DANGER_DAYS)


# ---------------------------------------------------------------------------
# ANALYTICS API (new, read-only)
#   GET /api/analytics?from=YYYY-MM-DD&to=YYYY-MM-DD
# Powers the "Library Activity" charts.  Read-only: it never writes and never
# changes any existing route, table or column.  Logged-in librarians only.
# ---------------------------------------------------------------------------
_ANALYTICS_MAX_DAYS = 366


def api_login_required(view):
    """Login guard for JSON endpoints: return JSON 401 instead of redirect."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not session.get("user_email") or current_user() is None:
            return jsonify({"error": "Authentication required."}), 401
        return view(*args, **kwargs)
    return wrapper


def _timestamp_hour(value):
    """Hour (0-23) of an ISO timestamp in the app timezone, or None."""
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone(IST)
    return stamp.hour


@app.route("/api/analytics")
@api_login_required
def api_analytics():
    start = parse_date(request.args.get("from", ""))
    end = parse_date(request.args.get("to", ""))
    if start is None or end is None:
        return jsonify({"error": "Use from=YYYY-MM-DD&to=YYYY-MM-DD."}), 400

    today = date.today()
    if end > today:
        return jsonify({"error": "The end date cannot be in the future."}), 400
    if start > end:
        return (jsonify({"error": "The start date must be on or before "
                                  "the end date."}), 400)
    span = (end - start).days + 1
    if span > _ANALYTICS_MAX_DAYS:
        return (jsonify({"error": f"Please choose a range of "
                                  f"{_ANALYTICS_MAX_DAYS} days or fewer."}), 400)

    db = get_db()
    start_s, end_s = start.isoformat(), end.isoformat()
    today_s = today.isoformat()

    issued_filter = {"issue_date": {"$gte": start_s, "$lte": end_s}}
    returned_filter = {
        "status": "Returned",
        "actual_return_date": {"$gte": start_s, "$lte": end_s},
    }

    issued_total = db.transactions.count_documents(issued_filter)
    returned_total = db.transactions.count_documents(returned_filter)

    # Current status - exactly the same filters the dashboard cards use.
    pending_now = db.transactions.count_documents({"status": "Issued"})
    overdue_now = db.transactions.count_documents(
        {"status": "Issued", "return_date": {"$lt": today_s}})

    # ---- Time series: hourly for a single day, daily for longer ranges ----
    hourly = span == 1
    if hourly:
        labels = [f"{hour:02d}:00" for hour in range(24)]
        issued = [0] * 24
        returned = [0] * 24

        for txn in db.transactions.find(
                issued_filter, {"issue_time": 1, "created_at": 1}):
            hour = _timestamp_hour(txn.get("issue_time"))
            if hour is None:
                # Legacy rows without issue_time: fall back to created_at.
                hour = _timestamp_hour(txn.get("created_at"))
            issued[hour if hour is not None else 0] += 1

        for txn in db.transactions.find(
                returned_filter, {"return_time": 1}):
            hour = _timestamp_hour(txn.get("return_time"))
            returned[hour if hour is not None else 0] += 1
    else:
        days = [start + timedelta(days=i) for i in range(span)]
        labels = [day.strftime("%d %b") for day in days]
        position = {day.isoformat(): i for i, day in enumerate(days)}
        issued = [0] * span
        returned = [0] * span

        for row in db.transactions.aggregate([
                {"$match": issued_filter},
                {"$group": {"_id": "$issue_date", "n": {"$sum": 1}}}]):
            index = position.get(row.get("_id"))
            if index is not None:
                issued[index] = row["n"]

        for row in db.transactions.aggregate([
                {"$match": returned_filter},
                {"$group": {"_id": "$actual_return_date", "n": {"$sum": 1}}}]):
            index = position.get(row.get("_id"))
            if index is not None:
                returned[index] = row["n"]

    # ---- Previous equal-length period (immediately before `start`) ----
    prev_end = start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=span - 1)
    prev_start_s, prev_end_s = prev_start.isoformat(), prev_end.isoformat()

    prev_issued = db.transactions.count_documents(
        {"issue_date": {"$gte": prev_start_s, "$lte": prev_end_s}})
    prev_returned = db.transactions.count_documents(
        {"status": "Returned",
         "actual_return_date": {"$gte": prev_start_s, "$lte": prev_end_s}})

    # "As at" the end of the previous period.
    open_at_prev_end = {"$or": [
        {"actual_return_date": None},
        {"actual_return_date": {"$gt": prev_end_s}},
    ]}
    prev_pending = db.transactions.count_documents({
        "issue_date": {"$lte": prev_end_s},
        **open_at_prev_end,
    })
    prev_overdue = db.transactions.count_documents({
        "issue_date": {"$lte": prev_end_s},
        "return_date": {"$lt": prev_end_s},
        **open_at_prev_end,
    })

    # ---- Live status snapshot for the doughnut ----
    status = {
        "available": db.books.count_documents({"available": 1}),
        "issued": pending_now,
        "overdue": overdue_now,
        "totalBooks": db.books.count_documents({}),
    }

    # ---- Top 5 issued books for the selected period ----
    top_rows = list(db.transactions.aggregate([
        {"$match": issued_filter},
        {"$group": {"_id": "$book_id", "count": {"$sum": 1}}},
        {"$sort": {"count": -1, "_id": 1}},
        {"$limit": 5},
    ]))
    book_map = _books_by_id(db, {row["_id"] for row in top_rows})
    top_books = []
    for row in top_rows:
        book = book_map.get(row["_id"]) or {}
        top_books.append({
            "book_id": row["_id"],
            "name": book.get("name") or row["_id"],
            "count": row["count"],
        })

    response = jsonify({
        "from": start_s,
        "to": end_s,
        "bucket": "hour" if hourly else "day",
        "labels": labels,
        "issued": issued,
        "returned": returned,
        "totals": {
            "issued": issued_total,
            "returned": returned_total,
            "pending": pending_now,
            "overdue": overdue_now,
        },
        "previous": {
            "from": prev_start_s,
            "to": prev_end_s,
            "issued": prev_issued,
            "returned": prev_returned,
            "pending": prev_pending,
            "overdue": prev_overdue,
        },
        "status": status,
        "topBooks": top_books,
    })
    response.headers["Cache-Control"] = "no-store"
    return response


# ---------------------------------------------------------------------------
# Download / export blueprint (isolated, READ-ONLY - no existing logic here)
# ---------------------------------------------------------------------------
from export_routes import export_bp          # noqa: E402  (isolated module)
app.register_blueprint(export_bp)


# ---------------------------------------------------------------------------
# Record deletion blueprint (isolated, backend-validated - no existing logic)
# ---------------------------------------------------------------------------
from delete_routes import delete_bp          # noqa: E402  (isolated module)
app.register_blueprint(delete_bp)


# ---------------------------------------------------------------------------
# Universal student/book import blueprint (isolated, preview + confirm only)
# ---------------------------------------------------------------------------
from import_routes import import_bp          # noqa: E402  (isolated module)
app.register_blueprint(import_bp)


# ---------------------------------------------------------------------------
# Error handlers
# ---------------------------------------------------------------------------
@app.errorhandler(404)
def not_found(_e):
    return render_template("404.html"), 404


@app.errorhandler(403)
def forbidden(_e):
    return render_template("404.html"), 403


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    from MAIN import MONGO_DB_NAME, MONGO_URI
    masked_uri = re.sub(r"//[^@]+@", "//***:***@", MONGO_URI)
    print("=" * 55)
    print(f"  {APP_NAME} - College Library Management System")
    print("=" * 55)
    print(f"  MongoDB         : {MONGO_DB_NAME} ({masked_uri})")
    print(f"  Accounts        : 3 authorized users (from .env)")
    print(f"  n8n integration : "
          f"{'ENABLED' if N8N_ENABLED else 'disabled (webhook not set)'}")
    print(f"  Delivery queue  : MongoDB '{automation.DELIVERY_COLLECTION}' "
          f"(pending events resume after restart)")
    print(f"  Open            : http://{APP_HOST}:{APP_PORT}")
    print("=" * 55)
    # Resume any webhook deliveries that were still pending when the
    # application last stopped (the queue itself lives in MongoDB).
    automation.start_delivery_worker()
    app.run(
        host=APP_HOST,
        port=APP_PORT,
        debug=APP_DEBUG,
    )
