"""
AUTOLIB - Configuration Module

Central configuration for the AUTOLIB application.

All secret / environment based settings are read from the `.env` file in the
project root (loaded with python-dotenv).  `.env.example` is the documented
template - real credentials only ever live in `.env`, which is git-ignored.

Nothing in this module prints or returns a password in plain text.
"""

import hashlib
import hmac
import os
import re
import sys
from datetime import timedelta

from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
ENV_PATH = os.path.join(BASE_DIR, ".env")
ENV_EXAMPLE_PATH = os.path.join(BASE_DIR, ".env.example")

DATABASE_DIR = os.path.join(BASE_DIR, "database")
# Legacy SQLite file.  It is NEVER modified or deleted any more - it only
# serves as the read-only source for the one-time migration to MongoDB.
DATABASE_PATH = os.path.join(DATABASE_DIR, "autolib.db")

# ---------------------------------------------------------------------------
# Load the .env file (kept in sync with the file while the app runs)
# ---------------------------------------------------------------------------
# Load the .env file.  override=True makes .env the single source of truth:
# a value inherited from the OS environment can never shadow an edited .env.
load_dotenv(ENV_PATH, override=True)


def _env_mtime():
    """Modification time of .env (None when the file does not exist)."""
    try:
        return os.path.getmtime(ENV_PATH)
    except OSError:
        return None


_ENV_MTIME = _env_mtime()


def reload_env_if_changed():
    """
    Re-read .env when it changed on disk.

    This makes an edited email / password / webhook value effective without
    restarting Flask (a restart also works and is always safe).
    Returns True when the file was reloaded.
    """
    global _ENV_MTIME
    mtime = _env_mtime()
    if mtime is None or mtime == _ENV_MTIME:
        return False
    load_dotenv(ENV_PATH, override=True)
    _ENV_MTIME = mtime
    try:
        _apply_dynamic_config()
    except SystemExit:
        # The edited .env is incomplete/invalid. The error has already been
        # printed to the console; keep the previous working configuration
        # until a valid .env is saved (or the app is restarted).
        print("  WARNING: the edited .env is not valid yet - keeping the "
              "previous configuration until it is fixed.", file=sys.stderr)
        return False
    return True


# ---------------------------------------------------------------------------
# Validation - runs once at start-up, before the app opens a connection
# ---------------------------------------------------------------------------
_MISSING = []
_PLACEHOLDER_MARKERS = ("YOUR_USERNAME", "YOUR_PASSWORD", "YOUR_CLUSTER",
                        "CHANGE_THIS")


def _get(name, default=""):
    return (os.environ.get(name, default) or "").strip()


def _require(name, label, errors, placeholder_ok=False):
    value = _get(name)
    if not value:
        errors.append(f"{name} is missing - {label}")
        return ""
    if not placeholder_ok and any(m in value for m in _PLACEHOLDER_MARKERS):
        errors.append(f"{name} still contains a placeholder value - {label}")
        return ""
    return value


def validate_config():
    """
    Validate every required setting.

    Raises SystemExit with a clear, actionable message when something is
    missing so the application never starts with half a configuration.
    """
    errors = []

    # --- database -------------------------------------------------------
    mongo_uri = _require(
        "MONGO_URI", "paste your MongoDB connection string in the .env file",
        errors, placeholder_ok=True,
    )
    if mongo_uri and any(m in mongo_uri for m in _PLACEHOLDER_MARKERS):
        errors.append(
            "MONGO_URI still contains the example placeholder - replace it "
            "with your real MongoDB connection string in the .env file."
        )
    db_name = _get("MONGO_DB_NAME", "autolib") or "autolib"

    # --- flask ----------------------------------------------------------
    secret_key = _get("SECRET_KEY") or _get("AUTOLIB_SECRET_KEY")
    if not secret_key:
        errors.append(
            "SECRET_KEY is missing - set a long random value in the .env file."
        )
    elif len(secret_key) < 16:
        errors.append("SECRET_KEY is too short - use at least 16 characters.")

    # --- exactly three authorized accounts ------------------------------
    users = []
    seen_emails = set()
    for n in (1, 2, 3):
        email = _get(f"USER_{n}_EMAIL").lower()
        password = _get(f"USER_{n}_PASSWORD")
        if not email:
            errors.append(f"USER_{n}_EMAIL is missing - authorized account "
                          f"{n} must be configured in the .env file.")
        elif not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            errors.append(f"USER_{n}_EMAIL '{email}' is not a valid email "
                          f"address.")
        if not password:
            errors.append(f"USER_{n}_PASSWORD is missing - authorized account "
                          f"{n} must be configured in the .env file.")
        if email and password:
            if email in seen_emails:
                errors.append(f"USER_{n}_EMAIL '{email}' is configured twice - "
                              f"each authorized account needs its own email.")
            else:
                seen_emails.add(email)
                users.append({
                    "email": email,
                    # SHA-256 digest of the configured password.  Only the
                    # digest is kept in memory; it is compared in constant
                    # time and never sent to any client.
                    "password_hash": hashlib.sha256(
                        password.encode("utf-8")).hexdigest(),
                    # Friendly display name taken from the email local part.
                    "username": email.split("@", 1)[0],
                })

    if errors:
        print("=" * 70, file=sys.stderr)
        print("  AUTOLIB - CONFIGURATION ERROR", file=sys.stderr)
        print("=" * 70, file=sys.stderr)
        for e in errors:
            print(f"  * {e}", file=sys.stderr)
        print("-" * 70, file=sys.stderr)
        print("  Fix these values in:", file=sys.stderr)
        print(f"    {ENV_PATH}", file=sys.stderr)
        print("  (copy .env.example to .env if you have not done so yet)",
              file=sys.stderr)
        print("=" * 70, file=sys.stderr)
        raise SystemExit(1)

    return {
        "MONGO_URI": mongo_uri,
        "MONGO_DB_NAME": db_name,
        "SECRET_KEY": secret_key,
        "AUTHORIZED_USERS": users,
    }


