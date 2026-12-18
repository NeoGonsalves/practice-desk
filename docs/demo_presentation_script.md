# Practice Desk: Project Explanation and Demo Script

This document is a presentation guide based on the repository's current code, README, design notes, and saved test logs. It distinguishes implemented features from planned features so the demo does not overstate what the prototype can do.

## 1. Project in one minute

Practice Desk is a prototype for accounting practices that need to store client documents safely and ask questions about those documents. Its design separates firms (tenants), members, client workspaces, documents, and processing jobs. The server checks firm membership and workspace assignment before serving protected resources. File intake validates the actual file type, enforces size and workspace limits, computes a content hash for deduplication, stores the file, and creates a queued job.

The intended complete product would process PDFs and images in the background, extract and index their contents, and answer questions with evidence and page citations. The current repository implements the access-control and intake foundations plus PostgreSQL job-claim/recovery primitives. A separate, intentionally narrow local demo processes one selectable-text PDF and answers simple questions with page citations. The general API upload path does not yet advance documents from `QUEUED` to `READY`.

## 2. What “agents” did I make?

There are no autonomous AI agents in this project. It is a conventional Python application organized into modules and services. In a presentation, call these **components** or **processing stages**, not AI agents:

| Component | Role |
| --- | --- |
| FastAPI routes (`src/api/`) | Signup/login and workspace, upload, document, citation, and export API operations. |
| Authentication and authorization (`src/auth/`, `src/db/repository.py`) | Session/CSRF checks and firm, role, and workspace scoping. |
| Intake (`src/ingest/service.py`) | Magic-byte checks, limits, storage, SHA-256 deduplication, and queued document/job records. |
| Job state machine (`src/jobs/state_machine.py`) | Allowed state changes and lease-fenced writes. |
| Job worker primitives (`src/jobs/worker.py`) | PostgreSQL job claiming, concurrency slots, fairness selection, and OCR-availability claim guard. This is not yet a full document-processing worker. |
| Recovery primitives (`src/jobs/recovery.py`) | Expired-lease reclaim behavior. The orphan file sweeper is not implemented. |
| Local demo (`worker/demo.py`) | A demo-only selectable-text PDF path: intake, text extraction, simple line indexing, and lexical answer with a page citation. |

The planned future pipeline is: upload → validate/store → queued job → claim with a lease → extract/OCR → validate structured output → publish index → answer using retrieved passages and citations. Several stages after job claiming remain incomplete, as listed below.

## 3. How the implemented project works

### Normal API intake path

1. A user signs up or logs in; the server creates/checks a firm membership and session.
2. The user creates or selects a client workspace. Accountants must be assigned to a workspace.
3. The user uploads a PDF, PNG, or JPEG. The API checks magic bytes rather than trusting the supplied filename or MIME header, applies configured limits, and writes the file into firm/workspace-scoped storage.
4. The service hashes the bytes and deduplicates within the workspace. A successful new upload creates a document and job with `QUEUED` status and returns identifiers promptly.
5. The implemented job primitives can claim jobs using database locks and slots, attach a lease, fence writes by owner/version/status, and reclaim expired leases. There is no general worker loop to complete extraction and indexing for ordinary API uploads, so they remain queued.

### Local demo path

`worker.demo` is separate from the general API processing path. It uses the normal intake service, then a demo-specific processor for a selectable-text PDF. It extracts page text, makes simple line-level searchable content, marks the demo document ready, and prints the best lexical match with a document/page citation. It uses local SQLite by default and creates a synthetic demo firm/workspace. It is not OCR, a production search system, or an authenticated chat interface.

## 4. What is implemented and what remains

### Implemented foundations

- Signup/login, firm membership, workspace assignment, CSRF protection, and server-side tenant scoping.
- Secure PDF/PNG/JPEG intake checks, configured limits, workspace quotas, SHA-256 deduplication, and queued jobs.
- PostgreSQL claim primitives: global and per-firm slots, firm-first round-robin candidate selection, OCR availability claim guard, lease fencing, stale-write handling, and expired-lease reclaim.
- A local demonstration for one selectable-text PDF with a cited answer.

