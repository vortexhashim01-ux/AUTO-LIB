"""
AUTOLIB - PDF Book Inventory Import (extraction helpers)

Used by the "Import Books from PDF" feature:

* pdfplumber reads the tables and text of every page - multi-page PDFs
  are fully supported.
* PyMuPDF (fitz) is used as a fallback engine when pdfplumber cannot
  locate any records in the file.

Nothing in this module ever writes to the database. Extracted records
are only shown in a preview, where the librarian reviews, edits and
confirms them first. Missing information is reported as missing - it is
never invented.
"""

import io
import re

import pdfplumber


class PdfReadError(Exception):
    """Raised when the uploaded file cannot be read as a PDF."""


# Canonical field order (preview columns + import mapping)
FIELDS = [
    "book_id", "name", "author", "publisher", "edition",
    "isbn", "category", "department", "quantity",
]

FIELD_LABELS = {
    "book_id": "Book ID / Accession Number",
    "name": "Book Title",
    "author": "Author",
    "publisher": "Publisher",
    "edition": "Edition",
    "isbn": "ISBN",
    "category": "Category / Subject",
    "department": "Department",
    "quantity": "Quantity",
}

# Fields that must be present for a record to be importable - the same
# three the existing "Add Book" form requires.
REQUIRED_FIELDS = ("book_id", "name", "author")

# ---------------------------------------------------------------------------
# Table header recognition
# ---------------------------------------------------------------------------
# Ordered from most specific to most general. Earlier entries win when a
# table contains several columns that could map to the same field (e.g.
# "Sr No" and "Accession No" on the same table).
_HEADER_ALIASES = (
    ("book_id", {"accession no", "accession number", "accession", "acc no",
                 "acc number", "accn", "accn no", "book id", "book no",
                 "book number", "book code", "bookcode"}),
    ("book_id", {"sr no", "sl no", "s no", "serial no", "no", "id", "code"}),
    ("name", {"book title", "title of book", "book name", "title", "name", "book"}),
    ("author", {"author name", "authors", "author", "writer", "author editor"}),
    ("publisher", {"publisher name", "published by", "publisher", "pub"}),
    ("edition", {"edition no", "edition", "ed", "version"}),
    ("isbn", {"isbn 13", "isbn 10", "isbn no", "isbn number", "isbn", "issn"}),
    ("category", {"subject name", "category", "subject", "subjects", "class"}),
    ("department", {"department", "dept", "dept name", "division"}),
    ("quantity", {"no of copies", "number of copies", "total copies",
                  "quantity", "qty", "copies", "copy"}),
)

# Labeled fields recognised inside free-text lines
_LABELED = re.compile(
    r"(?i)\b(author name|isbn number|isbn no|publisher|published by|edition"
    r"|isbn|author|subject|category|department|dept|no of copies|quantity"
    r"|qty|copies|pub)\b\s*[:\-]\s*([^;|]+)"
)

_LABEL_FIELD = {
    "author name": "author", "author": "author",
    "publisher": "publisher", "published by": "publisher", "pub": "publisher",
    "edition": "edition",
    "isbn": "isbn", "isbn no": "isbn", "isbn number": "isbn",
    "subject": "category", "category": "category",
    "department": "department", "dept": "department",
    "quantity": "quantity", "qty": "quantity", "copies": "quantity",
    "no of copies": "quantity",
}

# A standalone accession token: 3-20 chars, contains a letter AND a digit
# (so year-like titles such as "1984" are never mistaken for one).
_ACCESSION_TOKEN = re.compile(r"^[A-Za-z0-9\-/]{3,20}$")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _clean(value):
    """Normalise one extracted cell/line into a single trimmed string."""
    if value is None:
        return ""
    text = str(value).replace("\u00a0", " ")
    text = re.sub(r"\s+", " ", text)
    return text.strip().strip("|").strip()


def _norm_header(cell):
    """Normalise a header cell: 'Acc. No.:' -> 'acc no'."""
    text = _clean(cell).lower().rstrip(":").strip()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return text.strip()


def _looks_like_accession(token):
    """True for tokens like ACC-001 / A123 / 10023 - never for '1984'."""
    if not _ACCESSION_TOKEN.match(token):
        return False
    if not (re.search(r"\d", token) and re.search(r"[A-Za-z]", token)):
        return False
    if re.fullmatch(r"\d+(st|nd|rd|th)", token, re.IGNORECASE):
        return False
    return True


