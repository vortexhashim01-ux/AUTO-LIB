"""
AUTOLIB - Database Module (MongoDB / PyMongo)

MongoDB is the single central database for the whole application: one
database (`autolib` by default) and one set of shared collections, so every
authorized account sees exactly the same library data.

Collections
-----------
    students       - student records (unique `student_id` / roll number)
    books          - book catalogue (unique `book_id` / accession number)
    transactions   - issue / return history (unique `transaction_id`)
    admins         - preserved rows migrated from the old SQLite `admins` table
    meta           - migration markers and other bookkeeping documents
    webhook_deliveries - persistent n8n delivery queue (one document per
                         event key: pending / sending / success / failed)

Consistency
-----------
* Unique indexes prevent duplicate students, books and transactions.
* Book issue / return use atomic conditional updates, and run inside a real
  MongoDB transaction whenever the server supports one (Atlas, replica sets).
  On a standalone server the same code falls back to atomic single-document
  updates, which keeps every record consistent either way.
"""

import logging
import os
import sys

from pymongo import ASCENDING, MongoClient
from pymongo.errors import (
    DuplicateKeyError,
    OperationFailure,
    PyMongoError,
)

import MAIN as config

logger = logging.getLogger("autolib.database")

# Error codes that mean "this server cannot run transactions"
# (20 IllegalOperation, 91 ShutdownInProgress, 93 TransactionTooOld,
#  251 NoSuchTransaction, 262 ExceededTransactionLimit)
_TRANSACTION_UNSUPPORTED = {20, 91, 93, 251, 262}

_client = None
_db = None


# ---------------------------------------------------------------------------
# Connection helpers
# ---------------------------------------------------------------------------
def _connection_hints(exc):
    """Human-readable troubleshooting steps for a failed connection."""
    text = str(exc).lower()
    hints = []
    if ("10061" in text or "connection refused" in text
            or "connection reset" in text or "serverselectiontimeout" in text):
        if "mongodb.net" in config.MONGO_URI.lower():
            hints.append("MongoDB Atlas: check that your current IP is allowed in "
                         "Network Access, and that the cluster host name is correct.")
        else:
            hints.append("Local MongoDB is not running (or is on another port).")
            hints.append("Start it, then try again. On this PC a hidden "
                         "auto-start already runs it at Windows sign-in; to start "
                         "it manually run:")
            hints.append(r'  wscript "%LOCALAPPDATA%\AUTOLIB\mongodb\start-mongodb.vbs"')
            hints.append("If MongoDB is installed as a service instead: "
                         'net start MongoDB (run terminal as Administrator).')
            hints.append("Verify the port is open: "
                         "Test-NetConnection 127.0.0.1 -Port 27017")
    if "authentication failed" in text or "code': 18" in text:
        hints.append("Authentication failed: check the username/password in "
                     "MONGO_URI and add ?authSource=admin if needed.")
    if ("nameresolution" in text or "getaddrinfo" in text
            or "name or service not known" in text):
        hints.append("The MongoDB host name in MONGO_URI could not be resolved. "
                     "Check the connection string for typos.")
    if "ssl" in text or "tls" in text:
        hints.append("TLS error: Atlas requires mongodb+srv:// (TLS is then "
                     "automatic). Verify the cluster URI in MongoDB Atlas.")
    if not hints:
        hints.append("Verify MONGO_URI and make sure the MongoDB server is "
                     "running and reachable from this PC.")
    return hints


def get_client():
    """Return the shared MongoClient (created and pinged on first use)."""
    global _client
    if _client is None:
        try:
            _client = MongoClient(
                config.MONGO_URI,
                serverSelectionTimeoutMS=8000,
                connectTimeoutMS=8000,
                tz_aware=False,
                appname="AUTOLIB",
            )
            # Forces a real server round-trip so a bad URI fails here, with a
            # clear message, instead of on the first page load.
            _client.admin.command("ping")
        except PyMongoError as exc:
            # Never keep a half-open client: the next attempt must reconnect.
            if _client is not None:
                try:
                    _client.close()
                except Exception:
                    pass
            _client = None
            print("=" * 70, file=sys.stderr)
            print("  AUTOLIB - MONGODB CONNECTION ERROR", file=sys.stderr)
            print("=" * 70, file=sys.stderr)
            print(f"  Could not connect using MONGO_URI from the .env file.",
                  file=sys.stderr)
            print(f"  Reason: {exc}", file=sys.stderr)
            print("-" * 70, file=sys.stderr)
            print("  How to fix:", file=sys.stderr)
            for hint in _connection_hints(exc):
                print(f"   - {hint}", file=sys.stderr)
            print("-" * 70, file=sys.stderr)
            print("  Check MONGO_URI / MONGO_DB_NAME in:", file=sys.stderr)
            print(f"    {config.ENV_PATH}", file=sys.stderr)
            print("=" * 70, file=sys.stderr)
            raise SystemExit(1)
    return _client


