"""
AUTOLIB - isolated record deletion routes (validated, protected).

One new blueprint serves every Delete / Delete Selected action:

    POST /records/delete      form fields: section, ids (repeated), csrf_token, next

Safety rules (the existing single-record routes in app.py are untouched and
keep working exactly as before):

* Only authorized accounts (same session check as the rest of the app).
* CSRF token is enforced by the application's existing before_request hook.
* Only the exact identifiers that were submitted are used - every id is
  treated as a plain string and the record is re-read from MongoDB before it
  is removed.  No wildcard, regex or broad query is ever built from input.
* Relationships are respected:
    books        - refused if the book has active OR historical transactions
    students     - refused if active loans exist; a student with history is
                   deactivated instead of deleted (existing app policy)
    transactions - refused while still issued; a returned transaction may be
                   deleted (approved policy for this feature)
* No cascade deletion and no automation/webhook calls of any kind.
* Deletions run inside the existing run_in_transaction() helper, so a batch
  is atomic where MongoDB supports transactions.
"""

import logging
from functools import wraps

from flask import (
    Blueprint, abort, flash, redirect, request, session, url_for,
)

from MAIN import find_authorized_user
from database import get_db, run_in_transaction

logger = logging.getLogger("autolib.delete")

delete_bp = Blueprint("records", __name__)

# section key -> (singular label, fallback page endpoint)
_SECTIONS = {
    "students": ("student", "students"),
    "books": ("book", "books"),
    "issued": ("issued book", "issued_books"),
    "returned": ("returned book", "returned_books"),
    "transactions": ("transaction", "transactions"),
}

