# HI BRUHHH 
1)open terminal (or) cmd,<br>
2)choose path or type (cd AUTOLIB)<br>
3)then type -> python app.py<br>
server will start and you could use AUTOLIB

# AUTOLIB — College Library Management & Workflow Automation System

AUTOLIB is a complete, working college library management application built with
**HTML5 + CSS3 + Python (Flask) + MongoDB + n8n webhooks**.

It lets librarians manage books and students, issue and return books, track overdue
loans, view live statistics, and send structured events to an **n8n** workflow for
notifications and reports.

---

## Features

### Authentication (exactly three accounts, configured in `.env`)
- Only the three email / password pairs in `.env` can log in
- **No public registration** — `/setup` is disabled and no account can be created
  through the application
- Credentials are validated on the **backend only** (never in frontend JavaScript)
- Passwords are compared as SHA-256 digests with `hmac.compare_digest`
  (constant time); clear-text passwords are never stored, logged or returned
- Emails are normalized (trimmed + lower case) before comparison
- Session-based authentication, protected dashboard routes
- Logout, secure session cookie settings (HttpOnly, SameSite, 8h lifetime)
- CSRF token on every state-changing form
- Editing `.env` and restarting (or simply re-logging in) applies new credentials

### One shared database for all three users
- MongoDB is the **single central database** — one database (`autolib`) and one set
  of collections for every account
- User 1 issues a book → User 2 sees it on the dashboard → User 3 sees the
  transaction in Returned Books, immediately
- The logged-in email only decides *who* is authenticated, never *which* data is shown
- Unique indexes prevent duplicate students, books (Book ID / accession) and
  transactions; ISBNs are unique when present
- Book issue / return use atomic conditional updates inside a **MongoDB
  transaction** when the server supports one (Atlas / replica set), with an
  atomic fallback on standalone servers

### Dashboard (all numbers come from MongoDB)
- Total Books, Available Books, Issued Books, Total Students, Overdue Books, Returned Today
- Recent transactions, recently added books, recently issued, recently returned
- Overdue list, quick action buttons, book category statistics
- All dashboard cards are clickable

### Book Management
- Add / view / edit / delete / search / filter books
- Filters: category, availability, free-text search (name, author, Book ID, ISBN)
- Full registration form: Book ID, Book Name, Author, ISBN, Category (dropdown),
  Condition (radio: New/Good/Damaged), Available status (checkbox), Issue Date,
  Return Date, Description
- Book ID uniqueness enforced on the backend; ISBN stored as text
- Individual book detail page with complete borrowing history
- Safe deletion: books with borrowing history or active issues cannot be deleted

### Student Management
- Add / view / edit / delete / search students
- Fields: Student ID, Name, Department, Year, Section, Email, Phone
- Duplicate Student IDs prevented
- Students with borrowing history are **deactivated** instead of deleted, so
  history is never destroyed
- Per-student borrowing history page

### Issue / Return / Overdue
- Issue flow: pick student → pick available book → issue date → expected return date → confirm
- **Student section**: manual entry always works, optional "Find Existing Student"
- **Book section**: the Book ID dropdown still auto-fills Book Name / Author /
  Category, and all three fields are **editable**
  - New **"Find Existing Book"** dropdown option + search box: look a book up by
    Book ID or Book Name and load it from MongoDB
  - Manual entry of a book that does not exist yet registers it in `books`
    before the issue completes
  - Editing a displayed field **never** creates a duplicate book — an existing
    record is reused and updated in place
  - Availability is re-checked atomically at confirm time (two librarians can
    never issue the same book)
- Book availability flipped to *Unavailable* on issue
- Unavailable books are excluded from the issue dropdown and re-checked server-side
- Return flow: search active transactions by transaction/student/book ID or name,
  record actual return date, flip availability back when no other active copy exists
- Duplicate return processing is blocked (atomically)
- Overdue page: student, book, dates and overdue days, colour-coded, with an
  optional "send overdue notifications" action

