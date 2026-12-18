# Practice Desk

Practice Desk is a multi-tenant document intake prototype for accounting practices. The implemented path covers account/workspace access controls and secure PDF/image intake. It does **not yet** process uploads into searchable answers.

## Current status

### Works

- Signup, login, firm membership, workspace assignment, CSRF checks, and server-side tenant scoping.
- PDF/PNG/JPEG magic-byte validation, size/workspace limits, SHA-256 deduplication, and stored `QUEUED` document/job records.
- PostgreSQL job claim, slot caps, firm-first round-robin selection, OCR availability claim guard, lease fencing, stale-write rejection, and expired-lease reclaim.
- Tests 1–15 (Phase 2) and Phase 3 tests 16, 19–22, 24, 26, and 29 passed in the most recent full-suite run.
- A narrow local CLI demo for a selectable-text PDF: upload intake (`Queued`), one-page text extraction, page-line indexing (`Ready`), and extractive answer with document/page citation. It uses a local SQLite database by default and creates a synthetic demo firm/workspace.

### Incomplete

- **Retries:** retryable/terminal failure handlers and the bounded manual retry API are not implemented.
- **OCR:** no extraction worker, OCR classification, or OCR bounce path is implemented.
- **General extraction/indexing/search/chat:** normal API uploads remain `QUEUED`; there is no general worker or search/chat endpoint. The CLI demo supports selectable-text PDFs only and is not an OCR pipeline, production search service, or authenticated UI flow. The page citation route only serves extracted pages if they exist.
- **Recovery:** the orphan sweeper is not implemented. Composite tenant foreign keys for job-to-document and attempt-to-job are also missing.
- No live demo URL or screen recording is available. Do not treat this repository as demonstrating upload-to-answer end to end.

The latest full suite run reported **28 passed, 10 failed**. Remaining Phase 3 failures are retry handling (tests 17, 18, 23), atomic index publication (25), orphan sweeping (27), OCR classification/bounce (28, 30), stable target index version (31), and composite foreign keys (32, 33). See [the run log](out/phase3-step2-full-suite.log). Access-control tests passed in that full run; a new standalone rerun is currently blocked because PostgreSQL is stopped and Docker Desktop is unavailable in this environment.

## Local text-PDF demo

This command demonstrates only the minimal selectable-text path. It uses the normal intake service and a demo-specific processor, creates `out/demo.db` and `out/demo-storage`, and prints the cited answer. It does not change what happens to uploads through the API.

```powershell
.\.venv\Scripts\python.exe -m worker.demo data\fixtures\04_OCR_And_Recovery\01_text_invoice.pdf --question "What is the amount due?"
```

Most recent output: upload acknowledged as `Queued`, then `Ready`; answer `Amount due: INR 11,890.00`, cited to page 1. See [demo transcript](out/demo-e2e.log). No deployed URL or screen recording is available from this workspace.

## Run locally

Requires Python 3.11+ and Docker Compose.

```powershell
python -m pip install -e ".[dev]"
docker compose up -d postgres
uvicorn src.api.main:app --reload --port 8000
```

The API provides account, workspace, upload, document status, extracted-page citation, and export routes. Upload acknowledgement is immediate; a successful upload creates a `QUEUED` document and job. There is currently no worker entry point to advance it.

## Tests and quality checks

```powershell
docker compose up -d postgres
.\.venv\Scripts\pytest.exe -q -p no:cacheprovider --basetemp="$env:TEMP\practice-desk-pytest" tests\test_access_control.py
.\.venv\Scripts\ruff.exe check .
.\.venv\Scripts\ruff.exe format --check .
```

Run the full suite with:

```powershell
.\.venv\Scripts\pytest.exe -q -p no:cacheprovider --basetemp="$env:TEMP\practice-desk-pytest"
```

Phase 3 concurrency tests require PostgreSQL. Test connection lock and statement timeouts are 5 seconds and 30 seconds. Repository-wide `ruff check .` and `ruff format --check .` both pass after the demo addition.

## Data and security

`data/fixtures/` is read-only. Never place real credentials, unredacted documents, or secrets in the repository. Uploaded content is treated as data, not instructions. The current code does not send uploads to an external API.
