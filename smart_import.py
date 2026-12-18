"""
AUTOLIB - Universal Student & Book Import (mapping, validation, duplicates).

This module never writes to MongoDB and never calls any automation/webhook
code.  It turns a neutral extracted table (source columns + text rows) into
validated AUTOLIB records for the mandatory preview and the final import:

    auto_detect_mapping()  source columns -> AUTOLIB fields (aliases + fuzzy)
    analyze_mapping()      which mappings are exact / must be confirmed
    apply_manual_mapping() validates the mapping the librarian submitted
    apply_mapping()        source table -> canonical field records
    evaluate_rows()        validation + duplicate detection (preview/confirm)
    fetch_existing()       duplicate lookup sets read from the live database
    build_doc()            existing-schema Mongo document for a valid row

Missing information is reported as missing - it is never invented.  The few
schema defaults the existing app already uses (book category "Other",
condition "Good", quantity 1, available copies = quantity) are filled in the
editable preview so the librarian sees and can change them before importing.
"""

import difflib
import re

from MAIN import (
    BOOK_CATEGORIES,
    BOOK_CONDITIONS,
    DEPARTMENTS,
    SECTIONS,
    YEARS,
)

# ===========================================================================
# Section configuration
# ===========================================================================
STUDENT_FIELDS = (
    "student_id", "name", "email", "phone", "department", "year", "section",
)
BOOK_FIELDS = (
    "book_id", "name", "author", "isbn", "publisher", "edition",
    "publication_year", "category", "department", "quantity",
    "available_copies", "condition", "description",
)

SECTION_CFG = {
    "students": {
        "key": "students",
        "fields": STUDENT_FIELDS,
        "required": ("student_id", "name"),
        "title": "Import Students",
        "subtitle": "Import student records from Excel, CSV, PDF, Word or JSON",
        "file_label": "Student file",
        "page_endpoint": "students",
        "section_noun": "students",
        "record_word": "student",
        "datalists": {
            "department": "import-department-list",
            "year": "import-year-list",
            "section": "import-section-list",
        },
        "labels": {
            "student_id": "Student ID / Roll No",
            "name": "Student Name",
            "email": "Email Address",
            "phone": "Phone Number",
            "department": "Department",
            "year": "Year",
            "section": "Section",
        },
        "upload_hint": (
            "Supported formats: Excel, CSV, PDF, "
            "Word and JSON. A file may contain any number of "
            "records. Spreadsheets / CSV / Word tables / PDF tables need a "
            "header row; PDF and Word documents can also be read from labelled "
            "lines such as 'Name: ...' and 'Roll No: ...'. Text-based PDFs are not supported"
        ),
        "preview_note": (
            "Nothing is saved until you confirm. On confirmation the ticked "
            "valid rows are inserted into the existing students collection. "
            "Duplicate Student IDs or Email addresses (already in the library "
            "or repeated in this file) are skipped and reported - existing "
            "records are never overwritten. Student ID and Student Name are "
            "required. Department, Year and Section are checked against "
            "AUTOLIB's allowed values when present and are left blank when "
            "the file does not provide them (they are never invented)."
        ),
    },
    "books": {
        "key": "books",
        "fields": BOOK_FIELDS,
        "required": ("book_id", "name", "author"),
        "title": "Import Books",
        "subtitle": "Import book records from Excel, CSV, PDF, Word or JSON",
        "file_label": "Book file",
        "page_endpoint": "books",
        "section_noun": "books",
        "record_word": "book",
        "datalists": {
            "category": "import-category-list",
            "condition": "import-condition-list",
            "department": "import-department-list",
        },
        "labels": {
            "book_id": "Book ID / Accession No",
            "name": "Book Name / Title",
            "author": "Author Name",
            "isbn": "ISBN",
            "publisher": "Publisher",
            "edition": "Edition",
            "publication_year": "Publication Year",
            "category": "Category",
            "department": "Department",
            "quantity": "Quantity",
            "available_copies": "Available Copies",
            "condition": "Condition",
            "description": "Description",
        },
        "upload_hint": (
            "Supported formats: Excel (.xlsx, .xls), CSV (.csv), PDF (.pdf), "
            "Word (.docx) and JSON (.json). A file may contain any number of "
            "records. Spreadsheets / CSV / Word tables / PDF tables need a "
            "header row; PDF and Word documents can also be read from labelled "
            "lines such as 'Title: ...' and 'Author: ...'. Text-based PDFs are "
            "supported; scanned image-only PDFs cannot be read (no OCR engine "
            "is installed)."
        ),
        "preview_note": (
            "Nothing is saved until you confirm. On confirmation the ticked "
            "valid rows are inserted into the existing books collection. "
            "Duplicate Book IDs or ISBNs (already in the library or repeated "
            "in this file) are skipped and reported - existing records are "
            "never overwritten. Book ID, Book Name and Author are required. "
            "A missing Category defaults to 'Other' and a missing Condition to "
            "'Good' (the same defaults the existing PDF import uses; both are "
            "shown in the table and can be edited). Publisher, Edition, "
            "Publication Year and Department are stored inside the existing "
            "Description field because the books collection has no separate "
            "columns for them - exactly like the existing PDF import."
        ),
    },
}

