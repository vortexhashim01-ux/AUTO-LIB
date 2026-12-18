"""
AUTOLIB - Universal Student & Book Import routes (isolated blueprint).

    GET  /import/<section>            upload form (students | books)
    POST /import/<section>            read the file -> MANDATORY preview
    POST /import/<section>/remap      apply the librarian's field mapping
    POST /import/<section>/confirm    insert the confirmed rows
    GET  /import/<section>/result     import summary + per-record reasons

Safety properties:
* Authorized session required (same check as the rest of AUTOLIB).
* The application's existing global CSRF hook protects every POST.
* Nothing is written on upload or remap - only on explicit confirmation.
* Existing collections / schema only (students, books).  No new collection,
  no schema change, no automation / webhook / email calls of any kind.
* Duplicates are re-checked against the LIVE database inside the import
  step and skipped (never overwritten); rows are inserted in one existing
  run_in_transaction() batch with rollback in the non-transaction fallback.
"""

import json
import logging
import os
import secrets
import time
from collections import OrderedDict
from datetime import datetime
from functools import wraps

from flask import (
    Blueprint, abort, flash, g, redirect, render_template, request, session,
    url_for,
)

from database import get_db, run_in_transaction
from MAIN import (
    BOOK_CATEGORIES, BOOK_CONDITIONS, DEPARTMENTS, SECTIONS, YEARS,
    find_authorized_user,
)
import import_extract
import smart_import

logger = logging.getLogger("autolib.import")

import_bp = Blueprint("imports", __name__, url_prefix="/import")

_MAX_FILE_BYTES = import_extract.MAX_FILE_BYTES
_MAX_ROWS = import_extract.MAX_ROWS
_FILE_TYPE_LABELS = import_extract.FILE_TYPE_LABELS

# Finished import summaries (for the result page).  Bounded in-memory store:
# only a random token lives in the signed session cookie.
_RESULTS = OrderedDict()
_RESULTS_LIMIT = 20
_RESULTS_TTL = 3600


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
        user = find_authorized_user(email)
        if user is None:
            session.clear()
            flash("Your account is no longer authorized. "
                  "Please sign in again.", "warning")
            return redirect(url_for("login"))
        # Same shape the application's own login_required puts on g.admin, so
        # the shared base layout renders the sidebar/topbar for these pages.
        g.admin = {
            "id": user["email"],
            "username": user["username"],
            "email": user["email"],
        }
        return view(*args, **kwargs)
    return wrapper


def _valid_section(section):
    return section in smart_import.SECTION_KEYS


def _safe_filename(value):
    name = os.path.basename(str(value or "").strip())
    return name[:180] or "uploaded file"


def _store_result(result):
    token = secrets.token_urlsafe(16)
    now = time.time()
    for key in [k for k, (ts, _) in _RESULTS.items()
                if now - ts > _RESULTS_TTL]:
        _RESULTS.pop(key, None)
    _RESULTS[token] = (now, result)
    while len(_RESULTS) > _RESULTS_LIMIT:
        _RESULTS.popitem(last=False)
    return token


def _datalists():
    return {
        "departments": DEPARTMENTS,
        "years": YEARS,
        "sections": SECTIONS,
        "categories": BOOK_CATEGORIES,
        "conditions": BOOK_CONDITIONS,
    }


def _render_upload(section, filename=""):
    return render_template(
        "import_universal.html", mode="upload", section=section,
        cfg=smart_import.SECTION_CFG[section], filename=filename,
        max_mb=_MAX_FILE_BYTES // (1024 * 1024), max_rows=_MAX_ROWS,
    )


def _render_preview(section, filename, file_type, columns, raw_rows,
                    warnings, mapping, auto_notes):
    db = get_db()
    cfg = smart_import.SECTION_CFG[section]
    existing = smart_import.fetch_existing(db, section)
    mapped = smart_import.apply_mapping(section, columns, raw_rows, mapping)
    preview_rows = smart_import.evaluate_rows(
        section, mapped, [True] * len(mapped), existing)
    analysis = smart_import.analyze_mapping(
        section, columns, mapping, auto_notes)
    counts = {
        "total": len(preview_rows),
        "valid": sum(1 for r in preview_rows if r["status"] == "ok"),
        "duplicate": sum(1 for r in preview_rows
                         if r["status"] == "duplicate"),
        "invalid": sum(1 for r in preview_rows if r["status"] == "invalid"),
    }
    raw_grid = [[row.get(col["key"], "") for col in columns]
                for row in raw_rows]
    return render_template(
        "import_universal.html", mode="preview", section=section, cfg=cfg,
        filename=filename, file_type=file_type,
        file_type_label=_FILE_TYPE_LABELS.get(file_type, "file"),
        columns=columns, mapping=mapping, analysis=analysis,
        preview_rows=preview_rows, counts=counts,
        extract_warnings=warnings, warnings_json=json.dumps(warnings),
        raw_grid=raw_grid, datalists=_datalists(),
    )


