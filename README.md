# HI BRUHHH 
1)open terminal (or) cmd,<br>
2)choose path or type (cd AUTOLIB)<br>
3)then type -> python app.py<br>
server will start and you could use AUTOLIB

# AUTOLIB — College Library Management & Workflow Automation System

AUTOLIB is a complete college library management application built with
**HTML5 + CSS3 + Python (Flask) + MongoDB + n8n webhooks**.

It lets librarians manage books and students, issue and return books, track
overdue loans, import/export records, view live statistics, and send structured
events to an **n8n** workflow for notifications and reports.

---

## Quick Start (this PC — already set up)

> **The database error "MONGODB CONNECTION ERROR / WinError 10061" means the
> local MongoDB server is not running.** AUTOLIB itself is configured correctly
> in `.env`; it connects to MongoDB at `mongodb://127.0.0.1:27017/`.
> Start MongoDB first (or reboot / sign in again — it auto-starts), then start
> the app.

### 1. Start MongoDB (local server)

MongoDB runs from `%LOCALAPPDATA%\AUTOLIB\mongodb` on port `27017` with its
data in `%LOCALAPPDATA%\AUTOLIB\mongodb\data`.

**Automatic:** a startup shortcut
`%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\AUTOLIB-MongoDB.vbs`
starts MongoDB hidden every time you sign in to Windows.

**Manual (if it is not running):**

```powershell
wscript "$env:LOCALAPPDATA\AUTOLIB\mongodb\start-mongodb.vbs"
```

Or in Command Prompt:

```cmd
wscript "%LOCALAPPDATA%\AUTOLIB\mongodb\start-mongodb.vbs"
```

Verify it is running:

```powershell
Test-NetConnection 127.0.0.1 -Port 27017      # TcpTestSucceeded should be True
python database.py                             # should print: MongoDB ready: autolib (6 collections)
```

### 2. Start the Flask app

```powershell
cd E:\COLLEGE\AUTOLIB
python -m pip install -r requirements.txt
python -m pip install openpyxl reportlab python-docx xlrd
python app.py
```

Then open **http://localhost:5000** (or `http://127.0.0.1:5000`).

Log in with any of the three authorized email/password pairs configured in
`.env` (`USER_1_EMAIL` / `USER_1_PASSWORD`, `USER_2_...`, `USER_3_...`).
There is **no registration page** — only those three accounts can log in.

> If `python` is not recognized, install Python 3.10+ from python.org and tick
> "Add Python to PATH", or use the `py` launcher instead of `python`.

---

## Prerequisites

| Requirement | Notes |
|---|---|
| Python 3.10+ (this PC: 3.13) | `python --version` |
| MongoDB server | Local MongoDB 8.x (already in `%LOCALAPPDATA%\AUTOLIB\mongodb`) **or** a MongoDB Atlas cluster |
| Internet (optional) | Only needed for n8n webhooks / Atlas |

### Python packages

`requirements.txt` installs:

```text
Flask, pymongo, python-dotenv, requests, tzdata, pdfplumber, PyMuPDF
```

Import / export features also use these extra packages (already installed on
this PC, run the second command on a fresh machine):

```powershell
python -m pip install openpyxl reportlab python-docx xlrd
```

Check everything at once:

```powershell
python -c "import flask, pymongo, dotenv, requests, pdfplumber, fitz, openpyxl, reportlab, docx, xlrd; print('All imports OK')"
```

---

## MongoDB Setup Details

### Option A — Local MongoDB on this PC (current configuration)

- Binary: `%LOCALAPPDATA%\AUTOLIB\mongodb\bin\mongod.exe`
- Data: `%LOCALAPPDATA%\AUTOLIB\mongodb\data`
- Log: `%LOCALAPPDATA%\AUTOLIB\mongodb\mongod.log`
- Start script: `%LOCALAPPDATA%\AUTOLIB\mongodb\start-mongodb.vbs`
- Auto-start shortcut: Startup folder → `AUTOLIB-MongoDB.vbs`
- Connection string in `.env`:

  ```env
  MONGO_URI=mongodb://127.0.0.1:27017/
  MONGO_DB_NAME=autolib
  ```