SECTION_KEYS = ("students", "books")


def field_label(section, field):
    return SECTION_CFG[section]["labels"].get(field, field)


# ===========================================================================
# Header recognition: aliases
# ===========================================================================
_STUDENT_EXACT = {
    "student_id": {
        "student id", "studentid", "student code", "student no",
        "student number", "roll no", "roll number", "roll num", "rollno",
        "roll", "student roll no", "student roll number", "reg no",
        "reg number", "regd no", "regd number", "registration no",
        "registration number", "registration id", "register no",
        "register number", "enrollment no", "enrollment number",
        "enrolment no", "enrolment number", "enroll no", "enroll number",
        "admission no", "admission number", "admission id",
        "university roll no", "univ roll no", "ht no", "hall ticket no",
        "hall ticket number", "exam roll no", "roll code",
    },
    "name": {
        "student name", "name", "full name", "student full name",
        "name of student", "name of the student", "candidate name",
        "fullname", "student",
    },
    "email": {
        "email", "email address", "email id", "e mail", "e mail id",
        "e mail address", "mail", "mail id", "student email", "emailaddress",
        "emailid", "email addr",
    },
    "phone": {
        "phone", "phone number", "phone no", "phone num", "mobile",
        "mobile number", "mobile no", "mob no", "mob number", "contact",
        "contact number", "contact no", "cell", "cell number", "cell no",
        "tel", "telephone", "telephone number", "whatsapp",
        "whatsapp number", "ph no", "ph number",
    },
    "department": {
        "department", "dept", "dept name", "department name", "branch",
        "stream",
    },
    "year": {
        "year", "year of study", "current year", "study year",
        "year of studying", "academic year", "class year", "yr",
        "student year",
    },
    "section": {
        "section", "sec", "section name", "class section", "batch section",
        "batch section name", "sec name",
    },
}

_STUDENT_AMBIGUOUS = {
    "id": "student_id",
    "id no": "student_id",
    "number": "student_id",
}

_BOOK_EXACT = {
    "book_id": {
        "book id", "bookid", "book no", "book number", "book code",
        "accession no", "accession number", "accession", "accession code",
        "acc no", "acc number", "accn", "accn no", "acc code", "item id",
        "copy id", "barcode", "barcode no", "book accession no",
        "book accession number", "accession id",
    },
    "name": {
        "book title", "title", "book name", "name of book",
        "name of the book", "title of book", "title of the book", "book",
        "name", "publication title", "book title name",
    },
    "author": {
        "author", "author name", "authors", "writer", "written by",
        "authorname", "author editor", "book author", "writer name",
        "authored by",
    },
    "isbn": {
        "isbn", "isbn no", "isbn number", "isbn 10", "isbn 13", "isbn10",
        "isbn13", "issn", "isbn code",
    },
    "publisher": {
        "publisher", "publisher name", "published by", "pub", "press",
        "publishing house", "publication house", "publishers",
    },
    "edition": {
        "edition", "edition no", "edition number", "ed", "version",
    },
    "publication_year": {
        "publication year", "year of publication", "published year",
        "pub year", "publish year", "publication date", "published date",
        "date of publication", "pub date", "year published",
        "publishing year", "year",
    },
    "category": {
        "category", "subject", "genre", "book category", "category subject",
        "subject name", "classification", "class", "category name", "subjects",
    },
    "department": {
        "department", "dept", "dept name", "department name", "branch",
        "stream",
    },
    "quantity": {
        "quantity", "qty", "copies", "no of copies", "number of copies",
        "total copies", "total quantity", "stock", "no of books",
        "number of books", "book count", "count", "copies count",
        "stock quantity",
    },
    "available_copies": {
        "available copies", "available", "available quantity",
        "copies available", "available stock", "available count",
        "in stock", "availability", "available qty",
        "no of available copies", "available copy",
    },
    "condition": {
        "condition", "book condition", "condition of book", "item condition",
        "state", "quality", "physical condition",
    },
    "description": {
        "description", "desc", "remarks", "notes", "summary", "about",
        "details", "about the book", "note", "comment", "comments",
    },
}

_BOOK_AMBIGUOUS = {
    "sr no": "book_id", "s no": "book_id", "sl no": "book_id",
    "sno": "book_id", "serial no": "book_id", "serial number": "book_id",
    "no": "book_id", "#": "book_id", "id": "book_id",
}