### Known incomplete work

- Retryable and terminal failure handlers and bounded manual retry.
- A general worker that processes API-created jobs.
- OCR classification and OCR execution for scanned pages; handwriting handling.
- Structured extraction/validation, indexing publication, general search and chat.
- Orphan-file sweeper and composite foreign keys between jobs/documents and attempts/jobs.
- Deployed URL and screen recording.

Do not present the local CLI demo as proof that all of the complete pipeline or the required live demo scenarios are implemented.

## 5. Testing performed and results

### Test scope

The repository has 38 collected automated test cases in the latest full-suite log: 20 Phase 2 access/intake tests and 18 Phase 3 job tests. The numbered behavior references in the plan are not the same thing as a count of pytest functions; use the pytest totals below when reporting test counts.

### Recorded results

| Run | Result | What it establishes |
| --- | --- | --- |
| Phase 2 final suite | 20 passed in 50.29s | All 20 Phase 2 tests passed in that run. |
| Three Phase 2 stability runs | 20 passed each (41.26–42.46s) | The Phase 2 suite was repeated three times successfully on PostgreSQL. |
| Phase 3 step 1 targeted tests | 3 passed | Targeted state-transition/fenced-write/reclaim tests passed. |
| Phase 3 step 1 full suite | 23 passed, 15 failed | Phase 3 tests for features not yet implemented remained red at that stage. |
| Phase 3 step 2 targeted tests | 4 passed | Targeted claim, OCR guard, restart/claim, and fairness cases passed. |
| Phase 3 tests 26 and 29 repeated | 10 runs; each run passed 2 tests | Contention/fairness target tests passed on each of ten recorded repetitions. |
| Latest full suite (`out/phase3-step2-full-suite.log`) | **28 passed, 10 failed** in 52.60s | All 20 Phase 2 cases and 8 Phase 3 cases passed; remaining Phase 3 features are incomplete. |
| Latest standalone access-control attempt (`out/access-control-final.log`) | **11 setup errors** | PostgreSQL was unavailable at `localhost:5432`; this is an environment/setup failure, not a new assertion failure. Access-control tests had passed in the latest full-suite run. |

The ten failures in the latest full suite are the expected unimplemented Phase 3 behaviors:

| Test reference | Missing behavior |
| --- | --- |
| 17, 18, 23 | Automatic retry/failure handling and bounded manual retry. |
| 25 | Atomic index publication. |
| 27 | Orphan temporary-file sweeper. |
| 28, 30 | OCR classification/bounce handling. |
| 31 | Stable target index version. |
| 32, 33 | Composite foreign-key constraints. |

### Lint and test commands

The README records that both repository lint checks passed after adding the local demo:

```powershell
.\.venv\Scripts\ruff.exe check .
.\.venv\Scripts\ruff.exe format --check .
```

To run the access-control suite, PostgreSQL must be available first:

```powershell
docker compose up -d postgres
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$practiceDeskPytestTmp = Join-Path $env:TEMP 'practice-desk-pytest'
.\.venv\Scripts\pytest.exe -q -p no:cacheprovider --basetemp=$practiceDeskPytestTmp tests\test_access_control.py
```

The full suite command is the same without the final `tests\test_access_control.py` argument. PostgreSQL is required for integration and concurrency tests; SQLite is used by the local CLI demo.

## 6. Demo setup and commands

Run these commands from the repository root in PowerShell. The current demo needs the project virtual environment; it does not need the API server or PostgreSQL because it uses local SQLite by default.

```powershell
.\.venv\Scripts\python.exe -m worker.demo data\fixtures\04_OCR_And_Recovery\01_text_invoice.pdf --question "What is the amount due?"
```

Expected result: it prints an upload acknowledgement as `Queued`, a demo processing status as `Ready`, an answer such as `Amount due: INR 11,890.00`, and a page 1 citation. A second question can be demonstrated with:

```powershell
.\.venv\Scripts\python.exe -m worker.demo data\fixtures\04_OCR_And_Recovery\01_text_invoice.pdf --question "What is the invoice number?"
```

