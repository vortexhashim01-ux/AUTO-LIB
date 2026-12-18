"""
AUTOLIB - Download / export routes (isolated, READ-ONLY).

A single new blueprint serves the Download buttons that live in the section
headers.  It is deliberately separate from app.py's existing routes:

    GET /export/<section>?format=xlsx|pdf|docx|json&<page filters>

* Only reads MongoDB (through export_service.py) - never writes.
* Re-uses the session login check, so the same authorized accounts and the
  same permissions apply.  Login logic itself is not modified.
* Any filters the page currently has (q, category, availability, department,
  status, when) are passed straight through, so the download matches what the
  librarian is looking at - across every page, not just the visible one.

app.py only gains two lines: importing this module's blueprint and
registering it.
"""

from functools import wraps
from urllib.parse import urlsplit

from flask import (
    Blueprint, Response, abort, flash, redirect, request, session, url_for,
)

from MAIN import find_authorized_user
import export_service

export_bp = Blueprint("export", __name__)

# Section -> the page to return to (only used for a friendly empty result).
_SECTION_ENDPOINTS = {
    "students": "students",
    "books": "books",
    "issued": "issued_books",
    "returned": "returned_books",
    "transactions": "transactions",
    "overdue": "overdue_books",
}


def _login_required(view):
    """
    Same check as the app's login_required decorator, kept local so the
    existing authentication code is never touched.
    """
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


def _back_to_section(section_key):
    """Return to the section page, keeping the filters that were applied."""
    referrer = request.referrer
    if referrer:
        parts = urlsplit(referrer)
        if not parts.netloc or parts.netloc == request.host:
            query = f"?{parts.query}" if parts.query else ""
            return redirect((parts.path or "/") + query)
    return redirect(url_for(_SECTION_ENDPOINTS[section_key]))


@export_bp.route("/export/<section_key>")
@_login_required
def download(section_key):
    """Download the records of one section in the requested format."""
    if section_key not in export_service.section_names():
        abort(404)

    fmt = (request.args.get("format") or "").strip().lower()
    if fmt not in export_service.FORMATS:
        flash("Please choose a download format "
              "(Excel, PDF, Document or Structured Data).", "warning")
        return _back_to_section(section_key)

    section, rows = export_service.build(section_key, request.args)

    if not rows:
        flash("No data available to download.", "info")
        return _back_to_section(section_key)

    payload = export_service.render(fmt, section, rows)
    content_type = export_service.mimetype(fmt)
    if fmt == "json":
        content_type += "; charset=utf-8"

    response = Response(payload, mimetype=content_type)
    response.headers["Content-Disposition"] = (
        f'attachment; filename="{export_service.filename(section, fmt)}"'
    )
    response.headers["Content-Length"] = str(len(payload))
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response