_EXACT_ALIASES = {"students": _STUDENT_EXACT, "books": _BOOK_EXACT}
_AMBIGUOUS_ALIASES = {"students": _STUDENT_AMBIGUOUS, "books": _BOOK_AMBIGUOUS}

_IDENTITY_FIELDS = {
    "students": {"student_id", "name"},
    "books": {"book_id", "name", "author"},
}


def norm_header(value):
    """Normalise a column header: 'Roll No.' / 'rollNo' / 'roll_no' -> 'roll no'."""
    if value is None:
        return ""
    text = str(value).replace("\u00a0", " ").replace("&", " and ")
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _build_lookup(aliases):
    lookup = {}
    for field, names in aliases.items():
        for alias in names:
            key = norm_header(alias)
            if not key:
                continue
            if key in lookup and lookup[key] != field:
                raise ValueError(
                    f"alias '{alias}' maps to both {lookup[key]} and {field}")
            lookup[key] = field
    return lookup


_EXACT_LOOKUP = {sec: _build_lookup(_EXACT_ALIASES[sec])
                 for sec in SECTION_KEYS}
# Ambiguous aliases are already keyed by header text (many headers can map to
# the same field), so build this lookup directly instead of inverting them.
_AMBIG_LOOKUP = {
    sec: {norm_header(alias): field
          for alias, field in _AMBIGUOUS_ALIASES[sec].items()
          if norm_header(alias)}
    for sec in SECTION_KEYS
}


def _candidate_matches(section, label):
    """All fields a column header could mean, best first."""
    norm = norm_header(label)
    if not norm:
        return []
    exact = _EXACT_LOOKUP[section].get(norm)
    if exact:
        return [{"field": exact, "confidence": "exact", "score": 100.0,
                 "note": ""}]
    generic = _AMBIG_LOOKUP[section].get(norm)
    if generic:
        return [{
            "field": generic, "confidence": "ambiguous", "score": 70.0,
            "note": (f"Header '{label}' is a generic column name - please "
                     f"check that it really means "
                     f"{field_label(section, generic)}."),
        }]
    # Fuzzy matching against every known alias.
    tokens = norm.split()
    best = {}
    for lookup, confidence in ((_EXACT_LOOKUP[section], "fuzzy"),
                               (_AMBIG_LOOKUP[section], "ambiguous")):
        for alias, field in lookup.items():
            ratio = difflib.SequenceMatcher(None, norm, alias).ratio()
            alias_tokens = alias.split()
            if tokens and alias_tokens and (
                    set(tokens) <= set(alias_tokens)
                    or set(alias_tokens) <= set(tokens)) \
                    and min(len(tokens), len(alias_tokens)) >= 2:
                ratio = max(ratio, 0.9)
            elif len(alias) >= 5 and (alias in norm or norm in alias):
                ratio = max(ratio, 0.88)
            if ratio < 0.86:
                continue
            current = best.get(field)
            if current is None or ratio > current["score"]:
                best[field] = {
                    "field": field, "confidence": confidence,
                    "score": round(ratio * 100, 1),
                    "note": (f"Header '{label}' was matched approximately to "
                             f"{field_label(section, field)} - please check "
                             f"this mapping."),
                }
    return sorted(best.values(), key=lambda c: -c["score"])


def header_candidate_fields(section, label):
    """Set of fields a header cell could refer to (used for table detection)."""
    return {c["field"] for c in _candidate_matches(section, label)}


def auto_detect_mapping(section, columns):
    """Suggest a mapping {field: column_key} from the source column labels."""
    fields = SECTION_CFG[section]["fields"]
    mapping = {f: "" for f in fields}
    notes = {}
    proposals = []
    per_field = {}
    per_col = {}
    for col in columns:
        cands = _candidate_matches(section, col["label"])
        if not cands:
            continue
        per_col[col["key"]] = cands
        for cand in cands:
            entry = (cand["score"], 1 if cand["confidence"] == "exact" else 0,
                     col, cand)
            proposals.append(entry)
            per_field.setdefault(cand["field"], []).append(entry)

    # Highest confidence first, then earliest column - one column per field.
    proposals.sort(key=lambda e: (-e[0], -e[1], columns.index(e[2])))
    used_cols = {}
    for score, exact_rank, col, cand in proposals:
        field = cand["field"]
        if mapping[field] or col["key"] in used_cols:
            continue
        mapping[field] = col["key"]
        used_cols[col["key"]] = field

    for field in fields:
        key = mapping[field]
        if not key:
            continue
        col = next(c for c in columns if c["key"] == key)
        cand = next((c for c in per_col.get(key, [])
                     if c["field"] == field), None)
        reasons = []
        if cand and cand["confidence"] != "exact":
            reasons.append(cand["note"])
        # Competing columns for the same field.
        rivals = [e[2]["label"] for e in per_field.get(field, [])
                  if e[2]["key"] != key
                  and (e[1] >= 1 or e[0] >= score - 8.0)]
        if rivals:
            shown = ", ".join([col["label"]] + rivals[:3])
            reasons.append(
                f"Several columns could mean {field_label(section, field)} "
                f"({shown}) - '{col['label']}' was chosen automatically. "
                f"Please check the mapping.")
        # Competing fields for the chosen column.
        rivals_f = [c for c in per_col.get(key, [])
                    if c["field"] != field and c["confidence"] == "exact"]
        if rivals_f and (not cand or cand["confidence"] != "exact"):
            reasons.append(
                f"Column '{col['label']}' could also mean "
                f"{field_label(section, rivals_f[0]['field'])}.")
        if reasons:
            notes[field] = " ".join(dict.fromkeys(reasons))
    return mapping, notes