- `.env` is the single source of truth. Editing it and restarting the app (or
  simply re-logging in) applies the new values.

**Stop MongoDB (optional, clean shutdown):**

```powershell
python -c "from pymongo import MongoClient; MongoClient('mongodb://127.0.0.1:27017/').admin.command('shutdown')"
```

**Is MongoDB installed as a Windows service instead?**

```powershell
Get-Service MongoDB
net start MongoDB        # run PowerShell as Administrator if the service is stopped
```

### Option B — MongoDB Atlas (cloud)

1. Create a free cluster at https://www.mongodb.com/atlas
2. Create a database user
3. In **Network Access**, allow your current IP (or `0.0.0.0/0` for testing)
4. Copy the connection string and put it in `.env`:

   ```env
   MONGO_URI=mongodb+srv://USER:PASSWORD@cluster0.xxxxx.mongodb.net/?retryWrites=true&w=majority
   MONGO_DB_NAME=autolib
   ```

5. Restart `python app.py`.

### Transactions / replica set note

- Book issue, return and import operations run inside a real **MongoDB
  transaction** when the server supports it (Atlas or a replica set).
- On a **standalone** local server, AUTOLIB logs a harmless informational
  message and automatically falls back to atomic single-document updates, so
  every feature still works and records stay consistent.
- To enable transactions locally, run `mongod` with `--replSet rs0` and
  initiate the set once (`rs.initiate()` via mongosh / Compass). This is
  optional.

---

## Configuration (`.env`)

All settings live in **`.env`** in the project root — never in Python files,
HTML, CSS or JavaScript. `.env` is git-ignored and contains real credentials.
`.env.example` is the safe template with placeholders.

```powershell
cd E:\COLLEGE\AUTOLIB
copy .env.example .env      # only on a fresh checkout (cmd; PowerShell: Copy-Item)
```

