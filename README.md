# Webhook Demo

A Flask application that receives invoice emails, stores attachments and OCR results in Supabase, and exposes records for a frontend.

## Overview

This project receives incoming email data from a webhook (for example, an email provider's inbound-parse service), persists it through a Python backend, and provides read APIs for the Next.js frontend.

It currently reads fields like:

- sender
- recipient
- subject
- text content

It stores email metadata, file hashes, attachment links, and OCR output, then returns a JSON response.

## Features

- Flask-based webhook endpoint
- Accepts HTTP POST requests
- Reads standard email form fields
- Stores email and OCR records in Supabase
- Stores unique invoice files in a private Supabase Storage bucket
- Exposes authenticated list/detail APIs for frontend pages
- Can be deployed as a Vercel Python function

## Project Structure

```text
.
├── app.py
├── api/
│   └── index.py
├── requirements.txt
├── vercel.json
├── README.md
└── .venv/   # local virtual environment (optional)
```

## Local Setup

1. Create a virtual environment:

```bash
python -m venv .venv
```

2. Activate it:

Windows PowerShell:

```bash
.\.venv\Scripts\Activate.ps1
```

3. Install dependencies:

```bash
pip install -r requirements.txt
```

4. Run the app:

```bash
python app.py
```

The app runs on:

```text
http://0.0.0.0:5000 (default)
```

If PORT is set (for example in `.env`), that value is used instead.

## Webhook Endpoint

```text
POST /api/webhook/email
```

Legacy-compatible route (also supported):

```text
POST /webhook/email
```

Example form fields:

- from
- to
- subject
- text
- html

## Attachment Logging

When attachments are included in the webhook request, the app logs:

- attachment count
- attachment field name
- attachment filename
- attachment content type
- attachment size in MB

## Email, attachment, and OCR persistence

The inbound email webhook uses Supabase for persistent records and files:

1. It creates or reuses an email record, using the provider's `Message-ID` when available to make webhook retries idempotent.
2. It hashes each attachment with SHA-256. A matching hash reuses the existing attachment and OCR result; a new email-to-attachment relationship is still recorded.
3. New files are uploaded to the private Supabase Storage bucket, then their metadata is saved in `attachments`.
4. OCR text, engine, status, and processing attempt are saved in `ocr_results`.
5. Email/attachment relationships are saved in `email_attachments`, so one file can belong to multiple received emails.
6. The existing JSON and PDF demo output is still generated locally. On Vercel, that output is temporary; Supabase is the persistent record.

### Supabase setup

1. Run [`supabase/schema.sql`](supabase/schema.sql) in the empty Supabase project's SQL Editor to create the tables.
2. Set `SUPABASE_URL` and a server-side `SUPABASE_SECRET_KEY` in the local `.env` or deployment environment. The legacy `SUPABASE_SERVICE_ROLE_KEY` is also supported.
3. Keep the key server-side. Do not place it in a `NEXT_PUBLIC_` variable or browser code.
4. Set `INVOICEFLOW_API_TOKEN` to protect the records API. Next.js should call the Python API server-side with `Authorization: Bearer <token>`.
5. Optionally set `WEBHOOK_SHARED_SECRET` and configure the mail provider to send it as `X-Webhook-Secret`.

The SQL enables RLS on application tables and creates a private `invoice-files` Storage bucket. The Python backend accesses them with its server-side key. Direct browser access to the tables is not configured.

### Frontend API

List recent mail records (supports `limit` 1-100 and `offset`):

```text
GET /api/emails?limit=50&offset=0
Authorization: Bearer <INVOICEFLOW_API_TOKEN>
```

Get one email with its attachments, latest OCR result, and a short-lived signed URL for the private original file:

```text
GET /api/emails/<email-id>
Authorization: Bearer <INVOICEFLOW_API_TOKEN>
```

The detail response supports a Next.js page that shows the original invoice beside `ocr_result.raw_text`. Signed URLs expire after `SIGNED_URL_TTL_SECONDS` (default 600 seconds). Keep the API token in a server-side Next.js environment variable and proxy calls through a Next.js Route Handler; do not send the token to browser JavaScript.

List unique attachments received through email:

```text
GET /api/attachments?limit=100&offset=0
Authorization: Bearer <INVOICEFLOW_API_TOKEN>
```

Get one attachment, its latest OCR result, associated email records, and a signed file URL:

```text
GET /api/attachments/<attachment-id>
Authorization: Bearer <INVOICEFLOW_API_TOKEN>
```

The inbound endpoint remains `POST /api/webhook/email` (also available at `/webhook/email`).

## JSON + OCR + PDF Processing

The existing `processing/` package still generates a JSON and PDF summary for local demos. Set `OUTPUT_DIR` to change the local output folder. On Vercel, generated files are temporary and must not be treated as persistent records.

**Naming convention (placeholder):** `{date}_{sender}_{subject}.pdf`, e.g. `2026-11-23_John-Doe_Invoice-1042.pdf`.
Change `NAME_TEMPLATE` in `processing/naming.py` or set `PDF_NAME_TEMPLATE` in `.env`.
Fields: `date`, `time`, `timestamp`, `sender`, `recipient`, `subject`. Duplicates get `-2`, `-3`, ...

Convert an existing JSON file by hand:

```bash
python process_json.py email.json [output_dir]
```

### OCR engines

For each attachment `processing/ocr.py` tries, in order:

1. **PDF text layer** - when AI is disabled, a PDF that already has real text is read directly.
2. **AI vision API** - if `AI_PROVIDER` (`gemini`, `openai` or `anthropic`) and `AI_API_KEY` are set in `.env` (`processing/ai_ocr.py`).
3. **Tesseract** - local OCR; also the automatic fallback if the AI call fails.

The engine, JSON response, and parsed accounting fields are stored in Supabase. The `extracted_fields` column holds the parsed JSON object with vendor, document number when present, date, currency, subtotal, tax, total, category, and readable line items.

**Privacy:** with AI enabled, attachments are sent to the provider. Do not enable it for sensitive documents unless the provider's data terms allow it. AI models can occasionally misread or invent characters, so verify important figures against the original.

**Requirements:** Tesseract is only needed if you are not using the AI engine (it is still recommended as a fallback). It must be installed (`apt install tesseract-ocr` / Windows installer). `pdftoppm` (poppler) is needed to OCR scanned PDFs.

**Vercel caveat:** Vercel functions only provide temporary writable storage, so generated local JSON/PDF files do not persist. The original attachment is persisted in Supabase Storage. Local Tesseract/Poppler availability depends on the deployment runtime; configure a remote OCR provider or use a container host if those binaries are required.

## Deployment

This project includes Vercel configuration in `vercel.json` and exposes the Flask app through `api/index.py`.

After deployment, the webhook URL will be similar to:

```text
https://<your-vercel-domain>/api/webhook/email
```

## Notes

- `WEBHOOK_SHARED_SECRET` provides a simple optional webhook check. Add the selected mail provider's signature verification before production use.
- `INVOICEFLOW_API_TOKEN` protects the records API with one shared prototype token; it is not per-user authentication.
- OCR text still needs human verification against the original invoice.