def _split_accession(text):
    """Split 'ACC-001 Some Title' into (accession, title) - or (None, text)."""
    parts = text.split(None, 1)
    if parts and _looks_like_accession(parts[0]):
        rest = parts[1].strip(" -\u2013\u2014.") if len(parts) > 1 else ""
        if rest:
            return parts[0], rest
        return parts[0], ""
    return None, text


def _is_isbn_like(text):
    """True when a segment looks like a bare ISBN (10-13 digits)."""
    if not re.fullmatch(r"[0-9Xx][0-9Xx\- ]{8,18}[0-9Xx]", text):
        return False
    digits = re.sub(r"[^0-9Xx]", "", text).upper()
    return len(digits) in (10, 13)


def normalize_quantity(value):
    """Return an int >= 1 for the quantity cell (default 1 when absent)."""
    match = re.search(r"\d+", str(value or ""))
    return max(1, int(match.group())) if match else 1


# ---------------------------------------------------------------------------
# Table extraction (pdfplumber)
# ---------------------------------------------------------------------------
def _map_header(row):
    """Map header cells to fields -> {column_index: field}."""
    best = {}                       # field -> (rank, column index)
    for idx, cell in enumerate(row):
        norm = _norm_header(cell)
        if not norm:
            continue
        for rank, (field, aliases) in enumerate(_HEADER_ALIASES):
            if norm in aliases:
                if field not in best or rank < best[field][0]:
                    best[field] = (rank, idx)
                break
    return {idx: field for field, (rank, idx) in best.items()}


def _records_from_table(table, page_no):
    """Turn one pdfplumber table into records (empty if no usable header)."""
    records = []
    if not table:
        return records

    header_idx, col_map = None, None
    for r_idx, row in enumerate(table):
        mapping = _map_header(row)
        if len(mapping) >= 2 and "name" in mapping.values():
            header_idx, col_map = r_idx, mapping
            break
    if col_map is None:
        return records                      # no recognisable header row

    header_norm = [_norm_header(c) for c in table[header_idx]]

    for row in table[header_idx + 1:]:
        if not row:
            continue
        if [_norm_header(c) for c in row] == header_norm:
            continue                        # repeated header on a new page
        rec = {f: "" for f in FIELDS}
        rec["page"] = page_no
        for col, field in col_map.items():
            if col < len(row):
                rec[field] = _clean(row[col])
        if not rec["name"] and not rec["book_id"]:
            continue                        # unrecognisable fragment
        records.append(rec)
    return records


# ---------------------------------------------------------------------------
# Free-text extraction (pdfplumber text / PyMuPDF fallback)
# ---------------------------------------------------------------------------
def _absorb_title(rec, text):
    """Give an unlabelled segment to the accession and/or the title."""
    if not text:
        return
    if not rec["book_id"]:
        token, rest = _split_accession(text)
        if token:
            rec["book_id"] = token
            text = rest
            if not text:
                return
    if not rec["name"]:
        rec["name"] = text


def _parse_line(line, page_no):
    """Parse one free-text line into a record (or None)."""
    rec = {f: "" for f in FIELDS}
    rec["page"] = page_no

    segments = [s.strip() for s in re.split(r"[;|]", line) if s.strip()]
    unlabeled = []

    for seg in segments:
        if not rec["isbn"] and _is_isbn_like(seg):
            rec["isbn"] = seg
            continue
        match = _LABELED.search(seg)
        if match:
            field = _LABEL_FIELD[match.group(1).lower()]
            if not rec[field]:
                rec[field] = _clean(match.group(2))
            prefix = _clean(seg[:match.start()])
            if prefix:
                _absorb_title(rec, prefix)
            continue
        unlabeled.append(seg)

    # First unlabelled segment(s): accession + title
    idx = 0
    while idx < len(unlabeled) and not rec["name"]:
        _absorb_title(rec, unlabeled[idx])
        idx += 1
    # One more unlabelled segment can be the author
    if idx < len(unlabeled) and not rec["author"] and len(unlabeled[idx]) <= 100:
        rec["author"] = unlabeled[idx]

    # Bare ISBN inside the line
    if not rec["isbn"]:
        match = re.search(
            r"(?i)\bisbn\b\s*[:\-]?\s*([0-9X][0-9X\- ]{8,16}[0-9X])", line
        )
        if match:
            rec["isbn"] = _clean(match.group(1))
        else:
            match = re.search(r"\b97[89][\- ]?\d[\d\- ]{10,14}\d\b", line)
            if match:
                rec["isbn"] = _clean(match.group())

    # "(2 copies)" style quantity
    if not rec["quantity"]:
        match = re.search(r"\((\d+)\s+copies?\)", line, re.IGNORECASE)
        if match:
            rec["quantity"] = match.group(1)

    if rec["name"] or rec["book_id"]:
        return rec
    return None