def analyze_mapping(section, columns, mapping, auto_notes=None):
    """Explain the current mapping and whether it must be confirmed."""
    fields = SECTION_CFG[section]["fields"]
    col_by_key = {c["key"]: c for c in columns}
    sources = {}
    ambiguous = []
    for field in fields:
        key = mapping.get(field) or ""
        col = col_by_key.get(key)
        if not col:
            sources[field] = {"column": "", "status": "none", "note": ""}
            continue
        norm = norm_header(col["label"])
        exact_field = _EXACT_LOOKUP[section].get(norm)
        other_matches = [
            c["label"] for c in columns
            if c["key"] != key
            and _EXACT_LOOKUP[section].get(norm_header(c["label"])) == field
        ]
        status = "exact"
        notes = []
        extra = (auto_notes or {}).get(field, "")
        if exact_field != field:
            status = "check"
            notes.append(extra or (
                f"Header '{col['label']}' is not an exact match for "
                f"{field_label(section, field)} - please check this mapping."))
        if other_matches:
            status = "check"
            if extra and extra not in notes:
                notes.append(extra)
            shown = ", ".join([col["label"]] + other_matches)
            notes.append(
                f"Several columns look like {field_label(section, field)} "
                f"({shown}) - please check the right one is selected.")
        if status == "check":
            ambiguous.append(field)
        sources[field] = {
            "column": col["label"], "status": status,
            "note": " ".join(dict.fromkeys(notes)),
        }
    used = {k for k in mapping.values() if k}
    unmapped = [{"key": c["key"], "label": c["label"]}
                for c in columns if c["key"] not in used]
    return {
        "sources": sources,
        "ambiguous_fields": ambiguous,
        "needs_confirmation": bool(ambiguous),
        "unmapped": unmapped,
    }


def apply_manual_mapping(section, columns, form):
    """Read map_<field> values from a submitted form; never maps one column twice."""
    fields = SECTION_CFG[section]["fields"]
    col_by_key = {c["key"]: c for c in columns}
    mapping = {f: "" for f in fields}
    used = {}
    errors = []
    for field in fields:
        key = (form.get(f"map_{field}") or "").strip()
        if not key:
            continue
        if key not in col_by_key:
            errors.append(
                f"Unknown source column selected for "
                f"{field_label(section, field)} - left unmapped.")
            continue
        if key in used:
            errors.append(
                f"Column '{col_by_key[key]['label']}' cannot be mapped to both "
                f"{field_label(section, used[key])} and "
                f"{field_label(section, field)} - it was left unmapped for "
                f"{field_label(section, field)}.")
            continue
        used[key] = field
        mapping[field] = key
    return mapping, errors


def apply_mapping(section, columns, rows, mapping):
    """Turn raw extracted rows into canonical field records using the mapping."""
    fields = SECTION_CFG[section]["fields"]
    out = []
    for row in rows:
        rec = {}
        for field in fields:
            key = mapping.get(field) or ""
            value = row.get(key, "") if key else ""
            rec[field] = re.sub(r"\s+", " ", str(value or "")).strip()
        out.append(rec)
    return out


# ===========================================================================
# Value normalisation
# ===========================================================================
def _norm_choice(value):
    """'Electronics & Communication' -> 'electronics and communication'."""
    text = str(value or "").strip().lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _choice_lookup(values, aliases):
    lookup = {_norm_choice(v): v for v in values}
    for alias, target in aliases.items():
        lookup.setdefault(_norm_choice(alias), target)
    return lookup