def _read_raw_table(form):
    """Re-build the neutral table posted back by the preview's remap form."""
    try:
        col_count = int(form.get("col_count", "0") or 0)
        row_count = int(form.get("row_count", "0") or 0)
    except (TypeError, ValueError):
        return None, None
    if not (0 < col_count <= 200) or not (0 < row_count <= _MAX_ROWS):
        return None, None
    columns = []
    for ci in range(col_count):
        label = str(form.get(f"col_{ci}_label", "") or "")[:200]
        columns.append({"key": f"c{ci}", "label": label})
    rows = []
    for ri in range(row_count):
        row = {}
        for ci in range(col_count):
            row[f"c{ci}"] = form.get(f"cell_{ri}_{ci}", "")
        rows.append(row)
    return columns, rows


# ---------------------------------------------------------------------------
# 1. Upload -> extract -> preview (nothing is saved here)
# ---------------------------------------------------------------------------
@import_bp.route("/<section>", methods=["GET", "POST"])
@_login_required
def import_section(section):
    if not _valid_section(section):
        abort(404)
    if request.method == "GET":
        return _render_upload(section)

    upload = request.files.get("import_file")
    if upload is None or not upload.filename:
        flash("Please choose a file to import.", "danger")
        return _render_upload(section)

    filename = _safe_filename(upload.filename)
    data = upload.read(_MAX_FILE_BYTES + 1)
    if len(data) > _MAX_FILE_BYTES:
        flash(f"The file is larger than the {_MAX_FILE_BYTES // (1024 * 1024)}"
              f" MB limit. Please upload a smaller file.", "danger")
        return _render_upload(section, filename)

    try:
        extracted = import_extract.extract(section, filename, data)
    except import_extract.ImportFileError as exc:
        flash(str(exc), "danger")
        return _render_upload(section, filename)

    mapping, notes = smart_import.auto_detect_mapping(
        section, extracted["columns"])
    flash(
        f"Extracted {len(extracted['rows'])} record(s) from '{filename}'. "
        "Review the preview, correct the field mapping if needed, and confirm "
        "- nothing has been saved to the database yet.",
        "info",
    )
    return _render_preview(
        section, filename, extracted["file_type"], extracted["columns"],
        extracted["rows"], extracted["warnings"], mapping, notes)


# ---------------------------------------------------------------------------
# 2. Re-apply the mapping chosen by the librarian
# ---------------------------------------------------------------------------
@import_bp.route("/<section>/remap", methods=["POST"])
@_login_required
def remap_preview(section):
    if not _valid_section(section):
        abort(404)
    columns, rows = _read_raw_table(request.form)
    if not columns or not rows:
        flash("The import preview data was missing or invalid. Please upload "
              "the file again.", "warning")
        return redirect(url_for("imports.import_section", section=section))

    filename = _safe_filename(request.form.get("filename"))
    file_type = str(request.form.get("file_type") or "").strip()
    if file_type not in _FILE_TYPE_LABELS:
        file_type = ""
    try:
        warnings = json.loads(request.form.get("warnings_json") or "[]")
        if not isinstance(warnings, list):
            warnings = []
        warnings = [str(w) for w in warnings][:20]
    except Exception:
        warnings = []

    mapping, errors = smart_import.apply_manual_mapping(
        section, columns, request.form)
    for message in errors:
        flash(message, "danger")
    if not errors:
        flash("Field mapping updated. Review the preview again - nothing has "
              "been saved yet.", "info")
    return _render_preview(section, filename, file_type, columns, rows,
                           warnings, mapping, {})


