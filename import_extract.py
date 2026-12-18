"""
AUTOLIB - Universal Student & Book Import (file readers).

Reads an uploaded file into a neutral table of source columns + text rows.
Nothing here writes to MongoDB or calls automation code.

Supported readers (all real parsers - never "CSV renamed"):
    .xlsx  openpyxl        (all worksheets, cached cell values)
    .xls   xlrd            (legacy BIFF workbooks, all sheets)
    .csv   csv             (delimiter/encoding detection)
    .json  json            (array of objects, or an object with a records array)
    .docx  python-docx     (tables, or labelled paragraphs as fallback)
    .pdf   pdfplumber      (tables + labelled text; PyMuPDF text fallback;
                            scanned image-only PDFs are detected and refused
                            with a clear message because no OCR engine is
                            installed)

The neutral table is then mapped to AUTOLIB fields by smart_import.py.
"""

import csv
import io
import json
import os
import re
import zipfile
from datetime import date, datetime

from smart_import import (
    SECTION_CFG,
    SECTION_KEYS,
    _AMBIG_LOOKUP,
    _EXACT_LOOKUP,
    _IDENTITY_FIELDS,
    field_label,
    header_candidate_fields,
    norm_header,
)

SUPPORTED_EXTENSIONS = (".xlsx", ".xls", ".csv", ".pdf", ".docx", ".json")
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_ROWS = 2000

FILE_TYPE_LABELS = {
    "xlsx": "Excel workbook (.xlsx)",
    "xls": "Excel workbook (.xls)",
    "csv": "CSV file",
    "pdf": "PDF document",
    "docx": "Word document (.docx)",
    "json": "JSON file",
}


class ImportFileError(Exception):
    """Raised when an uploaded file cannot be read or yields no records."""


# ===========================================================================
# Small text helpers
# ===========================================================================
def _clean_inline(value):
    if value is None:
        return ""
    text = str(value).replace("\u00a0", " ").replace("\u200b", "")
    return re.sub(r"\s+", " ", text).strip()