_DEPT_ALIASES = {
    "cs": "Computer Science",
    "cse": "Computer Science",
    "comp sci": "Computer Science",
    "computer science and engineering": "Computer Science",
    "computer science engineering": "Computer Science",
    "computer": "Computer Science",
    "it": "Information Technology",
    "information tech": "Information Technology",
    "ece": "ECE",
    "electronics and communication": "Electronics & Communication",
    "electronics and comm": "Electronics & Communication",
    "electronics and communications": "Electronics & Communication",
    "eee": "EEE",
    "electrical and electronics": "EEE",
    "electrical and electronics engineering": "EEE",
    "mech": "Mechanical Engineering",
    "mechanical": "Mechanical Engineering",
    "mechanical eng": "Mechanical Engineering",
    "civil": "Civil Engineering",
    "civil eng": "Civil Engineering",
    "electrical": "Electrical Engineering",
    "electrical eng": "Electrical Engineering",
    "s and h": "Science & Humanities",
    "humanities": "Science & Humanities",
    "aids": "AI&DS",
    "ai and ds": "AI&DS",
    "ai ds": "AI&DS",
    "artificial intelligence and data science": "AI&DS",
    "aiml": "AI&ML",
    "ai and ml": "AI&ML",
    "ai ml": "AI&ML",
    "artificial intelligence and machine learning": "AI&ML",
    "ai": "AI",
    "artificial intelligence": "AI",
    "other": "Other",
}
_DEPT_LOOKUP = _choice_lookup(DEPARTMENTS, _DEPT_ALIASES)

_CAT_ALIASES = {
    "cs": "Computer Science",
    "cse": "Computer Science",
    "comp sci": "Computer Science",
    "computers": "Computer Science",
    "computer": "Computer Science",
    "ai": "Artificial Intelligence",
    "artificial intelligence": "Artificial Intelligence",
    "maths": "Mathematics",
    "math": "Mathematics",
    "phy": "Physics",
    "physics": "Physics",
    "chem": "Chemistry",
    "chemistry": "Chemistry",
    "electronics": "Electronics",
    "electronic": "Electronics",
    "ece": "Electronics",
    "mech": "Mechanical Engineering",
    "mechanical": "Mechanical Engineering",
    "mechanical eng": "Mechanical Engineering",
    "civil": "Civil Engineering",
    "civil eng": "Civil Engineering",
    "gk": "General Knowledge",
    "general knowledge": "General Knowledge",
    "literature": "Literature",
    "lit": "Literature",
    "misc": "Other",
    "miscellaneous": "Other",
    "other": "Other",
}
_CAT_LOOKUP = _choice_lookup(BOOK_CATEGORIES, _CAT_ALIASES)

_COND_ALIASES = {
    "brand new": "New", "mint": "New", "new": "New",
    "used": "Good", "old": "Good", "fair": "Good", "average": "Good",
    "fine": "Good", "ok": "Good", "okay": "Good", "worn": "Good",
    "good": "Good",
    "damage": "Damaged", "poor": "Damaged", "bad": "Damaged",
    "torn": "Damaged", "broken": "Damaged", "damaged": "Damaged",
}
_COND_LOOKUP = _choice_lookup(BOOK_CONDITIONS, _COND_ALIASES)

_YEAR_KEYS = {}
for _num, _ordinal, _word, _roman in (
        (1, "1st", "first", "i"), (2, "2nd", "second", "ii"),
        (3, "3rd", "third", "iii"), (4, "4th", "fourth", "iv")):
    for _key in (str(_num), _ordinal, _word, _roman, f"year {_num}",
                 f"{_num} year", f"{_ordinal} year", f"{_word} year"):
        _YEAR_KEYS[_key] = f"{_ordinal} Year"
_YEAR_KEYS["final"] = "4th Year"
_YEAR_KEYS["final year"] = "4th Year"


def normalize_year(value):
    """Return (normalised_year, ok). Empty input is ok with a blank value."""
    raw = _clean(value)
    if not raw:
        return "", True
    lowered = raw.lower().replace(".", " ")
    stripped = re.sub(r"\byears?\b|\byr\b", " ", lowered)
    key = re.sub(r"[^a-z0-9]+", " ", stripped).strip()
    if key in _YEAR_KEYS:
        return _YEAR_KEYS[key], True
    key2 = re.sub(r"([0-9]+)(st|nd|rd|th)\b", r"\1", key)
    key2 = re.sub(r"\s+", " ", key2).strip()
    if key2 in _YEAR_KEYS:
        return _YEAR_KEYS[key2], True
    return raw, False


def normalize_section(value):
    raw = _clean(value)
    if not raw:
        return "", True
    lowered = raw.lower()
    stripped = re.sub(r"\bsections?\b|\bsec\b", " ", lowered)
    key = re.sub(r"[^a-z0-9]+", " ", stripped).strip().upper()
    if key in SECTIONS:
        return key, True
    return raw, False