| Variable | What it does |
|---|---|
| `MONGO_URI` | MongoDB connection string (`mongodb://127.0.0.1:27017/` for local, `mongodb+srv://...` for Atlas) |
| `MONGO_DB_NAME` | Database name — keep `autolib` |
| `SECRET_KEY` | Long random string used to sign session cookies (16+ chars). Generate with `python -c "import secrets;print(secrets.token_hex(32))"` |
| `USER_1_EMAIL` / `USER_1_PASSWORD` | Authorized account 1 |
| `USER_2_EMAIL` / `USER_2_PASSWORD` | Authorized account 2 |
| `USER_3_EMAIL` / `USER_3_PASSWORD` | Authorized account 3 |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM_EMAIL` | Used by your n8n Email node, not directly by Flask |
| `LIBRARIAN_CC_EMAIL` / `LIBRARIAN_BCC_EMAIL` | Librarian copies added to student notification emails |
| `N8N_WEBHOOK_URL` | n8n webhook URL. Leave empty to run without n8n |
| `N8N_WEBHOOK_TOKEN` | Shared secret sent to n8n (never logged or displayed) |
| `N8N_WEBHOOK_TOKEN_HEADER` | Header name for the token (default `Authorization`) |
| `N8N_WEBHOOK_TOKEN_PREFIX` | Prefix sent before the token (e.g. `"Bearer "` — keep quotes) |
| `N8N_TIMEOUT` | Webhook HTTP timeout in seconds (default `15`) |
| `APP_NAME`, `APP_ENV`, `APP_HOST`, `APP_PORT` | Flask app name, environment, bind host and port |
| `TIMEZONE` | Timezone for timestamps (default `Asia/Kolkata`) |

If a required value is missing or still a placeholder, the application stops at
start-up with a clear message listing exactly what to fix and where.

### Changing an authorized account

1. Edit `USER_n_EMAIL` / `USER_n_PASSWORD` in `.env`
2. Save the file
3. Restart Flask (`Ctrl+C`, then `python app.py`) — or simply log in again
4. Old credentials stop working; new ones apply

Emails are trimmed and lower-cased before comparison. Passwords are compared as
SHA-256 digests in constant time; clear-text passwords are never stored in
memory, logged or returned.

---

## Database (MongoDB)

One shared database (`autolib` by default) for all three accounts — the logged-in
email only decides *who* is authenticated, never *which* data is shown.

| Collection | Purpose |
|---|---|
| `students` | Student records (unique `student_id` / roll number) |
| `books` | Book catalogue (unique `book_id` accession number; normal index on `isbn`) |
| `transactions` | Issue/return history (unique `transaction_id`) |
| `admins` | Legacy admin rows preserved by the SQLite migration |
| `meta` | Migration markers and bookkeeping documents |
| `webhook_deliveries` | Persistent n8n delivery queue (pending/sending/success/failed) |

- Unique indexes prevent duplicate students, books and transactions.
- Indexes on frequent queries (name, category, availability, status, dates).
- Issue/return use atomic conditional updates plus MongoDB transactions when
  available.
- Nothing is ever dropped or truncated automatically.

### Migrating the old SQLite data

`database/autolib.db` is opened **read-only** and is never modified or deleted.

- The migration runs automatically the first time the app starts with MongoDB
  configured and no migration marker present.
- Manual run:

```powershell
python migrate_sqlite_to_mongo.py            # normal run
python migrate_sqlite_to_mongo.py --force    # re-copy even if already migrated
```

Every record uses `$setOnInsert` upserts, so existing MongoDB data is never
overwritten and re-running is always safe.

---

## Features

### Authentication
- Exactly three email/password accounts from `.env`; no public registration
  (`/setup` is disabled)
- Backend-only validation, normalized emails, constant-time hash comparison
- Session-based login, protected routes, logout, secure cookie settings,
  CSRF token on every state-changing form

### Dashboard (all numbers come from MongoDB)
- Total Books, Available Books, Issued Books, Total Students, Overdue Books,
  Returned Today
- Recent transactions, recently added books, recently issued/returned lists
- Overdue list, quick actions, category statistics, clickable cards
- Daily report page (`/reports/daily`) and "Send Daily Report" action

### Book Management
- Add / view / edit / delete / search / filter books
- Filters: category, availability, free-text search (name, author, Book ID, ISBN)
- Fields: Book ID, Book Name, Author, ISBN, Category, Condition
  (New/Good/Damaged), Available status, Issue Date, Return Date, Description
- Unique Book ID enforced on the backend; ISBN stored as text
- Book detail page with complete borrowing history
- Safe deletion: books with borrowing history or active issues cannot be deleted

### Student Management
- Add / view / edit / delete / search students
- Fields: Student ID, Name, Department, Year, Section, Email, Phone
- Duplicate Student IDs prevented
- Students with borrowing history are **deactivated** instead of deleted, so
  history is never destroyed
- Per-student borrowing history page

### Issue / Return / Overdue
- Issue: pick student → pick available book → issue date → expected return date
- Manual student/book entry works; "Find Existing Student/Book" lookups by ID
  or name auto-fill details, all editable
- Editing a displayed book never creates a duplicate; existing records are
  reused and updated in place
- Availability re-checked atomically at confirm time (two librarians cannot
  issue the same book)
- Return: search active transactions, record actual return date, restore book
  availability, block duplicate returns atomically
- Overdue page: student, book, dates, overdue days, colour-coded, optional
  "Send Overdue Notifications"

### Light & Dark themes
- Theme toggle in header and login page; choice persisted in `localStorage`

### Import / Export
- **PDF inventory import**: upload college inventory PDF, preview, edit, confirm
- **Universal import** (`/import/students`, `/import/books`): Excel (`.xlsx`,
  `.xls`), CSV, PDF, Word (`.docx`), JSON — automatic column mapping, mandatory
  preview, duplicate detection, safe batch insert
- **Export** (`/export/<section>`): Excel, PDF, Word, JSON downloads (read-only)
- **Safe record deletion** endpoint (`/records/delete`)

### n8n automation (optional)
- Events: `BOOK_ADDED`, `BOOK_ISSUED`, `BOOK_RETURNED`, `BOOK_OVERDUE`,
  `STUDENT_ADDED`, `DAILY_LIBRARY_REPORT`
- Failed deliveries are queued in MongoDB (`webhook_deliveries`) and retried;
  failures never crash the app or undo a database write

---

## Configuring the n8n Webhook

1. Build your workflow in n8n and add a **Webhook** trigger node.
2. Copy the **Production/Test URL**.
3. Set it in `.env`:

   ```env
   N8N_WEBHOOK_URL=https://your-n8n-instance.com/webhook/your-hook-name
   ```

4. For authentication, set `N8N_WEBHOOK_TOKEN` in `.env` and use the same value
   in the n8n Webhook node's Header Auth credential. The outgoing header is
   `<N8N_WEBHOOK_TOKEN_HEADER>: <N8N_WEBHOOK_TOKEN_PREFIX><N8N_WEBHOOK_TOKEN>`.
5. Restart `python app.py`. The sidebar indicator turns green ("n8n connected")
   when a URL is configured.

Leave `N8N_WEBHOOK_URL` empty to run completely offline without n8n.

---

## Running the App

```powershell
cd E:\COLLEGE\AUTOLIB
$env:FLASK_APP = "app.py"      # optional
python app.py
```

Expected output:

```text
=======================================================
  AUTOLIB - College Library Management System
