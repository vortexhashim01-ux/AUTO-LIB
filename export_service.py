"""
AUTOLIB - Section export service (READ-ONLY).

Turns the records already visible in a section into a genuine downloadable
file.  Four formats are produced:

    xlsx - real Excel workbook (openpyxl)
    pdf  - paginated PDF document (ReportLab)
    docx - real Word document with tables (python-docx)
    json - structured, valid JSON

Design rules
------------
* READ ONLY.  This module only ever calls find() / count_documents() - it
  never inserts, updates or deletes anything, so exporting can never modify
  the library data.
* The existing MongoDB collections (students, books, transactions) are used;
  no new database and no new collection is created.
* The filter rules mirror the matching page route, so an export contains the
  same rows the librarian sees (all pages, not just the visible page).
* Nothing here imports app.py, so the application module stays untouched
  apart from registering the isolated blueprint in export_routes.py.

All the public entry points are:

    section_names()                 -> tuple of valid section keys
    build(section_key, params)      -> (SectionSpec, [row dict, ...])
    render(fmt, section, rows)      -> bytes
    filename(section, fmt)          -> "AUTOLIB_Students_20261215-1830.xlsx"
"""

from __future__ import annotations

import io
import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from pymongo import ASCENDING, DESCENDING

from MAIN import TIMEZONE
from database import get_db

IST = ZoneInfo(TIMEZONE)
IST_LABEL = "%d-%b-%Y %I:%M:%S %p IST"

FORMATS = {
    "xlsx": {
        "label": "Excel",
        "extension": "xlsx",
        "mimetype": ("application/vnd.openxmlformats-officedocument"
                     ".spreadsheetml.sheet"),
    },
    "pdf": {
        "label": "PDF",
        "extension": "pdf",
        "mimetype": "application/pdf",
    },
    "docx": {
        "label": "Document",
        "extension": "docx",
        "mimetype": ("application/vnd.openxmlformats-officedocument"
                     ".wordprocessingml.document"),
    },
    "json": {
        "label": "Structured Data",
        "extension": "json",
        "mimetype": "application/json",
    },
}


# ---------------------------------------------------------------------------
# Small value helpers
# ---------------------------------------------------------------------------
def today_str():
    return date.today().isoformat()


def now_ist():
    return datetime.now(IST)


def now_ist_iso():
    return now_ist().isoformat(timespec="seconds")


def now_ist_display():
    return now_ist().strftime(IST_LABEL)


def _txt(value):
    """Anything -> trimmed text ('' for empty values)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return str(value).strip()


def _to_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return ""


def _to_date(value):
    """'YYYY-MM-DD' / date / datetime -> date ('' when unparsable)."""
    if value is None or value == "":
        return ""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except ValueError:
        return _txt(value)


def _to_datetime(value):
    """ISO timestamp -> aware datetime in the configured timezone."""
    if value is None or value == "":
        return ""
    if isinstance(value, datetime):
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(str(value))
        except ValueError:
            return _txt(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=IST)      # legacy rows stored naive
    return moment.astimezone(IST)


_CONVERTERS = {
    "text": _txt,
    "int": _to_int,
    "date": _to_date,
    "datetime": _to_datetime,
}


def _display(value, kind):
    """Readable text for PDF / Word / JSON cell values."""
    if value is None or value == "":
        return ""
    if kind == "date" and isinstance(value, date) and not isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if kind == "datetime" and isinstance(value, datetime):
        return value.strftime(IST_LABEL)
    return str(value)


def _json_value(value, kind):
    """Preserve the data type as closely as JSON allows."""
    if value is None or value == "":
        return ""
    if kind == "date" and isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    if kind == "datetime" and isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (int, float, bool)) or kind == "int":
        return value
    return str(value)


# ---------------------------------------------------------------------------
# Column / section definitions
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Column:
    label: str
    field: str
    kind: str = "text"          # text | int | date | datetime


@dataclass(frozen=True)
class SectionSpec:
    key: str
    title: str
    slug: str
    columns: tuple

    @property
    def fields(self):
        return tuple(c.field for c in self.columns)


def _make_rows(columns, records):
    """Apply the right converter to every column of every source record."""
    rows = []
    for record in records:
        row = {}
        for column in columns:
            converter = _CONVERTERS.get(column.kind, _txt)
            row[column.field] = converter(record.get(column.field))
        rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# Filter helpers - same semantics as the matching page routes
# ---------------------------------------------------------------------------
def _txn_search_filter(db, search, include_txn_id=True):
    """Reproduce the app's transaction search (ID / book / student names)."""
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