# ---------------------------------------------------------------------------
# Values that may change while the application is running (.env edits)
# ---------------------------------------------------------------------------
def _apply_dynamic_config():
    """Re-derive the settings that are safe to hot-reload from .env."""
    global AUTHORIZED_USERS, N8N_WEBHOOK_URL, N8N_WEBHOOK_TOKEN, N8N_ENABLED
    global LIBRARIAN_CC_EMAIL, LIBRARIAN_BCC_EMAIL, N8N_TIMEOUT
    global N8N_WEBHOOK_TOKEN_HEADER, N8N_WEBHOOK_TOKEN_PREFIX

    users = validate_config()["AUTHORIZED_USERS"]
    AUTHORIZED_USERS = users

    N8N_WEBHOOK_URL = _get("N8N_WEBHOOK_URL")
    N8N_WEBHOOK_TOKEN = _get("N8N_WEBHOOK_TOKEN")
    N8N_ENABLED = bool(N8N_WEBHOOK_URL)
    LIBRARIAN_CC_EMAIL = _get("LIBRARIAN_CC_EMAIL")
    LIBRARIAN_BCC_EMAIL = _get("LIBRARIAN_BCC_EMAIL")
    N8N_WEBHOOK_TOKEN_HEADER = _get("N8N_WEBHOOK_TOKEN_HEADER",
                                    "Authorization") or "Authorization"
    N8N_WEBHOOK_TOKEN_PREFIX = os.environ.get("N8N_WEBHOOK_TOKEN_PREFIX",
                                              "Bearer ")
    try:
        N8N_TIMEOUT = int(_get("N8N_TIMEOUT", "15") or "15")
    except (TypeError, ValueError):
        N8N_TIMEOUT = 15


# ---------------------------------------------------------------------------
# Database (MongoDB - the single central database for the whole application)
# ---------------------------------------------------------------------------
_CFG = validate_config()

MONGO_URI = _CFG["MONGO_URI"]
MONGO_DB_NAME = _CFG["MONGO_DB_NAME"]

# ---------------------------------------------------------------------------
# Flask
# ---------------------------------------------------------------------------
SECRET_KEY = _CFG["SECRET_KEY"]
APP_NAME = _get("APP_NAME", "AUTOLIB") or "AUTOLIB"
APP_ENV = _get("APP_ENV", "development") or "development"
APP_PORT = int(_get("APP_PORT", "5000") or "5000")
APP_DEBUG = APP_ENV.lower() == "development"
APP_HOST = _get("APP_HOST", "localhost") or "localhost"

# ---------------------------------------------------------------------------
# Timezone - used for every exact issue / return timestamp
# ---------------------------------------------------------------------------
TIMEZONE = _get("TIMEZONE", "Asia/Kolkata") or "Asia/Kolkata"

# ---------------------------------------------------------------------------
# n8n Integration
# ---------------------------------------------------------------------------
# AUTOLIB - n8n Configuration
#
# Paste your n8n Webhook URL into .env (N8N_WEBHOOK_URL) to enable
# automation.  Leave it empty to run AUTOLIB without any n8n connection.
#
# The application works perfectly even when this URL is empty.
# n8n failures never crash the app or undo a database transaction.
#
# Example (do NOT use this, create your own in n8n):
#   N8N_WEBHOOK_URL = "https://your-n8n-instance.com/webhook/autolib-hook"
#
N8N_WEBHOOK_URL = _get("N8N_WEBHOOK_URL")
N8N_WEBHOOK_TOKEN = _get("N8N_WEBHOOK_TOKEN")
N8N_ENABLED = bool(N8N_WEBHOOK_URL)