def _clean(value):
    if value is None:
        return ""
    text = str(value).replace("\u00a0", " ").replace("\u200b", "")
    return re.sub(r"\s+", " ", text).strip()


def _clean_id(value):
    """Trim an identifier and repair the common Excel text-id quirks."""
    text = _clean(value)
    if re.fullmatch(r"[0-9]+\.0+", text):
        text = text.split(".", 1)[0]
    if len(text) > 1 and text[0] in ("'", "\u2018", "\u2019") and text[1:2].isdigit():
        text = text[1:].strip()
    return text


def _key_text(value):
    return _clean(value).lower()


def _isbn_keys(value):
    """Comparison keys for an ISBN: raw lowercase + digits-only compact."""
    raw = _key_text(value)
    if not raw:
        return set()
    keys = {raw}
    compact = re.sub(r"[\s\-]", "", raw).upper()
    if compact:
        keys.add(compact)
    return keys


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+$")


# ===========================================================================
# Row normalisation
# ===========================================================================
def normalize_record(section, rec):
    """
    Validate one canonical record.

    Returns (display, norm, errors, missing):
      display - values shown (and editable) in the preview table
      norm    - typed values used to build the Mongo document
      errors  - reasons the row cannot be imported
      missing - labels of optional-but-recommended fields that were blank
    """
    if section == "students":
        return _normalize_student(rec)
    if section == "books":
        return _normalize_book(rec)
    raise ValueError(f"unknown import section: {section}")


def _normalize_student(rec):
    errors, missing = [], []
    sid = _clean_id(rec.get("student_id"))
    name = _clean(rec.get("name"))
    email = _clean(rec.get("email"))
    phone = _clean(rec.get("phone"))
    dept_raw = _clean(rec.get("department"))
    year_raw = _clean(rec.get("year"))
    sec_raw = _clean(rec.get("section"))

    if not sid:
        errors.append("Missing required field: Student ID / Roll No.")
    if not name:
        errors.append("Missing required field: Student Name.")
    if email and not _EMAIL_RE.match(email):
        errors.append(f"Invalid email address '{email}'.")

    dept = ""
    if dept_raw:
        found = _DEPT_LOOKUP.get(_norm_choice(dept_raw))
        if found is None:
            errors.append(f"Department '{dept_raw}' is not a valid AUTOLIB "
                          f"department.")
            dept = dept_raw
        else:
            dept = found
    else:
        missing.append("Department")

    year = ""
    if year_raw:
        found, ok = normalize_year(year_raw)
        if not ok:
            errors.append(f"Year '{year_raw}' is not valid (use 1st Year, "
                          f"2nd Year, 3rd Year or 4th Year).")
            year = year_raw
        else:
            year = found
    else:
        missing.append("Year")

    section_val = ""
    if sec_raw:
        found, ok = normalize_section(sec_raw)
        if not ok:
            errors.append(f"Section '{sec_raw}' is not valid (use A, B, C "
                          f"or D).")
            section_val = sec_raw
        else:
            section_val = found
    else:
        missing.append("Section")

    display = {
        "student_id": sid, "name": name, "email": email, "phone": phone,
        "department": dept, "year": year, "section": section_val,
    }
    norm = {
        "student_id": sid, "name": name, "email": email, "phone": phone,
        "department": dept if dept in DEPARTMENTS else "",
        "year": year if year in YEARS else "",
        "section": section_val if section_val in SECTIONS else "",
    }
    return display, norm, errors, missing


def _whole_number(raw):
    """Parse a non-negative whole number; returns int or None."""
    text = _clean(raw)
    text = re.sub(r"\.0+$", "", text)
    if not re.fullmatch(r"[0-9]+", text):
        return None
    return int(text)