def _txn_records(db, filt, sort_field, descending=True):
    """
    Transaction documents plus the display fields the pages show, built from
    the book / student collections (manual join, read only).
    """
    txns = list(db.transactions.find(filt).sort(
        sort_field, DESCENDING if descending else ASCENDING))
    books = _books_by_id(db, [t.get("book_id") for t in txns])
    students = _students_by_id(db, [t.get("student_id") for t in txns])

    records = []
    for txn in txns:
        book = books.get(txn.get("book_id")) or {}
        student = students.get(txn.get("student_id")) or {}
        row = dict(txn)                       # local copy - never written back
        row.pop("_id", None)
        row["book_name"] = book.get("name", "")
        row["book_author"] = book.get("author", "")
        row["student_name"] = student.get("name", "")
        row["student_department"] = student.get("department", "")
        row["sid"] = student.get("student_id") or txn.get("student_id", "")
        row["roll"] = row["sid"]

        due = _to_date(txn.get("return_date"))
        if txn.get("status") == "Issued" and isinstance(due, date):
            row["overdue_days"] = max(0, (date.today() - due).days)
        else:
            row["overdue_days"] = 0
        records.append(row)
    return records


# ---------------------------------------------------------------------------
# Per-section builders
# ---------------------------------------------------------------------------
def _build_students(db, params):
    search = (params.get("q") or "").strip()
    department = (params.get("department") or "").strip()

    filt = {}
    if search:
        rx = re.compile(re.escape(search), re.IGNORECASE)
        filt["$or"] = [{"name": rx}, {"student_id": rx}, {"email": rx}]
    if department:
        filt["department"] = department

    docs = list(db.students.find(filt).sort("name", ASCENDING))
    records = []
    for doc in docs:
        row = dict(doc)
        row.pop("_id", None)
        row["status"] = "Active" if doc.get("active") else "Deactivated"
        records.append(row)

    columns = (
        Column("Student ID", "student_id"),
        Column("Student Name", "name"),
        Column("Department", "department"),
        Column("Year", "year"),
        Column("Section", "section"),
        Column("Email", "email"),
        Column("Phone", "phone"),
        Column("Status", "status"),
        Column("Registered On", "created_at", "datetime"),
    )
    return columns, records


def _build_books(db, params):
    search = (params.get("q") or "").strip()
    category = (params.get("category") or "").strip()
    availability = (params.get("availability") or "").strip()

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

    docs = list(db.books.find(filt).sort("name", ASCENDING))
    records = []
    for doc in docs:
        row = dict(doc)
        row.pop("_id", None)
        row["availability"] = "Available" if doc.get("available") else "Unavailable"
        records.append(row)

    columns = (
        Column("Book ID", "book_id"),
        Column("Book Name", "name"),
        Column("Author", "author"),
        Column("ISBN", "isbn"),
        Column("Category", "category"),
        Column("Condition", "condition"),
        Column("Availability", "availability"),
        Column("Quantity", "quantity", "int"),
        Column("Available Copies", "available_copies", "int"),
        Column("Description", "description"),
        Column("Added On", "created_at", "datetime"),
        Column("Last Updated", "updated_at", "datetime"),
    )
    return columns, records


def _build_issued(db, params):
    search = (params.get("q") or "").strip()
    filt = {"status": "Issued"}
    if search:
        filt = {"$and": [{"status": "Issued"},
                         _txn_search_filter(db, search)]}

    records = _txn_records(db, filt, "created_at", descending=True)
    columns = (
        Column("Transaction ID", "transaction_id"),
        Column("Book ID", "book_id"),
        Column("Book Name", "book_name"),
        Column("Author", "book_author"),
        Column("Student ID", "sid"),
        Column("Student Name", "student_name"),
        Column("Department", "student_department"),
        Column("Issue Date", "issue_date", "date"),
        Column("Expected Return Date", "return_date", "date"),
        Column("Overdue Days", "overdue_days", "int"),
        Column("Issued At", "created_at", "datetime"),
        Column("Status", "status"),
    )
    return columns, records