def get_db():
    """Return the shared database handle (the single source of truth)."""
    global _db
    if _db is None:
        _db = get_client()[config.MONGO_DB_NAME]
    return _db


def close():
    """Close the connection (used on shutdown / in tests)."""
    global _client, _db
    if _client is not None:
        _client.close()
    _client = None
    _db = None


def _kw(session):
    """kwargs for a PyMongo call: pass the session only when we have one."""
    return {"session": session} if session is not None else {}


def _transaction_unsupported(exc):
    """True when the failure simply means 'transactions not available'."""
    if isinstance(exc, DuplicateKeyError):
        return False
    if getattr(exc, "code", None) in _TRANSACTION_UNSUPPORTED:
        return True
    text = str(exc).lower()
    return ("transaction numbers are only allowed" in text
            or "transactions are not supported" in text
            or "replica set" in text and "transaction" in text)


def run_in_transaction(work):
    """
    Run `work(db, session)` atomically.

    Uses a real MongoDB transaction when the server supports it (the app is
    then fully ACID across collections).  On a standalone server it retries
    the same work without a session - every operation inside is still an
    atomic, single-document update, so no partial record can be left behind.

    Returns True when a transaction was used, False for the fallback path.
    Raises whatever the work function raises.
    """
    client = get_client()
    try:
        with client.start_session() as session:
            with session.start_transaction():
                work(get_db(), session)
            return True
    except OperationFailure as exc:
        if not _transaction_unsupported(exc):
            raise
        logger.info("MongoDB transactions unavailable on this server - "
                    "falling back to atomic single-document updates.")
    work(get_db(), None)
    return False


# ---------------------------------------------------------------------------
# Schema (indexes) - created at every start-up, never destructive
# ---------------------------------------------------------------------------
def _create_unique_index(collection, key, name, **kwargs):
    """
    Create a unique index; if existing data contains duplicates the index is
    created as a normal index and a warning is printed instead of crashing
    (existing records are never deleted or overwritten).
    """
    try:
        collection.create_index(key, unique=True, name=name, **kwargs)
    except DuplicateKeyError:
        print(f"  WARNING: duplicate {key} values found in "
              f"'{collection.name}' - the '{name}' unique index could not be "
              f"created. Existing records were left untouched.",
              file=sys.stderr)
        collection.create_index(key, name=name + "_nonunique")


def init_database():
    """
    Connect to MongoDB, make sure every collection and index exists.
    Safe to call on every start-up.
    """
    db = get_db()

    for name in ("students", "books", "transactions", "admins", "meta",
                 "webhook_deliveries"):
        if name not in db.list_collection_names():
            db.create_collection(name)

    # --- n8n delivery queue: find due pending deliveries quickly ----------
    db.webhook_deliveries.create_index(
        [("status", ASCENDING), ("next_attempt_at", ASCENDING)],
        name="delivery_queue",
    )

    # --- unique identifiers: prevent duplicate students / books / txns ---
    _create_unique_index(db.students, "student_id", "uniq_student_id")
    _create_unique_index(db.books, "book_id", "uniq_book_id")
    _create_unique_index(db.transactions, "transaction_id", "uniq_transaction_id")
    # NOTE: the legacy schema never made ISBN unique and the old records
    # contain duplicates, so ISBN only gets a normal index (records are
    # never modified to force uniqueness). Book ID is the accession number
    # and IS unique, exactly like the original UNIQUE constraint.
    # Clean up the over-strict index an earlier build may have created.
    if "uniq_book_isbn" in db.books.index_information():
        db.books.drop_index("uniq_book_isbn")
    db.books.create_index([("isbn", ASCENDING)], name="books_isbn")

    # --- supporting indexes for the common queries ------------------------
    db.books.create_index([("name", ASCENDING)], name="books_name")
    db.books.create_index([("category", ASCENDING)], name="books_category")
    db.books.create_index([("available", ASCENDING)], name="books_available")
    db.students.create_index([("name", ASCENDING)], name="students_name")
    db.students.create_index([("active", ASCENDING)], name="students_active")
    db.transactions.create_index([("status", ASCENDING)], name="txn_status")
    db.transactions.create_index([("book_id", ASCENDING)], name="txn_book")
    db.transactions.create_index([("student_id", ASCENDING)], name="txn_student")
    db.transactions.create_index([("created_at", ASCENDING)], name="txn_created")
    db.transactions.create_index([("return_date", ASCENDING)], name="txn_return_date")

    return db


def database_ready():
    """True when MongoDB answered a ping (used by the start-up banner)."""
    try:
        get_client().admin.command("ping")
        return True
    except SystemExit:
        return False
    except PyMongoError:
        return False


if __name__ == "__main__":
    init_database()
    print(f"MongoDB ready: {config.MONGO_DB_NAME} "
          f"({len(get_db().list_collection_names())} collections)")