def _cell_to_text(value):
    """Convert a spreadsheet / JSON cell value to a clean single-line string."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime):
        if value.hour == 0 and value.minute == 0 and value.second == 0:
            return value.date().isoformat()
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return ""
        if value.is_integer():
            return str(int(value))
        return ("%.10f" % value).rstrip("0").rstrip(".")
    return _clean_inline(value)


# ===========================================================================
# Neutral table builder (merges several sheets / tables / JSON records)
# ===========================================================================
class _TableBuilder:
    def __init__(self):
        self.columns = []      # [{"key": "c0", "label": "Roll No"}, ...]
        self.rows = []         # [{"c0": "value", ...}, ...]
        self._by_norm = {}     # normalised label -> column key
        self._labels = set()   # normalised labels already used

    def _new_column(self, label):
        label = _clean_inline(label) or f"Column {len(self.columns) + 1}"
        norm = norm_header(label)
        if norm and norm in self._labels:
            base = label
            suffix = 2
            while norm_header(f"{base} ({suffix})") in self._labels:
                suffix += 1
            label = f"{base} ({suffix})"
            norm = norm_header(label)
        key = f"c{len(self.columns)}"
        self.columns.append({"key": key, "label": label})
        if norm:
            self._labels.add(norm)
        return key

    def add_table(self, headers, data_rows):
        """Add one tabular block (header labels + list of cell lists)."""
        headers = [_clean_inline(h) for h in (headers or [])]
        data_rows = [list(r) for r in (data_rows or [])]
        width = max([len(headers)] + [len(r) for r in data_rows]) \
            if data_rows else len(headers)
        if width == 0:
            return 0
        headers = headers + [""] * (width - len(headers))

        local_keys = []
        local_norms = set()
        for idx in range(width):
            label = headers[idx]
            has_data = any(idx < len(r) and _clean_inline(r[idx])
                           for r in data_rows)
            if not label and not has_data:
                continue
            if not label:
                label = f"Column {idx + 1}"
            norm = norm_header(label)
            if norm and norm in self._by_norm and norm not in local_norms:
                key = self._by_norm[norm]
            else:
                key = self._new_column(label)
                if norm:
                    self._by_norm.setdefault(norm, key)
            if norm:
                local_norms.add(norm)
            local_keys.append((idx, key))

        added = 0
        for raw in data_rows:
            cells = [_clean_inline(c) for c in raw]
            if not any(cells):
                continue
            row = {}
            for idx, key in local_keys:
                row[key] = cells[idx] if idx < len(cells) else ""
            if any(row.values()):
                self.rows.append(row)
                added += 1
        return added


def _same_as_header(cells, headers):
    a = [norm_header(c) for c in cells if norm_header(c)]
    b = [norm_header(c) for c in headers if norm_header(c)]
    return bool(a) and a == b


_FOOTER_WORDS = {"total", "totals", "grand total", "sub total", "subtotal"}


def _add_grid(builder, grid, section, source_name, warnings):
    """
    Find the header row of a rectangular grid, skip repeated headers and
    footer totals, and add the data rows to the builder.
    Returns the number of data rows added.
    """
    rows = [[_clean_inline(c) for c in (row or [])] for row in (grid or [])]
    width = 0
    for cells in rows:
        last = 0
        for idx, cell in enumerate(cells):
            if cell:
                last = idx + 1
        width = max(width, last)
    if width == 0:
        return 0
    rows = [cells[:width] + [""] * (width - len(cells[:width]))
            for cells in rows]
    rows = [cells for cells in rows if any(cells)]
    if not rows:
        return 0

    header_idx = None
    # Preferred: a row with at least two recognised column headers.
    for idx, cells in enumerate(rows[:12]):
        nonempty = [c for c in cells if c]
        if len(nonempty) < 2:
            continue
        mapped = sum(1 for c in nonempty if header_candidate_fields(section, c))
        if mapped >= 2:
            header_idx = idx
            break
    # Fallback 1: a row with at least one recognised header (1-col tables).
    if header_idx is None:
        for idx, cells in enumerate(rows[:12]):
            nonempty = [c for c in cells if c]
            if nonempty and any(header_candidate_fields(section, c)
                                for c in nonempty):
                header_idx = idx
                break
    # Fallback 2: first row with two or more cells.
    if header_idx is None:
        for idx, cells in enumerate(rows[:12]):
            if sum(1 for c in cells if c) >= 2:
                header_idx = idx
                break
    # Fallback 3: first non-empty row.
    if header_idx is None:
        header_idx = 0

    headers = rows[header_idx]
    data = []
    for cells in rows[header_idx + 1:]:
        if not any(cells):
            continue
        if _same_as_header(cells, headers):
            continue                        # repeated header (e.g. new page)
        nonempty = [c for c in cells if c]
        first = nonempty[0].lower() if nonempty else ""
        if first in _FOOTER_WORDS and len(nonempty) <= 3 and not any(
                header_candidate_fields(section, c) for c in nonempty[1:]):
            continue                        # "Total" footer line
        data.append(cells)

    added = builder.add_table(headers, data)
    if not added:
        warnings.append(
            f"No data rows were found under the header in {source_name}.")
    return added


# ===========================================================================
# Labelled-line reader (Word paragraphs / PDF text lines)
# ===========================================================================
_LABEL_VALUE = re.compile(
    r"^([A-Za-z][A-Za-z0-9 ./&()_'\-]{0,40}?)\s*(?::|=|\s[\-\u2013\u2014]\s)\s*(.+)$"
)
_NUMBERING = re.compile(
    r"^\s*(?:\d+[.)]|[-*\u2022\u25cf\u25aa\u2023])\s+"
)


def _line_as_pairs(line):
    """Split one line into (label, value) pairs - only when unambiguous."""
    for sep in ("\t", "|", ";"):
        if sep in line:
            parts = [_clean_inline(p) for p in line.split(sep)]
            parts = [p for p in parts if p]
            pairs = []
            for part in parts:
                m = _LABEL_VALUE.match(part)
                if not m:
                    pairs = []
                    break
                pairs.append((_clean_inline(m.group(1)),
                              _clean_inline(m.group(2))))
            if pairs:
                return pairs
    if "," in line:
        parts = [_clean_inline(p) for p in line.split(",")]
        nonempty = [p for p in parts if p]
        if len(nonempty) >= 2 and all(_LABEL_VALUE.match(p)
                                      for p in nonempty):
            return [(_clean_inline(_LABEL_VALUE.match(p).group(1)),
                     _clean_inline(_LABEL_VALUE.match(p).group(2)))
                    for p in nonempty]
    m = _LABEL_VALUE.match(line)
    if m:
        return [(_clean_inline(m.group(1)), _clean_inline(m.group(2)))]
    return []


def _parse_labelled_lines(section, lines):
    """Group 'Label: value' lines into records. Returns (headers, row dicts)."""
    headers, seen = [], set()
    canonical = {}
    rows = []
    current = {}

    def flush():
        nonlocal current
        if current:
            rows.append(current)
            current = {}

    for raw_line in lines or []:
        line = _clean_inline(raw_line)
        if not line:
            flush()
            continue
        line = _clean_inline(_NUMBERING.sub("", line))
        if not line:
            continue
        pairs = _line_as_pairs(line)
        if not pairs:
            continue
        for raw_label, value in pairs:
            raw_label = _clean_inline(raw_label).strip(":").strip()
            value = _clean_inline(value)
            if not raw_label or not value:
                continue
            norm = norm_header(raw_label)
            if not norm:
                continue
            if norm not in canonical:
                canonical[norm] = raw_label
            key = canonical[norm]
            # A repeated label means the next record has started (blank lines
            # between records also flush).  Distinct labels such as Roll No +
            # Name always belong to the same record.
            if key in current:
                flush()
            if key not in seen:
                seen.add(key)
                headers.append(key)
            current[key] = value
    flush()
    return headers, rows


# ===========================================================================
# Format detection
# ===========================================================================
def _detect_format(filename, data):
    ext = os.path.splitext(filename or "")[1].lower()
    if ext in SUPPORTED_EXTENSIONS:
        return ext[1:]
    if ext:
        # An explicit unsupported extension (e.g. .txt, .doc, .xlsm) is always
        # refused with a clear message - never guessed from its content.
        raise ImportFileError(
            f"Unsupported file type '{ext}'. Supported formats: Excel "
            f"(.xlsx, .xls), CSV (.csv), PDF (.pdf), Word (.docx) and JSON "
            f"(.json).")
    # No extension at all: recognise the format from its content.
        return "pdf"
    if data[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                names = archive.namelist()
        except Exception:
            names = []
        if any(n.startswith("xl/") for n in names):
            return "xlsx"
        if any(n.startswith("word/") for n in names):
            return "docx"
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return "xls"
    sample = data[:4096]
    if b"\x00" not in sample:
        try:
            text = sample.decode("utf-8-sig")
        except Exception:
            text = None
        if text:
            stripped = text.lstrip()
            if stripped.startswith("{") or stripped.startswith("["):
                return "json"
            if any(ch in stripped for ch in (",", ";", "\t", "|")):
                return "csv"
    label = ext if ext else "unknown"
    raise ImportFileError(
        f"Unsupported file type '{label}'. Supported formats: Excel "
        f"(.xlsx, .xls), CSV (.csv), PDF (.pdf), Word (.docx) and JSON "
        f"(.json).")


# ===========================================================================
# Excel (.xlsx)
# ===========================================================================
def _extract_xlsx(section, data):
    try:
        from openpyxl import load_workbook
    except Exception as exc:                      # pragma: no cover
        raise ImportFileError("Excel support (.xlsx) is not installed on "
                              "this server.") from exc
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True,
                                 data_only=True)
    except Exception as exc:
        raise ImportFileError(
            "The Excel file could not be read. Please make sure it is a valid "
            ".xlsx workbook (for the older .xls format use a .xls "
            "extension).") from exc
    builder = _TableBuilder()
    warnings = []
    try:
        for ws in workbook.worksheets:
            grid = []
            too_many = False
            for index, row in enumerate(ws.iter_rows(values_only=True)):
                if index > MAX_ROWS + 250:
                    too_many = True
                    break
                grid.append([_cell_to_text(v) for v in row])
            if too_many:
                raise ImportFileError(
                    f"The workbook has more than {MAX_ROWS} records. Please "
                    f"split it into smaller files (maximum {MAX_ROWS} records "
                    f"per import).")
            if not grid:
                continue
            _add_grid(builder, grid, section, f"worksheet '{ws.title}'",
                      warnings)
    finally:
        try:
            workbook.close()
        except Exception:
            pass
    return builder, warnings


# ===========================================================================
# Excel (.xls - legacy BIFF, via xlrd)
# ===========================================================================
def _extract_xls(section, data):
    try:
        import xlrd
    except Exception as exc:                      # pragma: no cover
        raise ImportFileError(
            "Legacy .xls support is not installed on this server. Please "
            "re-save the file as .xlsx or .csv and upload it again.") from exc
    try:
        book = xlrd.open_workbook(file_contents=data)
    except Exception as exc:
        raise ImportFileError(
            "The Excel file could not be read. Please make sure it is a valid "
            "legacy .xls workbook (if the file is actually .xlsx, use the "
            ".xlsx extension).") from exc
    builder = _TableBuilder()
    warnings = []
    for sheet in book.sheets():
        if sheet.nrows > MAX_ROWS + 300:
            raise ImportFileError(
                f"The workbook has more than {MAX_ROWS} records. Please split "
                f"it into smaller files (maximum {MAX_ROWS} records per "
                f"import).")
        grid = []
        for r in range(sheet.nrows):
            row = []
            for c in range(sheet.ncols):
                cell = sheet.cell(r, c)
                ctype = cell.ctype
                if ctype == xlrd.XL_CELL_DATE:
                    try:
                        text = _cell_to_text(
                            xlrd.xldate_as_datetime(cell.value, book.datemode))
                    except Exception:
                        text = _cell_to_text(cell.value)
                elif ctype == xlrd.XL_CELL_BOOLEAN:
                    text = "TRUE" if cell.value else "FALSE"
                elif ctype in (xlrd.XL_CELL_ERROR, xlrd.XL_CELL_EMPTY,
                               xlrd.XL_CELL_BLANK):
                    text = ""
                else:
                    text = _cell_to_text(cell.value)
                row.append(text)
            grid.append(row)
        _add_grid(builder, grid, section, f"sheet '{sheet.name}'", warnings)
    return builder, warnings


# ===========================================================================
# CSV
# ===========================================================================
def _decode_text(data):
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    raise ImportFileError("The text encoding of the file is not supported. "
                          "Please save it as UTF-8 and upload it again.")


def _extract_csv(section, data):
    if b"\x00" in data[:8192]:
        raise ImportFileError(
            "This file looks like binary data, not a CSV text file. Please "
            "upload a .xlsx, .xls, .csv, .pdf, .docx or .json file.")
    text = _decode_text(data).lstrip("\ufeff")
    if not text.strip():
        raise ImportFileError("The CSV file is empty.")
    first_line = next((line for line in text.splitlines() if line.strip()), "")
    counts = {d: first_line.count(d) for d in (",", ";", "\t", "|")}
    best = max(counts, key=lambda d: counts[d])
    delimiter = best if counts[best] > 0 else ","
    try:
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
        grid = [[_cell_to_text(cell) for cell in row] for row in reader]
    except csv.Error as exc:
        raise ImportFileError(f"The CSV file could not be parsed: {exc}") \
            from exc
    builder = _TableBuilder()
    warnings = []
    _add_grid(builder, grid, section, "CSV file", warnings)
    return builder, warnings


# ===========================================================================
# JSON
# ===========================================================================
def _json_records(section, obj):
    if isinstance(obj, list):
        records = obj
    elif isinstance(obj, dict):
        records = None
        preferred = (section, "records", "data", "items", "rows", "students",
                     "books", "list")
        for key in preferred:
            value = obj.get(key)
            if isinstance(value, list) and value and all(
                    isinstance(x, dict) for x in value):
                records = value
                break
        if records is None:
            lists = [v for v in obj.values()
                     if isinstance(v, list) and v
                     and all(isinstance(x, dict) for x in v)]
            if len(lists) == 1:
                records = lists[0]
        if records is None:
            if not obj:
                raise ImportFileError("The JSON file is empty - no records "
                                      "were found.")
            if all(not isinstance(v, (dict, list)) for v in obj.values()):
                records = [obj]              # a single record object
            else:
                raise ImportFileError(
                    "The JSON file does not contain a list of records. Use an "
                    "array of objects, for example [{\"student_id\": \"...\", "
                    "\"name\": \"...\"}], or an object with a 'records' / "
                    f"'{section}' array.")
    else:
        raise ImportFileError(
            "The JSON file must contain an array of records or an object "
            "with a records array.")
    if not records:
        raise ImportFileError("The JSON file contains no records.")
    return records


def _flatten_json_record(item, prefix=""):
    out = {}
    for key, value in item.items():
        label = f"{prefix} {key}".strip() if prefix else str(key).strip()
        if not label:
            label = "field"
        if isinstance(value, dict):
            out.update(_flatten_json_record(value, label))
        elif isinstance(value, list):
            if value and all(isinstance(x, dict) for x in value):
                out[label] = "; ".join(
                    json.dumps(x, ensure_ascii=False) for x in value)
            else:
                out[label] = ", ".join(
                    _cell_to_text(x) for x in value if x is not None)
        else:
            out[label] = _cell_to_text(value)
    return out


def _extract_json(section, data):
    text = _decode_text(data).lstrip("\ufeff")
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ImportFileError(
            f"The file is not valid JSON (line {exc.lineno}, column "
            f"{exc.colno}): {exc.msg}.") from exc
    raw_records = _json_records(section, obj)
    if len(raw_records) > MAX_ROWS:
        raise ImportFileError(
            f"The JSON file contains {len(raw_records)} records; the importer "
            f"accepts up to {MAX_ROWS} records at a time. Please split it into "
            f"smaller files.")
    headers, seen = [], set()
    flat_rows = []
    for index, item in enumerate(raw_records):
        if not isinstance(item, dict):
            raise ImportFileError(
                f"JSON record {index + 1} is not an object of field/value "
                f"pairs. The importer expects an array of objects, for "
                f"example [{{\"student_id\": \"...\", \"name\": \"...\"}}].")
        flat = _flatten_json_record(item)
        for key in flat:
            if key not in seen:
                seen.add(key)
                headers.append(key)
        flat_rows.append(flat)
    if not headers:
        raise ImportFileError("The JSON records contain no fields.")
    builder = _TableBuilder()
    builder.add_table(headers, [[flat.get(h, "") for h in headers]
                                for flat in flat_rows])
    return builder, []


# ===========================================================================
# Word (.docx)
# ===========================================================================
def _extract_docx(section, data):
    try:
        from docx import Document
        document = Document(io.BytesIO(data))
    except Exception as exc:
        raise ImportFileError(
            "The Word document could not be read. Please make sure it is a "
            "valid .docx file (the older .doc format is not supported - save "
            "it as .docx and upload it again).") from exc
    builder = _TableBuilder()
    warnings = []
    for index, table in enumerate(document.tables):
        grid = []
        for row in table.rows:
            grid.append([_cell_to_text(cell.text) for cell in row.cells])
        _add_grid(builder, grid, section, f"table {index + 1}", warnings)
    if builder.rows:
        paragraphs = [_clean_inline(p.text) for p in document.paragraphs]
        if any(paragraphs):
            warnings.append(
                "Only the tables in the Word document were imported; text "
                "outside the tables was not used.")
        return builder, warnings
    # No tabular records: try labelled paragraphs ("Name: ...").
    lines = [_clean_inline(p.text) for p in document.paragraphs]
    headers, rows = _parse_labelled_lines(section, lines)
    if rows:
        fallback = _TableBuilder()
        fallback.add_table(headers, [[r.get(h, "") for h in headers]
                                     for r in rows])
        return fallback, [
            "No table was found in the Word document; records were read from "
            "labelled lines (for example 'Name: ...'). Please check the "
            "preview carefully."
        ]
    detail = f" ({warnings[0]})" if warnings else ""
    raise ImportFileError(
        "No readable table or labelled lines (for example 'Name: ...', "
        f"'Roll No: ...') were found in the Word document{detail}.")


# ===========================================================================
# PDF (text-based; scanned PDFs are detected and refused clearly)
# ===========================================================================
def _pdf_password_protected(data):
    """True/False when PyMuPDF can inspect the PDF, None when it cannot."""
    try:
        import fitz
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception:
        return None
    try:
        return bool(getattr(doc, "needs_pass", False))
    except Exception:
        return None
    finally:
        try:
            doc.close()
        except Exception:
            pass


def _pdf_text_via_fitz(data):
    try:
        import fitz
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception:
        return None
    try:
        if getattr(doc, "needs_pass", False):
            return None
        return "\n".join((page.get_text("text") or "") for page in doc)
    except Exception:
        return None
    finally:
        try:
            doc.close()
        except Exception:
            pass


def _extract_pdf(section, data):
    if b"%PDF" not in data[:1024]:
        raise ImportFileError("This file is not a valid PDF document.")
    if _pdf_password_protected(data):
        raise ImportFileError(
            "This PDF is password-protected. Please remove the password, save "
            "it again and upload it.")
    try:
        import pdfplumber
    except Exception as exc:                      # pragma: no cover
        raise ImportFileError("PDF support is not installed on this server.") \
            from exc
    builder = _TableBuilder()
    warnings = []
    texts = []
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            if not pdf.pages:
                raise ImportFileError("The PDF has no pages - nothing can be "
                                      "imported.")
            for page_no, page in enumerate(pdf.pages, start=1):
                try:
                    page_text = page.extract_text() or ""
                except Exception:
                    page_text = ""
                texts.append(page_text)
                try:
                    tables = page.extract_tables() or []
                except Exception:
                    tables = []
                for t_index, table in enumerate(tables):
                    grid = []
                    for row in table or []:
                        if row is None:
                            continue
                        grid.append([_cell_to_text(c) for c in row])
                    _add_grid(builder, grid, section,
                              f"page {page_no} (table {t_index + 1})",
                              warnings)
    except ImportFileError:
        raise
    except Exception as exc:
        text = _pdf_text_via_fitz(data)
        if text is None:
            raise ImportFileError(
                "The PDF could not be read. It may be damaged or "
                "password-protected, so nothing was imported.") from exc
        texts = [text]
        builder = _TableBuilder()
        warnings = []

    if builder.rows:
        return builder, warnings

    # No table rows: try labelled text lines ("Name: ...").
    all_lines = []
    for chunk in texts:
        all_lines.extend(chunk.splitlines())
    headers, rows = _parse_labelled_lines(section, all_lines)
    if rows:
        fallback = _TableBuilder()
        fallback.add_table(headers, [[r.get(h, "") for h in headers]
                                     for r in rows])
        return fallback, [
            "No table grid was detected in the PDF; records were read from "
            "labelled text lines. Please check the preview carefully."
        ]

    text_length = len(re.sub(r"\s+", "", "".join(texts)))
    if text_length < 30:
        raise ImportFileError(
            "This PDF has no readable text layer - it appears to be a "
            "scanned/image-only PDF. OCR is not installed on this server, so "
            "scanned PDFs cannot be imported. Please upload a text-based PDF, "
            "or convert the data to Excel, CSV, Word or JSON.")
    raise ImportFileError(
        "No importable records could be found in the PDF text. The PDF should "
        "contain a table with column headers, or labelled lines such as "
        "'Name: ...' and 'Roll No: ...'. If this is a scanned PDF without a "
        "text layer, OCR is not installed and it cannot be imported.")


# ===========================================================================
# Public entry point
# ===========================================================================
_READERS = {
    "xlsx": _extract_xlsx,
    "xls": _extract_xls,
    "csv": _extract_csv,
    "json": _extract_json,
    "docx": _extract_docx,
    "pdf": _extract_pdf,
}


def extract(section, filename, data):
    """
    Read an uploaded file into a neutral table.

    Returns {"file_type", "columns", "rows", "warnings"}; raises
    ImportFileError with a clear, librarian-friendly message otherwise.
    """
    if section not in SECTION_KEYS:
        raise ValueError(f"unknown import section: {section}")
    filename = os.path.basename(filename or "").strip()
    if not data:
        raise ImportFileError("The uploaded file is empty.")
    if len(data) > MAX_FILE_BYTES:
        raise ImportFileError(
            f"The file is too large ({len(data) / (1024 * 1024):.1f} MB). The "
            f"maximum size is {MAX_FILE_BYTES // (1024 * 1024)} MB.")
    file_type = _detect_format(filename, data)
    builder, warnings = _READERS[file_type](section, data)
    if not builder.rows:
        if warnings:
            detail = " ".join(warnings[:3])
            raise ImportFileError(
                f"No records could be extracted from the file. {detail}")
        raise ImportFileError(
            "No records were found in the file. Make sure it has a header row "
            "followed by at least one data row.")
    if len(builder.rows) > MAX_ROWS:
        raise ImportFileError(
            f"The file contains more than {MAX_ROWS} records. The importer "
            f"accepts up to {MAX_ROWS} records at a time - please split the "
            f"file into smaller batches.")
    return {
        "file_type": file_type,
        "columns": builder.columns,
        "rows": builder.rows,
        "warnings": list(warnings),
    }