def _build_returned(db, params):
    search = (params.get("q") or "").strip()
    when = (params.get("when") or "").strip()

    filt = {"status": "Returned"}
    if when == "today":
        filt["actual_return_date"] = today_str()
    if search:
        filt = {"$and": [filt, _txn_search_filter(db, search)]}

    records = _txn_records(db, filt, "actual_return_date", descending=True)
    columns = (
        Column("Transaction ID", "transaction_id"),
        Column("Student Roll Number", "roll"),
        Column("Student Name", "student_name"),
        Column("Department", "student_department"),
        Column("Book ID", "book_id"),
        Column("Book Name", "book_name"),
        Column("Issue Date", "issue_date", "date"),
        Column("Expected Return Date", "return_date", "date"),
        Column("Actual Return Date", "actual_return_date", "date"),
        Column("Exact Return Time", "return_time", "datetime"),
        Column("Status", "status"),
    )
    return columns, records


def _build_transactions(db, params):
    search = (params.get("q") or "").strip()
    status = (params.get("status") or "").strip()

    filt = {}
    if status in ("Issued", "Returned"):
        filt["status"] = status
    if search:
        sfilt = _txn_search_filter(db, search)
        filt = {"$and": [filt, sfilt]} if filt else sfilt

    records = _txn_records(db, filt, "created_at", descending=True)
    columns = (
        Column("Transaction ID", "transaction_id"),
        Column("Book ID", "book_id"),
        Column("Book Name", "book_name"),
        Column("Student ID", "sid"),
        Column("Student Name", "student_name"),
        Column("Department", "student_department"),
        Column("Issue Date", "issue_date", "date"),
        Column("Expected Return", "return_date", "date"),
        Column("Returned On", "actual_return_date", "date"),
        Column("Exact Return Time", "return_time", "datetime"),
        Column("Status", "status"),
    )
    return columns, records


def _build_overdue(db, params):
    filt = {"status": "Issued", "return_date": {"$lt": today_str()}}
    # Sorted exactly like the Overdue page (oldest due date first).
    records = _txn_records(db, filt, "return_date", descending=False)
    columns = (
        Column("Student Name", "student_name"),
        Column("Student ID", "student_id"),
        Column("Department", "student_department"),
        Column("Book Name", "book_name"),
        Column("Book ID", "book_id"),
        Column("Issue Date", "issue_date", "date"),
        Column("Expected Return Date", "return_date", "date"),
        Column("Overdue Days", "overdue_days", "int"),
        Column("Status", "status"),
    )
    return columns, records


# key -> (title, slug, builder)
_BUILDERS = {
    "students": ("Student Records", "Students", _build_students),
    "books": ("Book Records", "Books", _build_books),
    "issued": ("Issued Books", "Issued_Books", _build_issued),
    "returned": ("Returned Books", "Returned_Books", _build_returned),
    "transactions": ("All Transactions", "Transactions", _build_transactions),
    "overdue": ("Overdue Books", "Overdue_Books", _build_overdue),
}


def section_names():
    return tuple(_BUILDERS)


def build(section_key, params=None):
    """
    Return (SectionSpec, rows) for a section key.

    `params` is any mapping with a .get() (Flask's request.args); the same
    query parameters the page uses are honoured.  Raises KeyError for an
    unknown section.
    """
    title, slug, builder = _BUILDERS[section_key]
    db = get_db()
    columns, records = builder(db, params or {})
    section = SectionSpec(section_key, title, slug, tuple(columns))
    return section, _make_rows(section.columns, records)


# ---------------------------------------------------------------------------
# Renderer: Excel (.xlsx)
# ---------------------------------------------------------------------------
def _sheet_name(title):
    safe = re.sub(r"[\[\]\*:/\\\?]", " ", title).strip()
    return safe[:31] or "Export"