Expected answer: `Invoice JT-2026-014`, cited to page 1. These commands have already been run successfully and their outputs are recorded in `out/demo-e2e.log` (amount due) and the prior interactive run transcript. The script processes one question per invocation.

## 7. Spoken presentation script

### Opening (about 30 seconds)

“This is Practice Desk, a prototype for accounting firms to organize client documents and ask questions with evidence. The main design priority is tenant isolation: every protected operation is checked against the signed-in member’s firm, role, and workspace assignment. The current build demonstrates access-controlled intake and job reliability foundations, plus a narrow local text-PDF question-answer demo.”

### Explain the architecture (about 60 seconds)

“A user uploads a document into a client workspace. The API validates the file signature and limits, stores it under the firm and workspace, hashes it for duplicate detection, then creates a document and a queued job. Job claims use PostgreSQL locks and slot limits. The lease version fences stale workers so an old lease holder cannot write after reclaim. The full background extraction and indexing worker is not finished, so ordinary API uploads currently stay queued.”

“The end-to-end command I’m about to show is a demo-specific local path for selectable-text PDFs. It uses SQLite by default and is not the general API worker, OCR system, or production chat service.”

### Run the demo (about 1 minute)

Run:

```powershell
.\.venv\Scripts\python.exe -m worker.demo data\fixtures\04_OCR_And_Recovery\01_text_invoice.pdf --question "What is the amount due?"
```

Say while it runs:

“The upload is acknowledged as queued. The demo processor then extracts the selectable text, creates line-level searchable content, and changes its demo record to ready. The answer is INR 11,890, and the citation points to page 1.”

Then run:

```powershell
.\.venv\Scripts\python.exe -m worker.demo data\fixtures\04_OCR_And_Recovery\01_text_invoice.pdf --question "What is the invoice number?"
```

Say:

“For a second question, it finds invoice JT-2026-014 and again gives the page citation. This is simple lexical matching over extracted lines, so it is not a general language model and can miss questions phrased differently from the document text.”

### Explain test evidence and limits (about 45 seconds)

“The Phase 2 integration suite passed all 20 tests in three consecutive recorded runs. The latest full suite had 38 test cases: 28 passed and 10 failed. The 10 failures correspond to unfinished Phase 3 behavior: retry handling, index publication, orphan cleanup, OCR routing, stable index versioning, and composite foreign keys. Lint and format checks are recorded as passing. My standalone access-control rerun is currently blocked because PostgreSQL is not running, although those tests passed in the latest full-suite run.”

### Close (about 15 seconds)

“The strongest completed parts are workspace/firm access controls, safe file intake, deduplication, and job claim/fencing foundations. The next implementation stage is a real worker that performs extraction and indexing, followed by OCR, retry/recovery completion, search/chat, and deployment.”

## 8. Likely questions and honest answers

**Is this an AI agent system?**  
No. It is a Python/FastAPI application with database-backed modules. The current answer demo uses lexical matching and does not call an LLM.

**Can I upload a scanned PDF and get an answer?**  
Not in the current demo. The demo supports selectable-text PDFs only; OCR processing is incomplete.

**Does the Swagger upload endpoint produce a ready document?**  
It accepts and queues a valid upload. The general worker is not implemented, so the document remains queued.

**What is the test result?**  
The latest full suite is 28 passed and 10 failed out of 38. Phase 2 had 20 passed in three recorded stability runs. State the 10 known Phase 3 gaps rather than saying the entire suite is green.

**Is there a live URL?**  
No live deployment or recording is available from this workspace. This is a local command-line demonstration.

## 9. Presenter checklist

- Open a terminal at the repository root and confirm `.venv` exists.
- Use the selectable-text fixture named in the command; do not choose a scanned PDF for this demo.
- Run the amount-due command, then the invoice-number command.
- Point out the `Queued` → `Ready` output and page 1 citation.
- Explain the difference between the demo-specific processor and normal API uploads.
- State the full-suite result honestly: 28 passed, 10 failed; Phase 2: 20 passed in each of three stable runs.
- Do not claim OCR, general search/chat, all tests passing, a deployed URL, or a production-ready worker.