=======================================================
  MongoDB         : autolib (mongodb://127.0.0.1:27017/)
  Accounts        : 3 authorized users (from .env)
  n8n integration : ENABLED / disabled (webhook not set)
  Delivery queue  : MongoDB 'webhook_deliveries' (pending events resume after restart)
  Open            : http://localhost:5000
=======================================================
```

Press `Ctrl+C` to stop. Restart after editing `.env` (credentials also reload
on the next login without restart).

---

## Testing

Start the app first (`python app.py`) in another terminal, then:

```powershell
python test_app.py             # auth, books, students, issue/return, overdue
python test_automation.py      # n8n webhook tests
python test_modifications.py   # behaviour regression tests
python test_pdf_import.py      # PDF import tests
python test_routes.py          # route + static asset smoke test
```

> The tests exercise the live local database and some create/delete temporary
> records. Back up `%LOCALAPPDATA%\AUTOLIB\mongodb\data` first if you are
> testing against important data.

---

## Troubleshooting — Every Common Error

### 1. `AUTOLIB - MONGODB CONNECTION ERROR` / `[WinError 10061] No connection could be made`

**Cause:** MongoDB is not running (most common) or is on another port/host.

**Fix:**

```powershell
wscript "$env:LOCALAPPDATA\AUTOLIB\mongodb\start-mongodb.vbs"
Start-Sleep 3
python database.py
```

- Still failing? Check the log: `%LOCALAPPDATA%\AUTOLIB\mongodb\mongod.log`
- Check port: `Test-NetConnection 127.0.0.1 -Port 27017` must show
  `TcpTestSucceeded : True`
- Check no other program uses 27017: `Get-NetTCPConnection -LocalPort 27017`
- If using a Windows service: `Get-Service MongoDB` then
  `Start-Service MongoDB` (as Administrator).
- Verify `MONGO_URI` and `MONGO_DB_NAME` in `.env` have no typos or extra spaces.
- Check the auto-start file exists:
  `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\AUTOLIB-MongoDB.vbs`.
  If you copied the project to another PC, set up MongoDB there (or use Atlas)
  and update `MONGO_URI`.

### 2. `ServerSelectionTimeoutError` (Atlas)

**Cause:** IP not allowed, wrong cluster host, network blocked, or unreachable
server.

**Fix:** In MongoDB Atlas → **Network Access**, add your current IP; confirm
the cluster hostname in `MONGO_URI`; confirm internet access. For local use
check that `mongod` is running.

### 3. `Authentication failed` (MongoDB code 18)

**Cause:** Wrong username/password in `MONGO_URI`, or wrong auth database.

**Fix:** Re-copy the connection string from Atlas; URL-encode special
characters in the password; if the user was created in `admin`, add
`?authSource=admin`.

### 4. `NameResolutionError` / host not found

**Cause:** Typo in the Atlas hostname or no internet/DNS.

**Fix:** Recheck `MONGO_URI`; test with `nslookup <cluster-host>`.

### 5. `AUTOLIB - CONFIGURATION ERROR`

The app prints the exact missing/invalid values at start-up. Common causes:

- `.env` missing (copy `.env.example` to `.env`)
- `MONGO_URI`, `SECRET_KEY`, or a `USER_n_EMAIL` / `USER_n_PASSWORD` empty
- Placeholder text left in `.env` (`YOUR_USERNAME`, `CHANGE_THIS`, ...)
- `SECRET_KEY` shorter than 16 characters
- Invalid email format or the same email configured twice
- `N8N_TIMEOUT` / `APP_PORT` / `SMTP_PORT` not a number

Edit `.env`, save, and run `python app.py` again.

### 6. `ModuleNotFoundError: No module named 'flask'` (or `pymongo`, `docx`, `openpyxl`, ...)

**Fix:**

```powershell
python -m pip install -r requirements.txt
python -m pip install openpyxl reportlab python-docx xlrd
```

Make sure you run the app with the same Python that has the packages installed:
`where.exe python` / `python -m pip --version`.

### 7. `Address already in use` / port 5000 occupied

**Cause:** Another AUTOLIB instance (or another app) is already using port 5000.

**Fix:** Either open http://localhost:5000 (it may already be running), or find
and stop the old process, or change `APP_PORT` in `.env`:

```powershell
Get-NetTCPConnection -LocalPort 5000 -State Listen | Select-Object OwningProcess
Stop-Process -Id <PID> -Force
```

### 8. Login says invalid email or password

- Use the **exact** credentials from `.env` (`USER_1_EMAIL` /
  `USER_1_PASSWORD`, etc.). Emails are case-insensitive; passwords are
  case-sensitive.
- Do not wrap values in extra quotes in `.env`.
- After editing `.env`, restart `python app.py` or log in again.
- Clear browser cookies for `localhost` if an old session confuses you.

### 9. Dashboard shows no books/students after switching database

- The app uses the database named by `MONGO_DB_NAME` in `.env` (`autolib`).
- If you changed `MONGO_URI` (e.g. from local to Atlas), the new database is
  empty until data is imported or migrated.
- To re-copy the legacy SQLite records:
  `python migrate_sqlite_to_mongo.py --force` (never overwrites existing
  records).

### 10. `WARNING: duplicate ... values found ... unique index could not be created`

Existing records already contain duplicates. AUTOLIB leaves your data untouched
and creates a non-unique index instead. No action required unless you want to
clean the duplicates manually.

### 11. Transactions unavailable / fallback message

`MongoDB transactions unavailable on this server - falling back to atomic
single-document updates.` This is informational and not an error. Local
standalone MongoDB works fine. To get full multi-document transactions, use
MongoDB Atlas or run local MongoDB as a single-node replica set
(`--replSet rs0`).

### 12. n8n events are not arriving

- Confirm `N8N_WEBHOOK_URL` in `.env` is the exact Production/Test URL.
- If n8n uses header authentication, check `N8N_WEBHOOK_TOKEN`,
  `N8N_WEBHOOK_TOKEN_HEADER`, and `N8N_WEBHOOK_TOKEN_PREFIX` (quotes included in
  `.env`, e.g. `N8N_WEBHOOK_TOKEN_PREFIX="Bearer "`).
- n8n Cloud workflows must be **Active** to use the production URL.
- Failed events stay queued in MongoDB `webhook_deliveries` and are retried
  automatically after restart; the rest of the app works even when n8n is down.

### 13. PDF / Excel / Word import or export fails

- Install the extra packages:
  `python -m pip install openpyxl reportlab python-docx xlrd`.
- Scanned image-only PDFs cannot be read (no OCR) — use a text-based file or
  Excel/CSV.
- Use the provided templates/column names where possible; the import preview
  lets you remap columns if auto-detection is wrong.

### 14. Database reset / backup

- Data lives in `%LOCALAPPDATA%\AUTOLIB\mongodb\data` (do not copy this folder
  while MongoDB is running).
- The old SQLite backup at `database/autolib.db` is never modified.
- To start fresh, stop MongoDB, move the `data` folder aside, restart MongoDB,
  then run the app (migration will recreate data from the legacy SQLite file).

---

## Project Structure

```text
AUTOLIB/
├── app.py                      # Flask routes & business logic (MongoDB queries)
├── MAIN.py                     # .env loading, validation, all configuration
├── database.py                 # PyMongo connection, indexes, transactions, helpful errors
├── automation.py               # n8n webhook integration & delivery queue
├── migrate_sqlite_to_mongo.py  # safe one-time SQLite -> MongoDB migration
├── pdf_import.py               # PDF inventory extraction
├── smart_import.py             # universal import mapping/validation
├── import_extract.py           # Excel/CSV/PDF/Word/JSON extraction
├── import_routes.py            # /import blueprint
├── export_service.py           # Excel/PDF/Word/JSON export builder
├── export_routes.py            # /export blueprint
├── delete_routes.py            # safe record deletion blueprint
├── .env                        # REAL credentials (git-ignored, never commit)
├── .env.example                # template with placeholders
├── .gitignore
├── requirements.txt
├── database/
│   ├── autolib.db              # legacy SQLite file, kept as a read-only backup
│   └── autolib.db.bak
├── templates/                  # Jinja2 HTML templates
│   ├── base.html               # Sidebar layout, theme toggle, flashes
│   ├── login.html
│   ├── dashboard.html
│   ├── books.html / add_book.html / edit_book.html / book_detail.html
│   ├── students.html / add_student.html / edit_student.html / student_detail.html
│   ├── issue_book.html / issued_books.html
│   ├── return_book.html / returned_books.html
│   ├── overdue_books.html
│   ├── import_*.html / export controls in section pages
│   └── 404.html
├── static/
│   └── css/style.css           # Full design system + light/dark themes
├── n8n/                        # n8n workflow assets
├── test_app.py                 # end-to-end feature tests
├── test_automation.py          # n8n webhook tests
├── test_modifications.py       # behaviour regression tests
├── test_pdf_import.py          # PDF import tests
├── test_routes.py              # route / static asset smoke test
└── README.md
```

---

## Limitations

- Single physical copy per Book ID (no multi-copy holdings); `quantity` /
  `available_copies` are stored for imported inventories.
- Session-based login; no role/permission tiers (all three accounts are equal).
- "Issue Date / Return Date" on the book form are reference fields only —
  real dates are stored per transaction.
- n8n delivery method (email/WhatsApp/etc.) must be configured inside n8n;
  AUTOLIB only posts JSON.
- Overdue detection runs on page load; `BOOK_OVERDUE` fires only when you click
  the notify button (n8n can schedule its own cron-based checks too).
- Scanned/image-only PDFs are not OCR-processed.
- Set a strong `SECRET_KEY` in `.env` for production and never commit `.env`.