def _records_from_text(text, page_no):
    """Parse a whole page of free text into records."""
    records = []
    if not text:
        return records
    header_words = ("accession", "title", "author", "publisher", "isbn",
                    "quantity", "qty", "subject", "book id")
    for raw in text.splitlines():
        line = _clean(raw)
        if not line or len(line) < 5:
            continue
        if re.match(r"(?i)^page\s+\d+", line):
            continue                                    # page footer
        low = line.lower()
        if (sum(1 for w in header_words if w in low) >= 3
                and not _LABELED.search(line)):
            continue                                    # column header line
        rec = _parse_line(line, page_no)
        if rec:
            records.append(rec)
    return records


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------
def extract_records(data):
    """
    Extract book records from PDF bytes.

    Returns (records, warnings). Raises PdfReadError when the file
    cannot be read as a PDF at all.
    """
    if not data:
        raise PdfReadError("The uploaded PDF file is empty.")

    warnings = []
    records = []

    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            if not pdf.pages:
                raise PdfReadError("The PDF has no pages.")
            for page_no, page in enumerate(pdf.pages, start=1):
                page_records = []
                try:
                    tables = page.extract_tables() or []
                except Exception:
                    tables = []
                for table in tables:
                    page_records.extend(_records_from_table(table, page_no))
                if not page_records:
                    # No table on this page - fall back to its text
                    try:
                        text = page.extract_text() or ""
                    except Exception:
                        text = ""
                    page_records = _records_from_text(text, page_no)
                records.extend(page_records)
    except PdfReadError:
        raise
    except Exception as exc:
        raise PdfReadError(f"Could not read the PDF file ({exc}).")

    if not records:
        # Fallback engine: PyMuPDF
        try:
            try:
                import pymupdf as fitz
            except ImportError:
                import fitz
            with fitz.open(stream=data, filetype="pdf") as doc:
                for page_no, page in enumerate(doc, start=1):
                    records.extend(_records_from_text(page.get_text(), page_no))
            if records:
                warnings.append(
                    "pdfplumber found no tables; records were extracted "
                    "with the PyMuPDF text engine."
                )
        except Exception:
            pass

    if not records:
        warnings.append(
            "No book records could be located in this PDF. Make sure the "
            "inventory contains a table or a line-per-book listing."
        )
    return records, warnings


# ---------------------------------------------------------------------------
# Preview annotation (missing fields + duplicate detection)
# ---------------------------------------------------------------------------
def annotate(records, existing_ids, existing_isbns):
    """
    Flag every record for the preview:

    * missing_required / missing_optional - fields the PDF did not provide
    * dup_book_id / dup_isbn - against the database AND within this file
    * status: "ok" | "duplicate" | "invalid"

    `existing_ids` is a set of book_ids already in the database,
    `existing_isbns` a lowercase set of non-empty ISBNs already stored.
    """
    seen_ids, seen_isbns = set(), set()

    for rec in records:
        missing_required = [f for f in REQUIRED_FIELDS
                            if not str(rec.get(f, "")).strip()]
        missing_optional = [f for f in FIELDS
                            if f not in REQUIRED_FIELDS
                            and not str(rec.get(f, "")).strip()]
        rec["missing_required"] = missing_required
        rec["missing_optional"] = missing_optional
        rec["missing_optional_labels"] = [FIELD_LABELS[f]
                                          for f in missing_optional]

        bid = str(rec.get("book_id", "")).strip()
        isbn_l = str(rec.get("isbn", "")).strip().lower()

        rec["dup_book_id"] = bool(bid) and (
            bid in existing_ids or bid in seen_ids
        )
        rec["dup_isbn"] = bool(isbn_l) and (
            isbn_l in existing_isbns or isbn_l in seen_isbns
        )
        if bid:
            seen_ids.add(bid)
        if isbn_l:
            seen_isbns.add(isbn_l)

        if missing_required:
            rec["status"] = "invalid"
            rec["status_detail"] = "Missing " + ", ".join(
                FIELD_LABELS[f] for f in missing_required
            )
        elif rec["dup_book_id"] or rec["dup_isbn"]:
            parts = []
            if rec["dup_book_id"]:
                parts.append("Book ID")
            if rec["dup_isbn"]:
                parts.append("ISBN")
            rec["status"] = "duplicate"
            rec["status_detail"] = "Duplicate " + " and ".join(parts)
        else:
            rec["status"] = "ok"
            rec["status_detail"] = ""

    return records