def render_xlsx(section, rows):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = _sheet_name(section.title)

    columns = section.columns
    last_col = max(1, len(columns))

    maroon = "7E1D3C"
    header_fill = PatternFill("solid", fgColor=maroon)
    stripe_fill = PatternFill("solid", fgColor="FDF9FB")
    thin = Side(style="thin", color="EADDE3")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # --- title band ---------------------------------------------------------
    ws.merge_cells(start_row=1, start_column=1,
                   end_row=1, end_column=last_col)
    title_cell = ws.cell(row=1, column=1, value=f"AUTOLIB - {section.title}")
    title_cell.font = Font(bold=True, size=14, color="FFFFFF")
    title_cell.fill = header_fill
    title_cell.alignment = Alignment(vertical="center", indent=1)
    ws.row_dimensions[1].height = 26

    ws.merge_cells(start_row=2, start_column=1,
                   end_row=2, end_column=last_col)
    meta = ws.cell(row=2, column=1,
                   value=(f"Exported {now_ist_display()}  |  "
                          f"{len(rows)} record(s)"))
    meta.font = Font(italic=True, size=9, color=maroon)
    meta.alignment = Alignment(vertical="center", indent=1)

    header_row = 4
    first_data_row = header_row + 1

    # --- header row ---------------------------------------------------------
    for index, column in enumerate(columns, start=1):
        cell = ws.cell(row=header_row, column=index, value=column.label)
        cell.font = Font(bold=True, size=10, color="FFFFFF")
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="left", vertical="center",
                                   wrap_text=True)
        cell.border = border
    ws.row_dimensions[header_row].height = 22

    # --- data rows ----------------------------------------------------------
    widths = [len(column.label) for column in columns]
    for row_index, row in enumerate(rows, start=first_data_row):
        for col_index, column in enumerate(columns, start=1):
            raw = row.get(column.field, "")
            cell = ws.cell(row=row_index, column=col_index)
            if column.kind == "date" and isinstance(raw, date) \
                    and not isinstance(raw, datetime):
                cell.value = raw
                cell.number_format = "yyyy-mm-dd"
                shown = raw.strftime("%Y-%m-%d")
            elif column.kind == "datetime" and isinstance(raw, datetime):
                cell.value = raw.replace(tzinfo=None)   # Excel: no time zones
                cell.number_format = "dd-mmm-yyyy hh:mm:ss"
                shown = raw.strftime("%Y-%m-%d %H:%M:%S")
            elif column.kind == "int" and isinstance(raw, int) \
                    and not isinstance(raw, bool):
                cell.value = raw
                cell.number_format = "0"
                shown = str(raw)
            else:
                cell.value = raw if raw != "" else None
                shown = str(raw) if raw != "" else ""

            cell.border = border
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            if row_index % 2 == 0:
                cell.fill = stripe_fill
            widths[col_index - 1] = max(widths[col_index - 1],
                                        min(len(shown), 45))

    # --- widths, freeze pane, filter ---------------------------------------
    for col_index, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(col_index)].width = \
            min(max(width + 3, 12), 50)

    ws.freeze_panes = ws.cell(row=first_data_row, column=1)
    if rows:
        ws.auto_filter.ref = (f"A{header_row}:"
                              f"{get_column_letter(last_col)}"
                              f"{first_data_row + len(rows) - 1}")

    stream = io.BytesIO()
    wb.save(stream)
    return stream.getvalue()


# ---------------------------------------------------------------------------
# Renderer: PDF (.pdf)
# ---------------------------------------------------------------------------
def _cell_widths(columns, rows, available, font_size=7.2, padding=6):
    """
    Column widths that never split a value like an ID or a date.

    Every column first gets the room it needs for its longest single token
    (and the longest word of its heading), then the remaining width is shared
    out in proportion to how much text each column really holds.
    """
    char = 0.52 * font_size
    minimums = []
    weights = []

    for column in columns:
        values = [_display(row.get(column.field), column.kind)
                  for row in rows[:400]]
        head_min = max((len(word) for word in column.label.split()),
                       default=1)
        token_min = 1
        for value in values:
            for token in value.split():
                token_min = max(token_min, len(token))
        minimums.append(max(head_min, token_min) * char + padding)

        average = (sum(len(v) for v in values) / len(values)) if values else 1
        weights.append(max(1.0, min(average, 40)))

    total_min = sum(minimums)
    if total_min > available:
        factor = available / total_min
        return [width * factor for width in minimums]

    spare = available - total_min
    total_weight = sum(weights) or 1.0
    return [base + spare * weight / total_weight
            for base, weight in zip(minimums, weights)]