# A librarian never legitimately selects more than a page's worth; the cap
# simply bounds the work a single request can ask for.
_MAX_IDS = 500


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _login_required(view):
    """Same authorization check as the application's own login_required."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        email = session.get("user_email")
        if not email:
            flash("Please log in to access that page.", "warning")
            return redirect(url_for("login", next=request.path))
        if find_authorized_user(email) is None:
            session.clear()
            flash("Your account is no longer authorized. "
                  "Please sign in again.", "warning")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapper


def _kw(session_handle):
    """Pass the Mongo session only when there is one."""
    return {"session": session_handle} if session_handle is not None else {}


def _clean_ids(values):
    """Trimmed, de-duplicated identifiers straight from the form."""
    seen = set()
    cleaned = []
    for raw in values or []:
        value = str(raw or "").strip()
        if not value or value in seen:
            continue
        seen.add(value)
        cleaned.append(value)
        if len(cleaned) >= _MAX_IDS:
            break
    return cleaned


def _empty_result():
    return {"deleted": 0, "deactivated": 0, "blocked": [], "missing": []}


def _safe_next(section):
    """Redirect back to the page the librarian was on (local URLs only)."""
    target = (request.form.get("next") or "").strip()
    if target.startswith("/") and not target.startswith("//"):
        return target
    return url_for(_SECTIONS[section][1])


def _blocked_summary(blocked, limit=5):
    shown = "; ".join(f"{record_id} ({reason})"
                      for record_id, reason in blocked[:limit])
    if len(blocked) > limit:
        shown += f" ... and {len(blocked) - limit} more"
    return shown


# ---------------------------------------------------------------------------
# Per-section deletion (called inside a transaction)
# ---------------------------------------------------------------------------
def _delete_books(db, session_handle, ids, result):
    for book_id in ids:
        book = db.books.find_one({"book_id": book_id}, **_kw(session_handle))
        if not book:
            result["missing"].append(book_id)
            continue

        active = db.transactions.count_documents(
            {"book_id": book_id, "status": "Issued"}, **_kw(session_handle))
        if active:
            result["blocked"].append(
                (book_id, "has active issued transactions - return it first"))
            continue

        # Existing rule: borrowing history is never destroyed.
        history = db.transactions.count_documents(
            {"book_id": book_id}, **_kw(session_handle))
        if history:
            result["blocked"].append(
                (book_id, "has borrowing history"))
            continue

        db.books.delete_one({"_id": book["_id"]}, **_kw(session_handle))
        result["deleted"] += 1


def _delete_students(db, session_handle, ids, result):
    for student_id in ids:
        student = db.students.find_one({"student_id": student_id},
                                       **_kw(session_handle))
        if not student:
            result["missing"].append(student_id)
            continue

        active = db.transactions.count_documents(
            {"student_id": student_id, "status": "Issued"},
            **_kw(session_handle))
        if active:
            result["blocked"].append(
                (student_id, "has active issued books - return them first"))
            continue

        history = db.transactions.count_documents(
            {"student_id": student_id}, **_kw(session_handle))
        if history:
            # Mirror the existing single-delete behaviour: deactivate, never
            # destroy a student's borrowing history.
            db.students.update_one({"student_id": student_id},
                                   {"$set": {"active": 0}},
                                   **_kw(session_handle))
            result["deactivated"] += 1
            continue

        db.students.delete_one({"_id": student["_id"]}, **_kw(session_handle))
        result["deleted"] += 1


def _delete_transactions(db, session_handle, ids, result):
    for transaction_id in ids:
        txn = db.transactions.find_one({"transaction_id": transaction_id},
                                       **_kw(session_handle))
        if not txn:
            result["missing"].append(transaction_id)
            continue

        # An active loan must be returned through the normal Return Book
        # process - deleting it would orphan the book and the student.
        if txn.get("status") != "Returned":
            result["blocked"].append(
                (transaction_id, "still issued - process the return first"))
            continue

        db.transactions.delete_one({"_id": txn["_id"]}, **_kw(session_handle))
        result["deleted"] += 1


_HANDLERS = {
    "books": _delete_books,
    "students": _delete_students,
    "issued": _delete_transactions,
    "returned": _delete_transactions,
    "transactions": _delete_transactions,
}


# ---------------------------------------------------------------------------
# Route
# ---------------------------------------------------------------------------
@delete_bp.route("/records/delete", methods=["POST"])
@_login_required
def delete_records():
    section = (request.form.get("section") or "").strip()
    handler = _HANDLERS.get(section)
    if handler is None:
        abort(404)

    ids = _clean_ids(request.form.getlist("ids"))
    if not ids:
        flash("No records were selected, so nothing was deleted.", "warning")
        return redirect(_safe_next(section))

    label = _SECTIONS[section][0]
    result = _empty_result()

    def work(db, session_handle):
        handler(db, session_handle, ids, result)

    try:
        run_in_transaction(work)
    except Exception:
        logger.exception("Record deletion failed (section=%s, ids=%s)",
                         section, ids)
        flash("Could not delete the selected record(s) because of a "
              "database error. Nothing was changed.", "danger")
        return redirect(_safe_next(section))

    deleted = result["deleted"]
    deactivated = result["deactivated"]
    blocked = result["blocked"]
    missing = result["missing"]

    if deleted:
        flash(f"Deleted {deleted} {label} record(s).", "success")
    if deactivated:
        flash(f"{deactivated} student(s) have borrowing history, so they "
              "were deactivated instead of deleted (existing AUTOLIB "
              "policy).", "info")
    if missing:
        flash(f"{len(missing)} selected record(s) no longer exist and were "
              "skipped.", "warning")
    if blocked:
        level = "warning" if (deleted or deactivated) else "danger"
        flash(f"{len(blocked)} record(s) could not be deleted: "
              f"{_blocked_summary(blocked)}", level)
        if section in ("issued", "returned", "transactions") \
                and not deleted:
            flash("Active loans must be returned first: open Return Book, "
                  "process the return, then delete the returned record.",
                  "info")
        elif section == "books" and not deleted:
            flash("Books with active loans or borrowing history are kept on "
                  "purpose so the library history stays complete.", "info")
        elif section == "students" and not deleted and not deactivated:
            flash("Students with active loans cannot be removed. Return the "
                  "issued books first.", "info")

    if not (deleted or deactivated or blocked or missing):
        flash("Nothing was deleted.", "info")

    return redirect(_safe_next(section))
