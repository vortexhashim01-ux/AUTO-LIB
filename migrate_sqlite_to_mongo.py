"""
AUTOLIB - One-time, non-destructive migration: SQLite -> MongoDB

Reads the legacy SQLite database (`database/autolib.db`) and copies every
record into MongoDB.

SAFETY RULES
------------
* The SQLite file is opened READ-ONLY. It is never modified, never deleted
  and always stays on disk as a backup.
* Every record is inserted with `$setOnInsert` upserts, so re-running this
  script is safe: existing MongoDB documents are NEVER overwritten.
* Nothing is dropped, no collection is truncated, no document is removed.
* Duplicate detection happens on the natural keys (book_id / student_id /
  transaction_id), exactly like the UNIQUE constraints in the old schema.

Usage
-----
    python migrate_sqlite_to_mongo.py            # explicit run
    python migrate_sqlite_to_mongo.py --force    # re-copy even if marked done

The application also runs it automatically on start-up when the SQLite file
exists and MongoDB has not been migrated yet.
"""

import os
import sqlite3
import sys
from datetime import datetime

import MAIN as config
from database import get_db, init_database

MIGRATION_ID = "sqlite_to_mongo"
LEGACY_TABLES = ("books", "students", "transactions", "admins")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _rows(cursor):
    """All rows of a SELECT as plain dictionaries."""
    columns = [d[0] for d in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def legacy_database_exists():
    return os.path.exists(config.DATABASE_PATH)


def already_migrated(db=None):
    """True when MongoDB already records a completed migration."""
    db = db if db is not None else get_db()
    marker = db.meta.find_one({"_id": MIGRATION_ID})
    return bool(marker and marker.get("completed"))


def _open_legacy():
    """Open the legacy SQLite database strictly READ-ONLY."""
    if not legacy_database_exists():
        return None
    from urllib.parse import quote
    path = config.DATABASE_PATH.replace("\\", "/")
    uri = "file:" + quote(path, safe="/:") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn, table):
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------
def migrate(force=False, verbose=True):
    """
    Copy every legacy record into MongoDB.

    Returns a stats dict: {"migrated": {...}, "existing": {...}, "skipped": n}
    """
    def say(msg):
        if verbose:
            print(msg)

    init_database()          # make sure collections + indexes exist
    db = get_db()

    if already_migrated(db) and not force:
        say("MongoDB migration marker already present - nothing to do.")
        return {"migrated": {}, "existing": {}, "skipped": 0,
                "already_migrated": True}

    conn = _open_legacy()
    if conn is None:
        say(f"No legacy database at {config.DATABASE_PATH} - nothing to migrate.")
        db.meta.update_one(
            {"_id": MIGRATION_ID},
            {"$set": {"completed": True,
                      "source": None,
                      "migrated_at": datetime.now().isoformat(timespec="seconds"),
                      "note": "no legacy SQLite database found"}},
            upsert=True,
        )
        return {"migrated": {}, "existing": {}, "skipped": 0,
                "already_migrated": False}

    stats = {"migrated": {}, "existing": {}, "skipped": 0}
    try:
        say("-" * 66)
        say("AUTOLIB - SQLite -> MongoDB migration (read-only on SQLite)")
        say("-" * 66)

        # ---- books ------------------------------------------------------
        if _table_exists(conn, "books"):
            migrated = existing = 0
            for row in _rows(conn.execute("SELECT * FROM books")):
                doc = dict(row)
                doc.pop("id", None)                 # SQLite rowid is meaningless
                doc.setdefault("quantity", 1)
                doc.setdefault("available_copies",
                               1 if doc.get("available", 1) else 0)
                res = db.books.update_one(
                    {"book_id": doc["book_id"]},
                    {"$setOnInsert": doc},
                    upsert=True,
                )
                if res.upserted_id:
                    migrated += 1
                else:
                    existing += 1
            stats["migrated"]["books"] = migrated
            stats["existing"]["books"] = existing
            say(f"  books         : {migrated} copied, {existing} already present")

        # ---- students ---------------------------------------------------
        if _table_exists(conn, "students"):
            migrated = existing = 0
            for row in _rows(conn.execute("SELECT * FROM students")):
                doc = dict(row)
                doc.pop("id", None)
                res = db.students.update_one(
                    {"student_id": doc["student_id"]},
                    {"$setOnInsert": doc},
                    upsert=True,
                )
                if res.upserted_id:
                    migrated += 1
                else:
                    existing += 1
            stats["migrated"]["students"] = migrated
            stats["existing"]["students"] = existing
            say(f"  students      : {migrated} copied, {existing} already present")

        # ---- transactions ------------------------------------------------
        if _table_exists(conn, "transactions"):
            migrated = existing = 0
            for row in _rows(conn.execute("SELECT * FROM transactions")):
                doc = dict(row)
                doc.pop("id", None)
                res = db.transactions.update_one(
                    {"transaction_id": doc["transaction_id"]},
                    {"$setOnInsert": doc},
                    upsert=True,
                )
                if res.upserted_id:
                    migrated += 1
                else:
                    existing += 1
            stats["migrated"]["transactions"] = migrated
            stats["existing"]["transactions"] = existing
            say(f"  transactions  : {migrated} copied, {existing} already present")

        # ---- admins (kept for the record; login now comes from .env) -----
        if _table_exists(conn, "admins"):
            migrated = existing = 0
            for row in _rows(conn.execute("SELECT * FROM admins")):
                doc = dict(row)
                doc.pop("id", None)
                res = db.admins.update_one(
                    {"$or": [{"email": doc.get("email", "")},
                             {"username": doc.get("username", "")}]},
                    {"$setOnInsert": doc},
                    upsert=True,
                )
                if res.upserted_id:
                    migrated += 1
                else:
                    existing += 1
            stats["migrated"]["admins"] = migrated
            stats["existing"]["admins"] = existing
            say(f"  admins        : {migrated} copied, {existing} already present")

        db.meta.update_one(
            {"_id": MIGRATION_ID},
            {"$set": {"completed": True,
                      "source": config.DATABASE_PATH,
                      "migrated_at": datetime.now().isoformat(timespec="seconds"),
                      "stats": stats}},
            upsert=True,
        )
        say("-" * 66)
        say("Migration complete. The SQLite file was NOT modified.")
        say("-" * 66)
    finally:
        conn.close()

    return stats


def auto_migrate_if_needed():
    """
    Called once at application start-up.

    Migrates automatically only when the legacy SQLite file exists and
    MongoDB has not been migrated yet - so existing records are carried over
    before the application starts using MongoDB.
    """
    if not legacy_database_exists():
        return None
    if already_migrated():
        return None
    try:
        return migrate(verbose=True)
    except SystemExit:
        raise
    except Exception as exc:                     # never block start-up
        print(f"  WARNING: automatic SQLite -> MongoDB migration failed: {exc}",
              file=sys.stderr)
        print("  Start it manually with:  python migrate_sqlite_to_mongo.py",
              file=sys.stderr)
        return None


if __name__ == "__main__":
    migrate(force="--force" in sys.argv)