### Light & Dark themes
- Theme toggle in the header (and on the login page)
- Light mode keeps the original design; dark mode covers backgrounds, text,
  inputs, tables, cards, badges, alerts, modals and buttons
- The choice is stored in `localStorage` and survives refreshes and re-logins
- No layout changes — the toggle is purely additive

### PDF book inventory import
- Upload the college inventory PDF, preview, edit and confirm
- Imported inside one MongoDB transaction (all rows or nothing)
- Duplicate Book IDs / ISBNs are skipped, never overwritten

### n8n Automation (optional)
- `N8N_WEBHOOK_URL` in `.env` is **empty by default**
- The app runs perfectly with no n8n connection
- Events prepared: `BOOK_ADDED`, `BOOK_ISSUED`, `BOOK_RETURNED`, `BOOK_OVERDUE`,
  `STUDENT_ADDED`, `DAILY_LIBRARY_REPORT`
- Failures are logged and **never** crash the app or undo a database transaction

---

## Project Structure

```
AUTOLIB/
├── app.py                      # Flask routes & business logic (MongoDB queries)
├── MAIN.py                     # .env loading, validation, all configuration
├── database.py                 # PyMongo connection, indexes, transactions
├── automation.py               # n8n webhook integration
├── migrate_sqlite_to_mongo.py  # safe one-time SQLite -> MongoDB migration
├── pdf_import.py               # PDF inventory extraction
├── .env                        # REAL credentials (git-ignored, never commit)
├── .env.example                # template with placeholders
├── .gitignore
├── requirements.txt
├── database/
│   └── autolib.db              # legacy SQLite file, kept as a read-only backup
├── templates/                  # Jinja2 HTML templates
│   ├── base.html               # Sidebar layout, theme toggle, flashes
│   ├── login.html
│   ├── dashboard.html
│   ├── books.html / add_book.html / edit_book.html / book_detail.html
│   ├── students.html / add_student.html / edit_student.html / student_detail.html
│   ├── issue_book.html / issued_books.html
│   ├── return_book.html / returned_books.html
│   ├── overdue_books.html
│   └── 404.html
├── static/
│   └── css/style.css           # Full design system + light/dark themes
├── test_app.py                 # end-to-end feature tests
├── test_automation.py          # n8n webhook tests
├── test_modifications.py       # behaviour regression tests
├── test_pdf_import.py          # PDF import tests
└── test_routes.py              # route / static asset smoke test
```

---

## Configuration (`.env`)

All settings live in **`.env`** in the project root — never in Python files,
HTML, CSS or JavaScript.

```bash
cd AUTOLIB
copy .env.example .env      # Windows (macOS/Linux: cp .env.example .env)
```

Then open `.env` in VS Code and fill in:

| Variable | What to enter |
|---|---|
| `MONGO_URI` | Your MongoDB connection string (Atlas `mongodb+srv://...` or local `mongodb://127.0.0.1:27017/`) |
| `MONGO_DB_NAME` | Database name — keep `autolib` |
| `SECRET_KEY` | A long random string (`python -c "import secrets;print(secrets.token_hex(32))"`) |
| `USER_1_EMAIL` / `USER_1_PASSWORD` | Authorized account 1 |
| `USER_2_EMAIL` / `USER_2_PASSWORD` | Authorized account 2 |
| `USER_3_EMAIL` / `USER_3_PASSWORD` | Authorized account 3 |
| `N8N_WEBHOOK_URL` | Your n8n webhook (optional) |
| `LIBRARIAN_CC_EMAIL` / `LIBRARIAN_BCC_EMAIL` | Librarian copies on student emails |
| `APP_PORT`, `TIMEZONE`, `APP_ENV` | Server / locale settings |

If a required value is missing, the application **stops at start-up** with a clear
message listing exactly what to fix and where.

> `.env` is listed in `.gitignore`. Never commit it. `.env.example` only ever
> contains placeholders.

### Changing an authorized account
1. Edit `USER_2_EMAIL` / `USER_2_PASSWORD` (for example) in `.env`
2. Save the file
3. Restart the Flask application (`Ctrl+C`, then `python app.py`)
4. The old credentials no longer work; the new ones do