def _normalize_book(rec):
    errors, missing = [], []
    bid = _clean_id(rec.get("book_id"))
    name = _clean(rec.get("name"))
    author = _clean(rec.get("author"))
    isbn = _clean(rec.get("isbn"))
    publisher = _clean(rec.get("publisher"))
    edition = _clean(rec.get("edition"))
    pub_raw = _clean(rec.get("publication_year"))
    cat_raw = _clean(rec.get("category"))
    dept_raw = _clean(rec.get("department"))
    qty_raw = _clean(rec.get("quantity"))
    avail_raw = _clean(rec.get("available_copies"))
    cond_raw = _clean(rec.get("condition"))
    description = _clean(rec.get("description"))

    if not bid:
        errors.append("Missing required field: Book ID / Accession No.")
    if not name:
        errors.append("Missing required field: Book Name / Title.")
    if not author:
        errors.append("Missing required field: Author Name.")

    pub_year = ""
    if pub_raw:
        if re.fullmatch(r"[0-9]{4}", pub_raw) and 1000 <= int(pub_raw) <= 2100:
            pub_year = pub_raw
        else:
            errors.append(f"Publication year '{pub_raw}' is not a valid "
                          f"4-digit year.")
            pub_year = pub_raw

    if cat_raw:
        found = _CAT_LOOKUP.get(_norm_choice(cat_raw))
        if found is None:
            errors.append(f"Category '{cat_raw}' is not one of AUTOLIB's "
                          f"book categories.")
            category = cat_raw
        else:
            category = found
    else:
        category = "Other"

    if cond_raw:
        found = _COND_LOOKUP.get(_norm_choice(cond_raw))
        if found is None:
            errors.append(f"Condition '{cond_raw}' is not valid (use New, "
                          f"Good or Damaged).")
            condition = cond_raw
        else:
            condition = found
    else:
        condition = "Good"

    if qty_raw:
        qty = _whole_number(qty_raw)
        if qty is None:
            errors.append(f"Quantity '{qty_raw}' is not a whole number.")
            qty = 1
            qty_display = qty_raw
        elif qty < 1:
            errors.append("Quantity must be at least 1.")
            qty_display = qty_raw
        else:
            qty_display = str(qty)
    else:
        qty = 1
        qty_display = "1"

    if avail_raw:
        avail = _whole_number(avail_raw)
        if avail is None:
            errors.append(f"Available copies '{avail_raw}' is not a whole "
                          f"number.")
            avail = qty
            avail_display = avail_raw
        elif avail > qty:
            errors.append(f"Available copies ({avail}) cannot be more than "
                          f"quantity ({qty}).")
            avail_display = avail_raw
        else:
            avail_display = str(avail)
    else:
        avail = qty
        avail_display = str(qty)

    department = ""
    if dept_raw:
        found = _DEPT_LOOKUP.get(_norm_choice(dept_raw))
        if found is None:
            # Department is optional on books - keep the supplied text so it
            # is preserved in the description instead of being rejected.
            department = dept_raw
        else:
            department = found

    display = {
        "book_id": bid, "name": name, "author": author, "isbn": isbn,
        "publisher": publisher, "edition": edition,
        "publication_year": pub_year, "category": category,
        "department": department, "quantity": qty_display,
        "available_copies": avail_display, "condition": condition,
        "description": description,
    }
    norm = {
        "book_id": bid, "name": name, "author": author, "isbn": isbn,
        "publisher": publisher, "edition": edition,
        "publication_year": pub_year, "category": category,
        "department": department, "quantity": qty,
        "available_copies": avail, "condition": condition,
        "description": description,
    }
    return display, norm, errors, missing


# ===========================================================================
# Duplicate detection
# ===========================================================================
def fetch_existing(db, section):
    """Read-only duplicate lookup sets from the live database."""
    if section == "students":
        ids, emails = {}, {}
        for doc in db.students.find({}, {"student_id": 1, "email": 1}):
            sid = doc.get("student_id") or ""
            key = _key_text(sid)
            if key:
                ids.setdefault(key, sid)
            email_key = _key_text(doc.get("email"))
            if email_key:
                emails.setdefault(email_key, sid)
        return {"ids": ids, "emails": emails}
    ids, isbns = {}, {}
    for doc in db.books.find({}, {"book_id": 1, "isbn": 1}):
        bid = doc.get("book_id") or ""
        key = _key_text(bid)
        if key:
            ids.setdefault(key, bid)
        for isbn_key in _isbn_keys(doc.get("isbn")):
            isbns.setdefault(isbn_key, bid)
    return {"ids": ids, "isbns": isbns}


def _row_label(section, display, row_no):
    if section == "students":
        sid = display.get("student_id") or ""
        name = display.get("name") or ""
    else:
        sid = display.get("book_id") or ""
        name = display.get("name") or ""
    if sid and name:
        return f"{sid} - {name}"
    return sid or name or f"Row {row_no}"


