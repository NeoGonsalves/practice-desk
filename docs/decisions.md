# Architecture & Stack Decisions

## 1. Language & Web Framework
- **Choice**: Python 3.11+ with **FastAPI** (`uvicorn`).
- **Why**: FastAPI gives automatic OpenAPI contracts, Pydantic v2 validation, and native integration with Python's PDF/OCR ecosystem.

## 2. Database & Persistence
- **Choice**: **PostgreSQL (Neon free tier)** for deployed demo + **SQLite in WAL mode** (or local Postgres) for local dev/tests, accessed via **SQLAlchemy 2.0** + **Alembic**.
- **Why**:
  - Free PaaS web services use ephemeral disks; a local SQLite file would be wiped on restart/redeploy, violating the restart-survival requirement.
  - **Neon** scales to zero and cold-starts automatically on demand (~1–2s) rather than pausing after 7 days of inactivity (unlike Supabase free tier), avoiding a dead demo for reviewers.
  - A `/health` endpoint will report both DB connectivity and worker heartbeat status.

## 3. Background Job Mechanism
- **Choice**: DB-backed `jobs` table using atomic lease-with-expiry updates (`UPDATE ... WHERE ...`), run via a separate **`worker/run.py`** entrypoint on 2-process hosts/local dev, plus an optional **`ENABLE_IN_PROCESS_WORKER=true`** (`--in-process-worker`) background thread mode for single-process free-tier hosting.
- **Why**: Job state persists in Postgres/SQLite across restarts without requiring a separate Redis/RabbitMQ broker.

## 4. Text-Layer Extraction, Image Preprocessing & OCR
- **Text-layer PDFs**: **PyMuPDF (`fitz`)** for fast reading-order extraction, word/line bounding boxes, and dense table parsing. (AGPL-3.0 license; satisfied by public GitHub repo + README/service disclosure.)
- **Image preprocessing**: **Pillow** + **OpenCV (`opencv-python-headless`)** for EXIF/orientation normalization, rotation correction, and deskewing.
- **OCR**: **Tesseract** (`pytesseract` + system `tesseract-ocr` binary installed in `Dockerfile`). If the `tesseract` binary is missing, the worker marks the job `FAILED` (`failure_stage="extraction"`, `failure_reason="OCR engine unavailable"`) rather than crashing.
- **Optional Vision / Handwriting**: `ENABLE_VISION_OCR=false` by default (zero external API calls in default mode). Handwritten or ambiguous regions are flagged `NEEDS_REVIEW` with a bounding box/crop reference and documented as a limitation. External vision providers (`google-genai`) are isolated in an optional `.[vision]` extra and, if enabled, would only receive cropped handwritten regions—never full documents.

## 5. Search & Retrieval
- **Choice**: **BM25 (`rank-bm25`)** over line/clause-level chunks with parent section headers and neighboring context, scoped to `(firm_id, client_workspace_id)` and `status = 'READY'`.
- **Why**: Exact-match precision on GSTINs, invoice numbers, and legal clause terms without external embedding API dependencies.

## 6. Auth & Hashing
- **Choice**: **PyJWT** (HTTP-only cookie or Bearer token) + **`bcrypt`** directly (avoiding `passlib` due to maintenance/bcrypt-4.x incompatibilities).