### Starting the application

```bash
cd E:\COLLEGE\AUTOLIB
pip install -r requirements.txt
python app.py
```

Then open **http://127.0.0.1:5000** (port comes from `APP_PORT`).

---

## Migrating the old SQLite data

`database/autolib.db` is opened **read-only** and is never modified or deleted.

- The migration runs automatically the first time the app starts with MongoDB
  configured and no migration marker present
- It can also be run manually:

```bash
python migrate_sqlite_to_mongo.py            # normal run
python migrate_sqlite_to_mongo.py --force    # re-copy even if already migrated
```

Every record is inserted with `$setOnInsert` upserts, so nothing already in
MongoDB is ever overwritten and re-running is always safe.

---

## Configuring the n8n Webhook

1. Build your workflow in n8n and add a **Webhook** trigger node.
2. Copy the **Production/Test URL** it gives you.
3. Open `.env` and set:

   ```env
   N8N_WEBHOOK_URL=https://your-n8n-instance.com/webhook/your-hook-name
   ```

4. Restart `python app.py`. The sidebar indicator turns green
   ("n8n connected") when a URL is configured.

Leave it empty to run without n8n — nothing else needs changing.

### Events sent to the webhook

| Event | Fired when |
|---|---|
| `BOOK_ADDED` | A book is registered |
| `BOOK_ISSUED` | A book is issued to a student |
| `BOOK_RETURNED` | A book is returned |
| `BOOK_OVERDUE` | You click "Send Overdue Notifications" |
| `STUDENT_ADDED` | A student is registered |
| `DAILY_LIBRARY_REPORT` | You click "Send Daily Report" on the dashboard |

---

## Database (MongoDB)

| Collection | Purpose |
|---|---|
| `students` | Student records (unique `student_id` / roll number) |
| `books` | Book catalogue (unique `book_id`, unique non-empty `isbn`) |
| `transactions` | Issue/return history (unique `transaction_id`) |
| `admins` | Legacy admin rows preserved by the migration |
| `meta` | Migration markers |

Relationships: one student → many transactions, one book → many historical
transactions, at most one **active** transaction per physical book copy.
All identifiers are protected by unique indexes and all writes are parameterized
(no SQL, no injection surface).

---

## Testing

With the server running (`python app.py`) in one terminal:

```bash
python test_app.py          # auth, books, students, issue/return, overdue
python test_automation.py   # n8n webhook tests (empty URL, dead URL, HTTP 500, live endpoint)
python test_modifications.py
python test_pdf_import.py
python test_routes.py       # route + static asset smoke test
```

### Verification checklist

- [x] MongoDB connection + clear error when `MONGO_URI` is missing/invalid
- [x] Legacy SQLite records migrated without overwriting anything
- [x] Login with each of the three `.env` accounts
- [x] Unauthorized email rejected
- [x] Wrong password rejected
- [x] Changed credentials apply after restart (and on re-login)
- [x] All three accounts see the same books / students / transactions
- [x] Book lookup + automatic field filling on the issue form
- [x] Manual editing of book information (no duplicate records created)
- [x] Book issue and return (atomic, duplicate-safe)
- [x] Dashboard statistics
- [x] Light and dark themes on every page, persisted in localStorage
- [x] n8n integration and existing email CC/BCC behaviour unchanged

---

## Limitations

- Single physical copy per Book ID (no multi-copy holdings); `quantity` /
  `available_copies` are stored for imported inventories.
- Session-based login; no role/permission tiers (all three accounts are equal).
- "Issue Date / Return Date" on the book form are reference fields only —
  real dates are stored per transaction, as required.
- n8n delivery method (email/WhatsApp/etc.) must be configured inside n8n;
  AUTOLIB only posts JSON.
- Overdue detection runs on page load; the `BOOK_OVERDUE` event fires only when
  you click the notify button (n8n can schedule its own cron-based checks too).
- Set a strong `SECRET_KEY` in `.env` for production.