# ---------------------------------------------------------------------------
# 3. Confirm: insert the reviewed rows into the existing collection
# ---------------------------------------------------------------------------
@import_bp.route("/<section>/confirm", methods=["POST"])
@_login_required
def confirm_import(section):
    if not _valid_section(section):
        abort(404)
    cfg = smart_import.SECTION_CFG[section]
    fields = cfg["fields"]

    row_count = request.form.get("row_count", type=int) or 0
    if row_count <= 0:
        flash("Nothing to import - no preview rows were submitted.",
              "warning")
        return redirect(url_for("imports.import_section", section=section))
    if row_count > _MAX_ROWS:
        flash(f"Too many rows in one submission (maximum {_MAX_ROWS}).",
              "danger")
        return redirect(url_for("imports.import_section", section=section))
    if (request.form.get("mapping_needs_confirm") == "1"
            and not request.form.get("mapping_confirm")):
        flash("Please confirm the field mapping before importing (tick the "
              "'I have checked the field mapping' box).", "danger")
        return redirect(url_for("imports.import_section", section=section))

    filename = _safe_filename(request.form.get("filename"))
    file_type = str(request.form.get("file_type") or "").strip()
    if file_type not in _FILE_TYPE_LABELS:
        file_type = ""

    recs, included = [], []
    for index in range(row_count):
        recs.append({field: request.form.get(
            f"row_{index}_{field}", "") for field in fields})
        included.append(bool(request.form.get(f"row_{index}_include")))

    db = get_db()
    existing = smart_import.fetch_existing(db, section)
    rows = smart_import.evaluate_rows(section, recs, included, existing)

    now = datetime.now().isoformat(timespec="seconds")
    to_insert = [row for row in rows if row["status"] == "ok"]
    inserted_ids = []
    error_message = ""

    if to_insert:
        id_field = "book_id" if section == "books" else "student_id"
        docs = [(row, smart_import.build_doc(section, row["_norm"], now))
                for row in to_insert]

        def _work(conn, session_handle):
            try:
                for _row, doc in docs:
                    conn[section].insert_one(dict(doc),
                                             session=session_handle)
                    inserted_ids.append(doc[id_field])
            except Exception:
                # Non-transaction fallback: undo this batch so a failed import
                # never leaves a partial batch behind.
                if session_handle is None and inserted_ids:
                    conn[section].delete_many(
                        {id_field: {"$in": list(inserted_ids)}})
                    inserted_ids.clear()
                raise

        try:
            run_in_transaction(_work)
        except Exception:
            logger.exception("Import failed (section=%s, rows=%d)",
                             section, len(docs))
            inserted_ids = []
            error_message = (
                "The database rejected the import, so no records were saved. "
                "Nothing was imported - please try again.")

    counts = {"total": len(rows), "imported": 0, "duplicates": 0,
              "invalid": 0, "excluded": 0, "failed": 0}
    report_rows = []
    for row in rows:
        status = row["status"]
        if status == "ok":
            if error_message:
                outcome = "failed"
                reason = "Not saved - the database rejected the import."
                counts["failed"] += 1
            else:
                outcome = "imported"
                reason = ""
                counts["imported"] += 1
        elif status == "duplicate":
            outcome = "duplicate"
            reason = "; ".join(row["reasons"])
            counts["duplicates"] += 1
        elif status == "invalid":
            outcome = "invalid"
            reason = "; ".join(row["reasons"])
            counts["invalid"] += 1
        else:
            outcome = "excluded"
            reason = "; ".join(row["reasons"])
            counts["excluded"] += 1
        report_rows.append({
            "row": row["row_no"], "label": row["label"],
            "outcome": outcome, "reason": reason,
        })

    result = {
        "section": section,
        "filename": filename,
        "file_type_label": _FILE_TYPE_LABELS.get(file_type, "file"),
        "total": counts["total"],
        "imported": counts["imported"],
        "duplicates": counts["duplicates"],
        "invalid": counts["invalid"],
        "excluded": counts["excluded"],
        "failed": counts["failed"],
        "error": error_message,
        "rows": report_rows,
        "page_endpoint": cfg["page_endpoint"],
        "section_noun": cfg["section_noun"],
        "title": cfg["title"],
    }
    token = _store_result(result)
    session["import_result_token"] = token
    session["import_result_section"] = section
    return redirect(url_for("imports.import_result", section=section))


# ---------------------------------------------------------------------------
# 4. Result summary page
# ---------------------------------------------------------------------------
@import_bp.route("/<section>/result")
@_login_required
def import_result(section):
    if not _valid_section(section):
        abort(404)
    token = session.get("import_result_token")
    entry = None
    if token and session.get("import_result_section") == section:
        entry = _RESULTS.get(token)
    if not entry:
        flash("No import result is available - please upload a file to start "
              "an import.", "info")
        return redirect(url_for("imports.import_section", section=section))
    return render_template(
        "import_result.html", result=entry[1], section=section,
        cfg=smart_import.SECTION_CFG[section],
    )