def render_pdf(section, rows):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas as pdfcanvas
    from reportlab.platypus import (Paragraph, SimpleDocTemplate, Spacer,
                                    Table, TableStyle)

    columns = section.columns
    wide = len(columns) > 6
    pagesize = landscape(A4) if wide else A4
    margin = 12 * mm
    available = pagesize[0] - 2 * margin

    maroon = colors.HexColor("#7E1D3C")
    grid = colors.HexColor("#EADDE3")
    stripe = colors.HexColor("#FDF9FB")
    muted = colors.HexColor("#8A7782")

    title_style = ParagraphStyle(
        "AutolibTitle", fontName="Helvetica-Bold", fontSize=15,
        leading=18, textColor=maroon, spaceAfter=2,
    )
    meta_style = ParagraphStyle(
        "AutolibMeta", fontName="Helvetica", fontSize=8,
        leading=11, textColor=muted,
    )
    head_style = ParagraphStyle(
        "AutolibHead", fontName="Helvetica-Bold", fontSize=7.4,
        leading=9.2, textColor=colors.white,
    )
    cell_style = ParagraphStyle(
        "AutolibCell", fontName="Helvetica", fontSize=7.2, leading=9.0,
        textColor=colors.HexColor("#4D3B44"),
    )

    def paragraph(text, style):
        safe = (str(text).replace("&", "&amp;")
                .replace("<", "&lt;").replace(">", "&gt;"))
        return Paragraph(safe or "&nbsp;", style)

    data = [[paragraph(column.label, head_style) for column in columns]]
    for row in rows:
        data.append([paragraph(_display(row.get(column.field), column.kind),
                               cell_style) for column in columns])

    table = Table(data, colWidths=_cell_widths(columns, rows, available),
                  repeatRows=1, splitByRow=1)
    commands = [
        ("BACKGROUND", (0, 0), (-1, 0), maroon),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("GRID", (0, 0), (-1, -1), 0.4, grid),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]
    for index in range(1, len(data)):
        if index % 2 == 0:
            commands.append(("BACKGROUND", (0, index), (-1, index), stripe))
    table.setStyle(TableStyle(commands))

    class NumberedCanvas(pdfcanvas.Canvas):
        """Adds 'Page X of Y' plus a footer line to every page."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._saved = []

        def showPage(self):
            self._saved.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._saved)
            for state in self._saved:
                self.__dict__.update(state)
                self._footer(total)
                super().showPage()
            super().save()

        def _footer(self, total):
            width, _height = self._pagesize
            self.setFont("Helvetica", 7.2)
            self.setFillColor(muted)
            self.drawString(margin, 7 * mm,
                            f"AUTOLIB - {section.title} - generated "
                            f"{now_ist_display()}")
            self.drawRightString(width - margin, 7 * mm,
                                 f"Page {self._pageNumber} of {total}")

    stream = io.BytesIO()
    doc = SimpleDocTemplate(
        stream, pagesize=pagesize,
        leftMargin=margin, rightMargin=margin,
        topMargin=margin, bottomMargin=14 * mm,
        title=f"AUTOLIB - {section.title}",
        author="AUTOLIB",
        subject=f"{section.title} export",
    )
    story = [
        paragraph(f"AUTOLIB - {section.title}", title_style),
        paragraph(f"{len(rows)} record(s)  |  Exported "
                  f"{now_ist_display()}", meta_style),
        Spacer(1, 7),
        table,
    ]
    doc.build(story, canvasmaker=NumberedCanvas)
    return stream.getvalue()


# ---------------------------------------------------------------------------
# Renderer: Word (.docx)
# ---------------------------------------------------------------------------
def _shade(cell, hex_color):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    shading = OxmlElement("w:shd")
    shading.set(qn("w:val"), "clear")
    shading.set(qn("w:color"), "auto")
    shading.set(qn("w:fill"), hex_color)
    cell._tc.get_or_add_tcPr().append(shading)


def _repeat_header(row):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    properties = OxmlElement("w:tblHeader")
    properties.set(qn("w:val"), "true")
    row._tr.get_or_add_trPr().append(properties)


def render_docx(section, rows):
    from docx import Document
    from docx.enum.section import WD_ORIENT
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.shared import Cm, Pt, RGBColor

    columns = section.columns
    document = Document()

    wide = len(columns) > 6
    page = document.sections[0]
    if wide:
        page.orientation = WD_ORIENT.LANDSCAPE
        page.page_width, page.page_height = \
            page.page_height, page.page_width
    page.left_margin = Cm(1.6)
    page.right_margin = Cm(1.6)
    page.top_margin = Cm(1.6)
    page.bottom_margin = Cm(1.6)

    # --- title + meta -------------------------------------------------------
    title = document.add_paragraph()
    run = title.add_run(f"AUTOLIB - {section.title}")
    run.bold = True
    run.font.size = Pt(16)
    run.font.color.rgb = RGBColor(0x7E, 0x1D, 0x3C)

    meta = document.add_paragraph()
    meta_run = meta.add_run(f"{len(rows)} record(s)  |  Exported "
                            f"{now_ist_display()}")
    meta_run.italic = True
    meta_run.font.size = Pt(8.5)
    meta_run.font.color.rgb = RGBColor(0x8A, 0x77, 0x82)
    meta.paragraph_format.space_after = Pt(10)

    # --- table --------------------------------------------------------------
    table = document.add_table(rows=1, cols=len(columns))
    table.style = "Table Grid"
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = True

    header = table.rows[0]
    _repeat_header(header)
    for index, column in enumerate(columns):
        cell = header.cells[index]
        cell.text = ""
        paragraph = cell.paragraphs[0]
        run = paragraph.add_run(column.label)
        run.bold = True
        run.font.size = Pt(8)
        run.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
        _shade(cell, "7E1D3C")

    for row_index, row in enumerate(rows, start=1):
        cells = table.add_row().cells
        for index, column in enumerate(columns):
            cell = cells[index]
            cell.text = ""
            paragraph = cell.paragraphs[0]
            run = paragraph.add_run(_display(row.get(column.field),
                                             column.kind))
            run.font.size = Pt(8)
            if row_index % 2 == 0:
                _shade(cell, "FDF9FB")

    stream = io.BytesIO()
    document.save(stream)
    return stream.getvalue()


# ---------------------------------------------------------------------------
# Renderer: structured JSON
# ---------------------------------------------------------------------------
def render_json(section, rows):
    payload = {
        "application": "AUTOLIB",
        "section": section.title,
        "section_key": section.key,
        "exported_at": now_ist_iso(),
        "record_count": len(rows),
        "columns": [
            {"field": column.field, "label": column.label,
             "type": column.kind}
            for column in section.columns
        ],
        "records": [
            {column.field: _json_value(row.get(column.field), column.kind)
             for column in section.columns}
            for row in rows
        ],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")


# ---------------------------------------------------------------------------
# Public helpers
# ---------------------------------------------------------------------------
_RENDERERS = {
    "xlsx": render_xlsx,
    "pdf": render_pdf,
    "docx": render_docx,
    "json": render_json,
}


def render(fmt, section, rows):
    """Render the rows in the requested format and return the file bytes."""
    try:
        renderer = _RENDERERS[fmt]
    except KeyError:
        raise ValueError(f"Unsupported export format: {fmt!r}") from None
    return renderer(section, rows)


def filename(section, fmt):
    stamp = now_ist().strftime("%Y%m%d-%H%M")
    extension = FORMATS[fmt]["extension"]
    return f"AUTOLIB_{section.slug}_{stamp}.{extension}"


def mimetype(fmt):
    return FORMATS[fmt]["mimetype"]
