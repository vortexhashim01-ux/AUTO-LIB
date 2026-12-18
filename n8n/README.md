# AUTOLIB → n8n workflow

`autolib-library-events.json` is an importable n8n workflow for the AUTOLIB
Flask application. It receives every event on one webhook and sends the
matching email.

## What it does

```
AUTOLIB POST /webhook/autolib/library-events
        │
        ▼
Webhook (Header Auth, responds 200 immediately)
        ▼
Validate & Normalize  ── invalid ──► Invalid Payload (no email)
        ▼
Remove Duplicates (by event:transaction_id)
        │ duplicate
        ▼
Route Event
 ├── BOOK_ISSUED          → student email (CC/BCC librarian)
 ├── BOOK_RETURNED        → student email (CC/BCC librarian)
 ├── BOOK_OVERDUE         → librarian email
 ├── DAILY_LIBRARY_REPORT → librarian email
 ├── BOOK_ADDED           → librarian email
 └── STUDENT_ADDED        → librarian email
        ▼
Send Email (3 tries, 5 s apart)
```

The app validates issue/return/daily payloads before sending, retries 5xx
responses up to three times, and never lets an n8n failure roll back a
library transaction.

## Import

1. In n8n: **Workflows → Add workflow → Import from File**, choose
   `n8n/autolib-library-events.json`.
2. Open the **AUTOLIB Webhook** node and create a **Header Auth** credential:
   - Name: `Authorization`
   - Value: `Bearer <N8N_WEBHOOK_TOKEN from .env>`

   Copy the token from `.env` exactly. The app sends
   `Authorization: Bearer <token>` by default.
3. Open **Send Email** and create/select an **SMTP** credential:
   - Host: `smtp.gmail.com`
   - Port: `587`
   - User: `shaik7hashim7@gmail.com`
   - Password: the Gmail App Password (remove the spaces)
   - SSL/TLS: enabled
4. Check `fromEmail` in **Send Email** matches the SMTP account.
5. Change the librarian address in the **Build Overdue / Daily / Book Added /
   Student Added** nodes if `shads7215@gmail.com` is not the right recipient.
6. **Activate** the workflow. The production URL must be:

   `https://workflowwww.app.n8n.cloud/webhook/autolib/library-events`

## Test without sending an email

An unknown event is rejected by validation, so it sends nothing:

```powershell
$token = (Get-Content .env | Where-Object { $_ -match '^N8N_WEBHOOK_TOKEN=' }) -replace '^N8N_WEBHOOK_TOKEN=', ''
Invoke-RestMethod -Method Post `
  -Uri 'https://workflowwww.app.n8n.cloud/webhook/autolib/library-events' `
  -Headers @{ Authorization = "Bearer $token" } `
  -ContentType 'application/json' `
  -Body '{"event":"PING","transaction_id":"TEST-1"}'
```

Expected: HTTP 200 and **no** email. A wrong token returns
`403 Authorization data is wrong!`; an inactive workflow or wrong path
returns 404.

Then trigger a real event from AUTOLIB (add a test book, issue a test book,
or click **Send Daily Report**) and check **Executions** in n8n.

## Idempotency

`Remove Duplicates` stores `event:transaction_id` in the node's static data
(10,000 entries) and drops repeats. To reset it, temporarily add a
`Remove Duplicates` node with operation **Clear Deduplication History**
(scope: node), run it once, then delete it.

Because the workflow responds `200` before sending the email, a failed email
appears as a failed execution in n8n but is not retried by AUTOLIB. Check
**Executions** regularly; the Email node already retries three times.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `403 Authorization data is wrong!` | Header Auth value must be exactly `Bearer <token>`, matching `.env`. Re-save the credential. |
| `404` | Workflow is not **Active**, or the path is not `autolib/library-events`. |
| No email, execution succeeds | SMTP credential, From address, or Gmail App Password is wrong. |
| Gmail `535 authentication failed` | Use a 16-character App Password, not the normal account password. |
| Duplicate email suppressed | That `transaction_id` was already processed. Clear the dedupe history if needed. |
| Event marked failed in AUTOLIB | `403/404` are terminal by design; fix the n8n side, then trigger a new event. |

## Event fields

See the contract in `automation.py`. `BOOK_OVERDUE` has **no student email**
and `DAILY_LIBRARY_REPORT` has **counts only**; the workflow reflects that by
notifying the librarian for those events.