def _duplicate_reasons(section, norm, existing, ids_seen, second_seen):
    reasons = []
    if section == "students":
        sid = norm["student_id"]
        id_key = _key_text(sid)
        if id_key in existing["ids"]:
            ex = existing["ids"][id_key]
            extra = f" (existing record: {ex})" if str(ex) != sid else ""
            reasons.append(f"Student ID '{sid}' already exists in the library"
                           f"{extra}.")
        elif id_key in ids_seen:
            reasons.append(f"Duplicate Student ID '{sid}' within this file "
                           f"(same as row {ids_seen[id_key]}).")
        email = norm["email"]
        email_key = _key_text(email)
        if email_key:
            if email_key in existing["emails"]:
                reasons.append(
                    f"Email '{email}' already belongs to existing student "
                    f"{existing['emails'][email_key]}.")
            elif email_key in second_seen:
                reasons.append(
                    f"Duplicate email '{email}' within this file "
                    f"(same as row {second_seen[email_key]}).")
    else:
        bid = norm["book_id"]
        id_key = _key_text(bid)
        if id_key in existing["ids"]:
            ex = existing["ids"][id_key]
            extra = f" (existing record: {ex})" if str(ex) != bid else ""
            reasons.append(f"Book ID '{bid}' already exists in the library"
                           f"{extra}.")
        elif id_key in ids_seen:
            reasons.append(f"Duplicate Book ID '{bid}' within this file "
                           f"(same as row {ids_seen[id_key]}).")
        isbn = norm["isbn"]
        keys = _isbn_keys(isbn)
        if keys:
            matched = next((existing["isbns"][k] for k in keys
                            if k in existing["isbns"]), None)
            if matched is not None:
                reasons.append(
                    f"ISBN '{isbn}' already exists in the library "
                    f"(book {matched}).")
            else:
                row_ref = next((second_seen[k] for k in keys
                                if k in second_seen), None)
                if row_ref is not None:
                    reasons.append(
                        f"Duplicate ISBN '{isbn}' within this file "
                        f"(same as row {row_ref}).")
    return reasons


def _remember(section, norm, row_no, ids_seen, second_seen):
    if section == "students":
        ids_seen.setdefault(_key_text(norm["student_id"]), row_no)
        email_key = _key_text(norm["email"])
        if email_key:
            second_seen.setdefault(email_key, row_no)
    else:
        ids_seen.setdefault(_key_text(norm["book_id"]), row_no)
        for isbn_key in _isbn_keys(norm["isbn"]):
            second_seen.setdefault(isbn_key, row_no)


def evaluate_rows(section, recs, included, existing):
    """
    Validate + de-duplicate records.

    recs      - list of canonical field dicts (raw or preview-edited values)
    included  - list of bools (the librarian's Include checkboxes); pass
                [True] * len(recs) for the preview
    existing  - lookup dict from fetch_existing()

    Every returned row contains the display fields plus:
      row_no, status ('ok' | 'duplicate' | 'invalid' | 'excluded'),
      reasons (list), missing (list), label, and _norm for 'ok' rows.
    """
    fields = SECTION_CFG[section]["fields"]
    ids_seen, second_seen = {}, {}
    out = []
    for index, rec in enumerate(recs):
        row_no = index + 1
        display, norm, errors, missing = normalize_record(section, rec)
        row = {f: display.get(f, "") for f in fields}
        row.update({"row_no": row_no, "missing": missing, "reasons": [],
                    "label": _row_label(section, display, row_no),
                    "status": "ok"})
        if errors:
            row["status"] = "invalid"
            row["reasons"] = errors
            out.append(row)
            continue
        dup = _duplicate_reasons(section, norm, existing, ids_seen,
                                 second_seen)
        if dup:
            row["status"] = "duplicate"
            row["reasons"] = dup
            out.append(row)
            continue
        if not included[index]:
            row["status"] = "excluded"
            row["reasons"] = ["Excluded in preview (row was not selected "
                              "for import)."]
            out.append(row)
            continue
        _remember(section, norm, row_no, ids_seen, second_seen)
        row["_norm"] = norm
        out.append(row)
    return out


# ===========================================================================
# Document builders (existing AUTOLIB schema only)
# ===========================================================================
def build_doc(section, norm, now):
    """Build the Mongo document using exactly the existing collection fields."""
    if section == "students":
        return {
            "student_id": norm["student_id"],
            "name": norm["name"],
            "department": norm["department"],
            "year": norm["year"],
            "section": norm["section"],
            "email": norm["email"],
            "phone": norm["phone"],
            "active": 1,
            "created_at": now,
        }
    parts = []
    if norm.get("description"):
        parts.append(norm["description"])
    if norm.get("publisher"):
        parts.append(f"Publisher: {norm['publisher']}")
    if norm.get("edition"):
        parts.append(f"Edition: {norm['edition']}")
    if norm.get("publication_year"):
        parts.append(f"Publication Year: {norm['publication_year']}")
    if norm.get("department"):
        parts.append(f"Department: {norm['department']}")
    quantity = int(norm.get("quantity") or 1)
    available_copies = int(norm.get("available_copies") or 0)
    return {
        "book_id": norm["book_id"],
        "name": norm["name"],
        "author": norm["author"],
        "isbn": norm["isbn"],
        "category": norm["category"],
        "condition": norm["condition"],
        "available": 1 if available_copies > 0 else 0,
        "description": "\n".join(parts),
        "created_at": now,
        "updated_at": now,
        "quantity": quantity,
        "available_copies": available_copies,
    }