# Authentication header used to deliver N8N_WEBHOOK_TOKEN (never logged,
# never rendered - only attached to the outgoing webhook request).
#   N8N_WEBHOOK_TOKEN_HEADER  header name   (default: Authorization)
#   N8N_WEBHOOK_TOKEN_PREFIX  value prefix  (default: "Bearer " )
# Read directly from the environment (not _get) so an intentionally empty
# prefix stays empty instead of falling back to the default.
N8N_WEBHOOK_TOKEN_HEADER = _get("N8N_WEBHOOK_TOKEN_HEADER", "Authorization") \
    or "Authorization"
N8N_WEBHOOK_TOKEN_PREFIX = os.environ.get("N8N_WEBHOOK_TOKEN_PREFIX", "Bearer ")

# HTTP timeout (seconds) for webhook calls (the n8n contract uses 15)
N8N_TIMEOUT = int(_get("N8N_TIMEOUT", "15") or "15")

# ---------------------------------------------------------------------------
# Optional SMTP settings (used by your n8n email node, not by AUTOLIB itself)
# ---------------------------------------------------------------------------
SMTP_HOST = _get("SMTP_HOST")
SMTP_PORT = _get("SMTP_PORT", "587")
SMTP_USERNAME = _get("SMTP_USERNAME")
SMTP_PASSWORD = _get("SMTP_PASSWORD")
SMTP_FROM_EMAIL = _get("SMTP_FROM_EMAIL")

# ---------------------------------------------------------------------------
# Library Rules
# ---------------------------------------------------------------------------
DEFAULT_LOAN_DAYS = 14          # Default loan period in days
OVERDUE_DANGER_DAYS = 30        # After this many overdue days show danger styling

# ---------------------------------------------------------------------------
# Pagination
# ---------------------------------------------------------------------------
ITEMS_PER_PAGE = 10

# ---------------------------------------------------------------------------
# Book Categories (single source of truth)
# ---------------------------------------------------------------------------
BOOK_CATEGORIES = [
    "Computer Science",
    "Artificial Intelligence",
    "Mathematics",
    "Physics",
    "Chemistry",
    "Electronics",
    "Mechanical Engineering",
    "Civil Engineering",
    "General Knowledge",
    "Literature",
    "Other",
]

BOOK_CONDITIONS = ["New", "Good", "Damaged"]

# Departments / Years / Sections for students
# Existing departments are preserved in their original order; the new
# departments requested for the college are appended without duplicates.
DEPARTMENTS = [
    # --- existing (unchanged) ---
    "Computer Science",
    "Information Technology",
    "Electronics & Communication",
    "Mechanical Engineering",
    "Civil Engineering",
    "Electrical Engineering",
    "Science & Humanities",
    "Other",
    # --- newly added ---
    "AI&DS",
    "AI&ML",
    "AI",
    "ECE",
    "EEE",
]

YEARS = ["1st Year", "2nd Year", "3rd Year", "4th Year"]
SECTIONS = ["A", "B", "C", "D"]

# ---------------------------------------------------------------------------
# Librarian email copies (CC / BCC)
# ---------------------------------------------------------------------------
# The student email is always the primary recipient (TO).
# These two addresses are added as CC and BCC on the book-issued and
# book-returned notification emails.  Configure them in .env.
#
# Keep them empty until the actual addresses are provided - no address is
# invented or hard-coded here. When empty, the field is simply omitted from
# the payload so n8n does not receive an empty recipient.
#
LIBRARIAN_CC_EMAIL = _get("LIBRARIAN_CC_EMAIL")
LIBRARIAN_BCC_EMAIL = _get("LIBRARIAN_BCC_EMAIL")


# ---------------------------------------------------------------------------
# Authorized account helpers (the ONLY login source of truth)
# ---------------------------------------------------------------------------
def find_authorized_user(email):
    """
    Return the authorized account for `email` (case-insensitive) or None.
    """
    if not email:
        return None
    needle = email.strip().lower()
    for user in AUTHORIZED_USERS:
        if user["email"] == needle:
            return user
    return None


def authenticate(email, password):
    """
    Validate a login attempt against the three .env accounts.

    Comparison is done on SHA-256 digests with hmac.compare_digest so it is
    constant time, and the clear-text password is never stored, logged or
    returned.  Returns the authorized user dict or None.
    """
    user = find_authorized_user(email)
    if user is None:
        return None
    candidate = hashlib.sha256((password or "").encode("utf-8")).hexdigest()
    if hmac.compare_digest(candidate, user["password_hash"]):
        return user
    return None


# Apply the dynamic values once so the module is fully initialised.
_apply_dynamic_config()
