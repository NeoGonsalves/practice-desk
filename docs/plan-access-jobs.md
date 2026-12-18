# Plan: Access Control (Part A) & Job State / Recovery (Part B)

> **Status**: Approved implementation plan. Phase 2 (access control and upload intake) is implemented; Phase 3 (job execution and recovery) remains pending.

## Phase Completion Record

- **Phase 2 complete**: firm/workspace access checks, auth and CSRF controls, upload magic-byte and size validation, workspace limits, byte-level workspace-scoped deduplication, atomic file storage, and intake regression coverage are implemented.
- Upload reads inspect up to eight signature bytes before buffering the rest. Supported oversized files return HTTP `413` with `FILE_TOO_LARGE`; unsupported signatures return HTTP `400` with `UNSUPPORTED_FILE_TYPE` after only the signature prefix is read. Supported uploads stop at their configured limit plus one byte.
- A storage write/rename failure removes any partial `.tmp` or final file. That immediate upload cleanup is Phase 2. The orphan sweeper that finds abandoned files after a process crash is Phase 3 recovery work; planned test 27 moves with it.
- **PostgreSQL verification**: Three consecutive full Phase 2 suite runs each pass (`20 passed, 0 failed, 0 skipped`). The concurrency test asserts both the direct test engine and API engine report `lock_timeout = 5s` and `statement_timeout = 30s`. Concurrent duplicate responses explicitly commit their read-only transaction to release the workspace row lock before returning.
- **Lint gate**: `ruff check .` and `ruff format --check .` both pass repository-wide. Ruff excludes generated `out/` files; B008 is ignored because FastAPI dependency injection intentionally uses `Depends(...)` defaults.
- **Phase 3 pending**: persistent worker claims, extraction, retry/recovery, leases, indexing, and related processing tests. The job retry route remains a placeholder until that phase.

---

## 1. Decisions Made

| # | Decision | One-line Reason |
|---|---|---|
| 1 | **Single-place tenant scoping via `TenantRepository(db, ctx)`** | Prevents accidental cross-firm or cross-workspace leaks by enforcing `firm_id` (and `client_workspace_id`) in one repository layer rather than repeating `WHERE` clauses in every endpoint. |
| 2 | **`404` for cross-firm/unassigned access; `403` for role-denied action on an *assigned* workspace** | `404` hides resource existence from unauthorized users, while `403` on an already-assigned workspace avoids confusing an accountant who knows the workspace exists. |
| 3 | **HttpOnly `SameSite=Lax` cookie (`pd_session` with `sub` + `jti` only) + CSRF double-submit/Origin check + `bcrypt`** | Protects tokens from XSS, works on `GET` citation links, blocks CSRF on state-changing requests, derives `firm_id`/`role` fresh from `memberships`, and avoids `passlib`. |
| 4 | **`NEEDS_REVIEW` is a boolean warning flag, not a document status** | Allows documents with illegible handwriting or reconciliation mismatches to finish indexing (`READY`) with visible warnings/crops rather than breaking the brief's 4-label status contract. |
| 5 | **Missing `tesseract` binary is a deployment fault, not a document failure** | Worker checks `tesseract` at startup, reports `degraded` on `/health`, and the claim SQL leaves `needs_ocr = true` jobs `QUEUED` without consuming an attempt. |
| 6 | **Reclaim bumps `lease_version` AND releases slots on `old_lv`; every fenced write checks `status` + `lease_owner` + `lease_version`** | Eliminates the window where a slow worker could write to a reclaimed `QUEUED` job before another worker claims it. |
| 7 | **Per-firm cap via `firm_slots` (1..2) & global cap via `global_slots` (1..4) in fixed lock order** | Keying slot release/reclaim on `(job_id, lease_version)` and locking `global_slots -> firm_slots -> jobs` enforces both caps across workers without deadlocks. |
| 8 | **Per-document `active_index_version` + workspace `index_seq` allocator** | Ensures indexing a new document never hides older `READY` documents whose chunks live at earlier versions. |
| 9 | **100-page PDF check moves to worker extraction (`PDF_PAGE_LIMIT_EXCEEDED`); intake checks magic bytes + byte size only** | Keeps the upload API fast, avoids parsing untrusted PDFs in the web handler, and handles corrupt/oversized PDFs uniformly via job status. |
| 10 | **Concurrency tests run against PostgreSQL (Compose); SQLite is for non-concurrency unit tests only** | SQLite does not faithfully reproduce `SELECT ... FOR UPDATE SKIP LOCKED` or concurrent `ON CONFLICT` row locking. |
| 11 | **`jobs.status` is the single source of truth; `documents` references `latest_job_id`** | Eliminates dual-write status drift between `documents` and `jobs`. |

---

## 2. Open Questions for Review

1. **Auth path for automated tests & UI**: Plan uses `pd_session` HttpOnly cookies + `pd_csrf` double-submit header everywhere (`httpx` cookie jar in tests) so there is a single auth path to audit; confirm if Bearer headers are not needed.
2. **Orphan file sweeper interval**: Plan runs the `.tmp` / unreferenced-file sweeper at worker startup and periodically (e.g., every 10 minutes) for files older than 5 minutes; confirm this threshold is acceptable.

---

## 3. Access Model (Part A)

### A1. Data Model

Every firm-owned table carries `firm_id`. Every workspace-owned/derived table carries both `firm_id` and `client_workspace_id`. Composite unique keys `(id, firm_id)` on `client_workspaces` and `(firm_id, user_id)` on `memberships` allow composite foreign keys so cross-firm mismatches are impossible at the schema level.

| Table | Primary Key | Foreign Keys | Unique / Check Constraints |
|---|---|---|---|
| `firms` | `id` (UUID) | — | — |
| `users` | `id` (UUID) | — | `UNIQUE (email)` |
| `memberships` | `id` (UUID) | `firm_id -> firms.id`, `user_id -> users.id` | `UNIQUE (firm_id, user_id)` |
| `sessions` | `id` (UUID) | `(firm_id, user_id) -> memberships(firm_id, user_id)` | `UNIQUE (token_jti)` |
| `client_workspaces` | `id` (UUID) | `firm_id -> firms.id` | `UNIQUE (firm_id, name)`, `UNIQUE (id, firm_id)` |
| `workspace_assignments` | `id` (UUID) | `(client_workspace_id, firm_id) -> client_workspaces(id, firm_id)`, `(firm_id, user_id) -> memberships(firm_id, user_id)` | `UNIQUE (client_workspace_id, user_id)` |
| `batches` | `id` (UUID) | `(client_workspace_id, firm_id) -> client_workspaces(id, firm_id)`, `created_by -> users.id` | — |
| `firm_slots` | `(firm_id, slot_no)` | `firm_id -> firms.id`, `job_id -> jobs.id` (nullable) | `PK (firm_id, slot_no)` (`slot_no` IN 1..2) |
| `global_slots` | `slot_no` (Int) | `job_id -> jobs.id` (nullable) | `PK (slot_no)` (`slot_no` IN 1..4) |
| `documents` | `id` (UUID) | `(client_workspace_id, firm_id) -> client_workspaces(id, firm_id)`, `batch_id -> batches.id` (nullable), `latest_job_id -> jobs.id` (nullable) | `UNIQUE (client_workspace_id, sha256)` |
| `jobs` | `id` (UUID) | `(client_workspace_id, firm_id) -> client_workspaces(id, firm_id)`, `document_id -> documents.id` | — |
| `job_attempts` | `id` (UUID) | `(client_workspace_id, firm_id) -> client_workspaces(id, firm_id)`, `job_id -> jobs.id` | `UNIQUE (job_id, attempt_number)` |
| `extracted_pages` | `id` (UUID) | `(client_workspace_id, firm_id) -> client_workspaces(id, firm_id)`, `document_id -> documents.id` | `UNIQUE (document_id, pipeline_version, page_no)` |
| `chunks` | `id` (UUID) | `(client_workspace_id, firm_id) -> client_workspaces(id, firm_id)`, `document_id -> documents.id` | `UNIQUE (document_id, index_version, chunk_key)` |
| `query_cache` | `id` (UUID) | `(client_workspace_id, firm_id) -> client_workspaces(id, firm_id)` | `UNIQUE (client_workspace_id, cache_key)` |
| `worker_heartbeats` | `worker_id` (Text) | — | `PK (worker_id)` |

*Key columns on `client_workspaces`, `documents`, `jobs`, and `query_cache`*:
- `client_workspaces.index_seq` (`int`, default `0`): monotonic allocator for chunk versions in that workspace.
- `documents.active_index_version` (`int`, nullable): the committed chunk version currently searchable for this document.
- `documents.needs_review` (`bool`, default `false`).
- `jobs.needs_ocr` (`bool`, default `false`): `true` at intake for PNG/JPEG, or updated to `true` if a PDF page lacks a text layer.
- `jobs.last_completed_stage` (`text`, nullable): `NULL` or `'extraction'`.
- `jobs.manual_retry_count` (`int`, default `0`), `max_manual_retries` (`int`, default `3`): enforces a strict cap of 3 manual retries per job/document across clicks.
- `jobs.failure_code` (`text`, nullable), `jobs.failure_stage` (`text`, nullable), `jobs.failure_reason` (`text`, nullable).
- `query_cache.index_snapshot_hash` (`char(64)`): SHA-256 of the sorted `[(document_id, active_index_version)]` pairs for the query's `READY` scope (included in `cache_key` so any document becoming `READY` or deleted invalidates cached entries immediately).

#### Single-Place Scoping Enforcement
1. `get_auth_context()` validates `pd_session` JWT (`sub`, `jti` only), checks `sessions` (`revoked_at IS NULL AND expires_at > now()`), and loads the active `memberships` row (`status = 'active'`) on every request to resolve `AuthContext(user_id, firm_id, role)`.
2. `get_workspace_context(workspace_id, auth)` verifies `client_workspaces.id == workspace_id AND client_workspaces.firm_id == auth.firm_id`, and for `accountant` / `client_user` verifies `workspace_assignments`. Any failure raises `404`.
3. All repository queries go through `TenantRepository(db, ctx)`, whose `_scope(stmt, model)` unconditionally appends `.where(model.firm_id == ctx.firm_id)` and `.where(model.client_workspace_id == ctx.workspace_id)` for workspace-scoped models. Endpoints never issue raw ORM queries directly.

### A2. Roles and Permissions Matrix

| Action | `owner` | `admin` | `accountant` | `client_user` |
|---|---|---|---|---|
| Manage firm settings (approve join requests) | Allowed | Denied (`403`) | Denied (`403`) | Denied (`403`) |
| Invite member | Allowed | Allowed | Denied (`403`) | Denied (`403`) |
| Create workspace | Allowed | Allowed | Denied (`403`) | Denied (`403`) |
| Assign or remove accountant | Allowed | Allowed | Denied (`403`) | Denied (`403`) |
| Upload document | Allowed | Allowed | Allowed only if assigned | Allowed only if assigned |
| View job status | Allowed | Allowed | Allowed only if assigned | Allowed only if assigned |
| Retry failed document (retryable / exhausted only) | Allowed | Allowed | Allowed only if assigned | Denied (`403`) |
| View extraction / warnings | Allowed | Allowed | Allowed only if assigned | Allowed only if assigned |
| Chat (Q&A) | Allowed | Allowed | Allowed only if assigned | Allowed only if assigned |
| Search | Allowed | Allowed | Allowed only if assigned | Allowed only if assigned |
| Export (JSON / data) | Allowed | Allowed | Allowed only if assigned | Denied (`403`) |
| Open citation link (page / crop) | Allowed | Allowed | Allowed only if assigned | Allowed only if assigned |

### A3. Denial Behaviour Table

| Scenario | HTTP Status | Justification & Information Disclosure |
|---|---|---|
| Unauthenticated request (missing/expired/revoked session) | `401 Unauthorized` | Standard auth challenge; reveals no tenant or resource data. |
| Cross-firm member requests any workspace, document, job, export, or citation | `404 Not Found` | Hides whether the target firm or resource ID exists. |
| Unassigned same-firm `accountant` requests a workspace or its resources | `404 Not Found` | Identical to cross-firm denial; prevents enumerating unassigned clients in the same firm. |
| `client_user` requests a workspace they are not granted | `404 Not Found` | Prevents client users from discovering other clients of the firm. |
| `accountant` or `client_user` calls a role-restricted action on an *assigned* workspace (e.g., assign accountant, manage firm settings, export/retry for `client_user`) | `403 Forbidden` | The user already legitimately knows the assigned workspace exists; `403` communicates insufficient role privilege without leaking hidden resources. (Recorded in `docs/access.md`.) |

### A4. Signup and Onboarding
- **Solo accountant**: `POST /auth/signup` (no `join_firm_id`) creates `users`, a new isolated `firms` row (plus its 2 `firm_slots`), and `memberships(role='owner', status='active')`.
- **Join existing firm**: `POST /auth/signup` with `join_firm_id` creates `users` and `memberships(role='accountant', status='pending_approval')`—zero access until an `owner` approves via `POST /api/firm/members/{id}/approve`.
- **Seeded demo memberships**: Seed script creates 2 independent firms (Firm A: `Juniper Transit` & `Meridian Venue Works`; Firm B: `Cedar Fulfilment`), owners, assigned/unassigned accountants, and a `client_user`.
- **Non-disclosure**: No email-domain auto-join, no invite-free firm join, and no guessable firm ID access.

### A5. Authentication & CSRF
- **Token**: Signed JWT in an `HttpOnly`, `SameSite=Lax`, `Secure` (on HTTPS) cookie (`pd_session`). Payload contains **only `sub` (`user_id`) and `jti` (`session_id`)**—never `role` or `firm_id`.
- **CSRF protection**: All state-changing requests (`POST`, `PUT`, `PATCH`, `DELETE`) require an `X-CSRF-Token` header matching a non-HttpOnly `pd_csrf` cookie (double-submit pattern) AND validate `Origin` / `Referer` against allowed origins.
- **Expiry & Revocation**: 8-hour expiry (`JWT_EXPIRE_MINUTES=480`). `POST /auth/logout` sets `sessions.revoked_at = now()` and clears cookies.
- **Password Hashing**: `bcrypt` directly (`bcrypt.hashpw` / `bcrypt.checkpw`), recorded in `docs/decisions.md`.

### A6. Active Context, Citations & Exports
- UI passes `client_workspace_id` in the route (`/api/workspaces/{workspace_id}/...`); server derives `firm_id` and `role` from `sessions` + `memberships` on every request.
- Switching workspaces clears frontend chat context; `query_cache` and retrieval are keyed by `(firm_id, client_workspace_id)`.
- Citation links and exports execute `get_workspace_context` on every request.

### A7. Deduplication Visibility
- Dedup lookup queries `documents` strictly `WHERE firm_id = :fid AND client_workspace_id = :wid AND sha256 = :sha`.
- Both new uploads and same-workspace duplicates return **`202 Accepted`** with the exact same JSON schema:
  `{ document_id, job_id, batch_id, filename, sha256, internal_status, display_status, deduplicated }`.
- Same bytes in another workspace or another firm execute the full write + insert path and return `deduplicated: false` with a new `document_id`.

---

## 4. Job Model (Part B)

### B1. Status Model Reconciliation

`jobs.status` is the **single source of truth** for processing state; `documents.latest_job_id` points to the current job.

| Internal State (`jobs.status`) | Brief Display Label (`display_status`) | Meaning |
|---|---|---|
| `QUEUED` (`attempt == 0`) | `Queued` | Persisted in DB, awaiting first worker claim |
| `QUEUED` (`attempt > 0`) | `Queued (retrying)` | Scheduled for retry (`next_run_at`) or reclaimed after lease expiry |
| `PROCESSING` | `Processing` | Worker holds lease; running per-page extraction/OCR |
| `EXTRACTED` | `Processing` | Extraction validated against schema; ready for indexing |
| `INDEXING` | `Processing` | Writing chunks & committing document's `active_index_version` |
| `READY` | `Ready` | Indexed and searchable (`chunks.index_version == documents.active_index_version`) |
| `FAILED` | `Failed` | Terminal failure (or retries exhausted) with `failure_stage`, `failure_code`, `failure_reason` |

- **`NEEDS_REVIEW`**: Implemented as a **boolean warning flag** (`documents.needs_review`, `extracted_pages.needs_review`) + `flagged_regions[]`, **not** a document status. Recorded in `docs/jobs.md`.

### B2. State Transition Table

*Attempt numbering*: `attempt = 0` at intake; incremented to `1` on first claim, and incremented by `+1` on each subsequent claim/reclaim (`max_attempts = 3`, so at most 3 total executions: attempts 1, 2, 3).

| From | To | Trigger | Guard Condition | Writes |
|---|---|---|---|---|
| *(new)* | `QUEUED` | Valid upload intake | Magic bytes, byte size, workspace lock (`<= 50` PDFs, `<= 50` images) pass; no `(workspace_id, sha256)` match | Insert `documents` (`latest_job_id`, `storage_path=<firm_id>/<workspace_id>/<document_id>`), insert `jobs` (`status='QUEUED'`, `attempt=0`, `needs_ocr=(mime!='application/pdf')`, `last_completed_stage=NULL`) |
| `QUEUED` | `PROCESSING` | Worker claims job (`last_completed_stage IS NULL`) | `next_run_at <= now()`, `attempt < max_attempts`, `(needs_ocr = false OR :ocr_available)`, free `global_slots` & `firm_slots` | `jobs`: `status='PROCESSING'`, `attempt += 1`, `lease_owner`, `lease_version += 1`, `lease_expires_at = now() + 120s`; bind `global_slots` & `firm_slots` to `(job_id, new_lv)`; insert `job_attempts` |
| `QUEUED` | `INDEXING` | Worker claims reclaimed job (`last_completed_stage == 'extraction'`) | `next_run_at <= now()`, `attempt < max_attempts`, free `global_slots` & `firm_slots` | `jobs`: `status='INDEXING'`, `attempt += 1`, `lease_owner`, `lease_version += 1`, `lease_expires_at = now() + 120s`; bind `global_slots` & `firm_slots` to `(job_id, new_lv)`; insert `job_attempts` |
| `PROCESSING` | `QUEUED` | PDF scan detected while `ocr_available = false` | `status == 'PROCESSING' AND lease_owner == me AND lease_version == my_lv` | `jobs`: `status='QUEUED'`, `needs_ocr=true`, `attempt = GREATEST(0, attempt - 1)`, `lease_owner=NULL`, `lease_expires_at=NULL`, `lease_version += 1`; release slots `WHERE job_id AND lease_version == my_lv`; delete `job_attempts` row |
| `PROCESSING` | `EXTRACTED` | Extraction + schema valid | `status == 'PROCESSING' AND lease_owner == me AND lease_version == my_lv` | Upsert `extracted_pages`; `documents.needs_review`; `jobs`: `status='EXTRACTED'`, `last_completed_stage='extraction'` |
| `EXTRACTED` | `INDEXING` | Start indexing | `status == 'EXTRACTED' AND lease_owner == me AND lease_version == my_lv` | `jobs.status = 'INDEXING'` |
| `INDEXING` | `READY` | Chunks written & version committed | `status == 'INDEXING' AND lease_owner == me AND lease_version == my_lv` | Allocate `new_ver = client_workspaces.index_seq + 1`; upsert `chunks` at `new_ver`; `documents.active_index_version = new_ver`; `jobs`: `status='READY'`, clear `lease_owner`/`lease_expires_at`; release `firm_slots` & `global_slots` `WHERE job_id AND lease_version == my_lv`; update `job_attempts` |
| `PROCESSING` \| `EXTRACTED` \| `INDEXING` | `QUEUED` | Lease expired (reaper) & `attempt < max_attempts` | `status IN ('PROCESSING','EXTRACTED','INDEXING') AND lease_expires_at < now() AND attempt < max_attempts` | `jobs`: `status='QUEUED'`, `lease_version = lease_version + 1` *(fences stale worker immediately)*, `lease_owner=NULL`, `lease_expires_at=NULL`, `next_run_at = now()`; release `firm_slots` & `global_slots` `WHERE job_id AND lease_version == old_lv`; update `job_attempts` (`EXPIRED`) |
| `PROCESSING` \| `EXTRACTED` \| `INDEXING` | `FAILED` | Lease expired & `attempt >= max_attempts` | `status IN ('PROCESSING','EXTRACTED','INDEXING') AND lease_expires_at < now() AND attempt >= max_attempts` | `jobs`: `status='FAILED'`, `failure_code='MAX_RETRIES_EXHAUSTED'`, `lease_version = lease_version + 1`, `lease_owner=NULL`, `lease_expires_at=NULL`; release `firm_slots` & `global_slots` `WHERE job_id AND lease_version == old_lv`; update `job_attempts` |
| `PROCESSING` \| `EXTRACTED` \| `INDEXING` | `QUEUED` | Retryable error & `attempt < max_attempts` | `status IN ('PROCESSING','EXTRACTED','INDEXING') AND lease_owner == me AND lease_version == my_lv AND retryable` | `jobs`: `status='QUEUED'`, `next_run_at = now() + backoff + jitter`, `failure_stage`, `failure_code`, `failure_reason`, `lease_version += 1`, `lease_owner=NULL`, `lease_expires_at=NULL`; release slots `WHERE job_id AND lease_version == my_lv`; update `job_attempts` |
| `PROCESSING` \| `EXTRACTED` \| `INDEXING` | `FAILED` | Terminal error or `attempt >= max_attempts` | `status IN ('PROCESSING','EXTRACTED','INDEXING') AND lease_owner == me AND lease_version == my_lv` | `jobs`: `status='FAILED'`, `failure_stage`, `failure_code`, `failure_reason`, `lease_version += 1`, `lease_owner=NULL`, `lease_expires_at=NULL`; release slots `WHERE job_id AND lease_version == my_lv`; update `job_attempts` |
| `FAILED` | `QUEUED` | Manual retry (`owner`/`admin`/`accountant`) | `status == 'FAILED' AND manual_retry_count < 3 AND failure_code IN ('OCR_TIMEOUT','OCR_TEMP_UNAVAILABLE','DB_TRANSIENT_ERROR','STORAGE_TRANSIENT_ERROR','MAX_RETRIES_EXHAUSTED')` | `jobs`: `status='QUEUED'`, `manual_retry_count += 1`, `max_attempts = attempt + 1` *(adds at most 1 attempt per click, capped at 3 manual retries)*, `next_run_at = now()`, clear `failure_*` |

*Any transition not in this table is rejected with `InvalidStateTransitionError` and logged.*

### B3. Candidate Selection, Claiming, Leases & Fencing Token

- **Candidate selection (fairness across firms)**:
  The worker selects the oldest eligible job across firms whose firm currently has an available `firm_slots` row (skipping firms at their 2-job cap so one busy firm cannot starve others):
  ```sql
  SELECT j.id, j.firm_id
  FROM jobs j
  WHERE j.status = 'QUEUED'
    AND j.next_run_at <= now()
    AND j.attempt < j.max_attempts
    AND (j.needs_ocr = false OR :ocr_available = true)
    AND EXISTS (
      SELECT 1 FROM firm_slots fs
      WHERE fs.firm_id = j.firm_id AND fs.job_id IS NULL
    )
  ORDER BY j.created_at ASC
  LIMIT 1;
  ```
- **Fixed lock order in claim transaction** (prevents deadlocks across concurrent workers):
  1. Acquire `global_slots`:
     ```sql
     UPDATE global_slots
     SET job_id = :candidate_id, lease_version = -1
     WHERE slot_no = (
       SELECT slot_no FROM global_slots
       WHERE job_id IS NULL ORDER BY slot_no ASC LIMIT 1 FOR UPDATE SKIP LOCKED
     )
     RETURNING slot_no;
     ```
  2. Acquire `firm_slots`:
     ```sql
     UPDATE firm_slots
     SET job_id = :candidate_id, lease_version = -1
     WHERE (firm_id, slot_no) = (
       SELECT firm_id, slot_no FROM firm_slots
       WHERE firm_id = :fid AND job_id IS NULL ORDER BY slot_no ASC LIMIT 1 FOR UPDATE SKIP LOCKED
     )
     RETURNING slot_no;
     ```
  3. Claim `jobs` row atomically (using DB `now()`):
     ```sql
     UPDATE jobs
     SET status = CASE WHEN last_completed_stage = 'extraction' THEN 'INDEXING' ELSE 'PROCESSING' END,
         attempt = attempt + 1,
         lease_owner = :worker_id,
         lease_version = lease_version + 1,
         lease_expires_at = now() + interval '120 seconds',
         updated_at = now()
     WHERE id = :candidate_id
       AND status = 'QUEUED'
       AND next_run_at <= now()
       AND attempt < max_attempts
       AND (needs_ocr = false OR :ocr_available = true)
     RETURNING id, lease_version, status;
     ```
  4. Stamp `new_lv` onto the claimed `global_slots` and `firm_slots` rows (`SET lease_version = :new_lv WHERE job_id = :candidate_id`). If any step returns 0 rows, roll back the entire transaction and pick the next candidate.
- **Reaper reclaim SQL** (bumps `lease_version` immediately so a slow worker cannot write while the job is `QUEUED`, and releases slots using `old_lv`):
  ```sql
  -- Inside one transaction per expired job:
  UPDATE jobs
  SET status = CASE WHEN attempt < max_attempts THEN 'QUEUED' ELSE 'FAILED' END,
      failure_code = CASE WHEN attempt >= max_attempts THEN 'MAX_RETRIES_EXHAUSTED' ELSE failure_code END,
      failure_reason = CASE WHEN attempt >= max_attempts THEN 'Max attempts exceeded after lease expiry' ELSE failure_reason END,
      lease_version = lease_version + 1,
      lease_owner = NULL,
      lease_expires_at = NULL,
      next_run_at = now(),
      updated_at = now()
  WHERE id = :expired_job_id
    AND status IN ('PROCESSING', 'EXTRACTED', 'INDEXING')
    AND lease_expires_at < now()
  RETURNING id, lease_version - 1 AS old_lv;

  UPDATE firm_slots SET job_id = NULL, lease_version = NULL
  WHERE job_id = :expired_job_id AND lease_version = :old_lv;

  UPDATE global_slots SET job_id = NULL, lease_version = NULL
  WHERE job_id = :expired_job_id AND lease_version = :old_lv;
  ```
- **Heartbeat**: Every `30s`, `UPDATE jobs SET lease_expires_at = now() + interval '120 seconds' WHERE id = :id AND status IN ('PROCESSING','EXTRACTED','INDEXING') AND lease_owner = :worker_id AND lease_version = :lv`.
- **Fenced writes**: Every stage transition and write (`extracted_pages`, `chunks`, `jobs` update) checks **`status` AND `lease_owner` AND `lease_version`**:
  ```sql
  UPDATE jobs
  SET status = 'EXTRACTED', last_completed_stage = 'extraction', updated_at = now()
  WHERE id = :job_id
    AND status = 'PROCESSING'
    AND lease_owner = :worker_id
    AND lease_version = :lv;
  ```
  If `0` rows are updated, the worker rolls back the transaction and aborts immediately.

### B4. Per-Firm & Global Concurrency Caps (`firm_slots` & `global_slots`)
- **Per-firm cap (2)**: Each firm has 2 pre-seeded rows in `firm_slots` (`slot_no` 1..2).
- **Global cap (4)**: `global_slots` has 4 pre-seeded rows (`slot_no` 1..4), bounding total concurrency across **all** worker processes.
- **Idempotent release**: Completion, failure, and reaper reclaim all release with `WHERE job_id = :job_id AND lease_version = :lv`. A reaper never frees a slot claimed under a newer `lease_version`, and duplicate releases affect `0` rows.

### B5. Retries, OCR Engine Availability & Failure Classes
- **Missing Tesseract binary**: Worker checks `shutil.which("tesseract")` at startup (updating `worker_heartbeats.ocr_available`). If `False`, `/health` returns `status: "degraded"` (`ocr_available: false`), and the claim guard `AND (needs_ocr = false OR :ocr_available = true)` leaves OCR jobs `QUEUED` with `attempt = 0`.
- **Retryable (`retryable=True`)**: `OCR_TIMEOUT`, `OCR_TEMP_UNAVAILABLE`, `DB_TRANSIENT_ERROR`, `STORAGE_TRANSIENT_ERROR`.
- **Terminal (`retryable=False`)**: `CORRUPT_FILE`, `UNSUPPORTED_FILE_TYPE`, `FILE_TOO_LARGE`, `PDF_PAGE_LIMIT_EXCEEDED`, `SCHEMA_VALIDATION_FAILED`, `MAX_RETRIES_EXHAUSTED`.
- **Backoff**: `max_attempts = 3`. Delay = `min(60, 5 * (2 ** (attempt - 1))) + random.uniform(0, 3)` seconds. No infinite retry path exists.
- **59-byte corrupt PDF**: Fails PyMuPDF open in extraction → `CORRUPT_FILE` (`failure_stage="extraction"`, `retryable=False`) → straight to `FAILED`, `attempt=1`, no retry.
- **>100-page PDF**: Checked in the worker extraction stage via PyMuPDF → `PDF_PAGE_LIMIT_EXCEEDED` (`failure_stage="extraction"`, `retryable=False`) → terminal `FAILED` (documented in `docs/limits.md`).

### B6. Idempotency & Per-Document Index Versioning
- `extracted_pages` unique key: `(document_id, pipeline_version, page_no)` → `ON CONFLICT DO UPDATE`.
- `chunks` unique key: `(document_id, index_version, chunk_key)` → `ON CONFLICT DO UPDATE`.
- **Atomic version allocation & swap**:
  1. When indexing starts, worker atomically allocates a unique version for this document in the workspace:
     `UPDATE client_workspaces SET index_seq = index_seq + 1 WHERE id = :wid RETURNING index_seq;`
  2. Worker upserts all `chunks` for `document_id` with `index_version = :new_ver`.
  3. In the commit transaction (fenced on `status = 'INDEXING' AND lease_owner = :me AND lease_version = :lv`), worker sets `documents.active_index_version = :new_ver` and `jobs.status = 'READY'`.
  4. **Search & cache key**: Search joins `chunks` with `documents` and `jobs`:
     `WHERE chunks.firm_id = :fid AND chunks.client_workspace_id = :wid AND jobs.status = 'READY' AND chunks.index_version = documents.active_index_version`.
     Earlier `READY` documents keep their own `documents.active_index_version` and remain searchable after new documents finish indexing; failed indexing leaves `documents.active_index_version` unchanged (`NULL` or previous version).
     For `query_cache`, `cache_key` includes the SHA-256 of the sorted `[(document_id, active_index_version)]` set matching the active filter (`this document` or `all READY`), so a cached answer can never survive a document becoming `READY`. (Cache invalidation tests are in the Retrieval & Caching plan, Phase 5.)

### B7. Upload Intake Flow & Storage
1. Validate auth, CSRF/Origin, and `get_workspace_context`.
2. Stream bytes (max `20 MB` PDF / `10 MB` image), verify magic bytes (`%PDF-`, PNG, JPEG). *(No PDF parsing in the API request path.)*
3. Compute `sha256` and generate `doc_id = uuid4()`. Storage path is strictly `<STORAGE_DIR>/<firm_id>/<workspace_id>/<document_id>` (sanitized original filename stored as DB metadata only).
4. Write bytes to `<storage_path>.tmp` (`fsync`), then atomically `os.replace(<storage_path>.tmp, <storage_path>)` **before** DB commit.
5. In one DB transaction:
   - `SELECT id FROM client_workspaces WHERE id = :wid FOR UPDATE`
   - Check workspace file limits (`<= 50` PDFs, `<= 50` images) unless exact `sha256` already exists (`409 WORKSPACE_FILE_LIMIT_EXCEEDED`).
   - `INSERT INTO documents (id, ..., storage_path) ON CONFLICT (client_workspace_id, sha256) DO NOTHING RETURNING id`.
   - If inserted: insert `jobs` (`status='QUEUED'`, `attempt=0`, `needs_ocr=(mime!='application/pdf')`), set `documents.latest_job_id`, commit, and return `202 Accepted` (`deduplicated: false`).
   - If conflict (duplicate): delete `<storage_path>`, fetch existing `document_id` + `latest_job_id`, commit/close, and return `202 Accepted` (`deduplicated: true`).
   - If DB commit raises/rolls back: delete `<storage_path>` (and `<storage_path>.tmp` if present) in `except` before re-raising.
6. **Orphan sweeper**: Worker startup + periodic task removes `*.tmp` files older than 5 minutes and any `<firm_id>/<workspace_id>/<doc_id>` file older than 5 minutes with no corresponding `documents` row.

### B8. Failure Reporting & `/health`
- Status endpoints return `internal_status`, `display_status` (`Queued` | `Queued (retrying)` | `Processing` | `Ready` | `Failed`), `failure_stage`, `failure_code`, `failure_reason`, `attempt`, `max_attempts`.
- `GET /health` checks `SELECT 1` and `worker_heartbeats` (`last_seen_at`, `ocr_available`): returns `200 {"status": "ok"}`, `200 {"status": "degraded", "ocr_available": false}` if Tesseract is missing, or `503` if DB is unreachable.

### B9. Observability Signals

| Signal | Source |
|---|---|
| `queue_depth` | `SELECT COUNT(*) FROM jobs WHERE status = 'QUEUED'` |
| `oldest_queued_age_seconds` | `SELECT EXTRACT(EPOCH FROM (now() - MIN(created_at))) FROM jobs WHERE status = 'QUEUED'` |
| `attempts_per_job` | `jobs.attempt` / `COUNT(*) FROM job_attempts GROUP BY job_id` |
| `failures_per_firm` | `SELECT firm_id, failure_stage, COUNT(*) FROM jobs WHERE status = 'FAILED' GROUP BY firm_id, failure_stage` |
| `lease_reclaims_total` | `SELECT COUNT(*) FROM job_attempts WHERE status = 'EXPIRED'` |

### Diagrams

```mermaid
stateDiagram-v2
    [*] --> QUEUED : Valid upload (attempt=0)
    QUEUED --> PROCESSING : Claim (attempt+=1, lv+=1)
    QUEUED --> INDEXING : Reclaimed claim if extraction done (attempt+=1, lv+=1)
    PROCESSING --> QUEUED : PDF needs OCR & ocr_available=false (attempt-=1, lv+=1)
    PROCESSING --> EXTRACTED : Extraction + schema valid (fenced)
    EXTRACTED --> INDEXING : Start indexing (fenced)
    INDEXING --> READY : Commit doc active_index_version (fenced)
    PROCESSING --> QUEUED : Retryable error or expired lease & attempt < 3 (lv+=1)
    EXTRACTED --> QUEUED : Expired lease & attempt < 3 (lv+=1)
    INDEXING --> QUEUED : Retryable error or expired lease & attempt < 3 (lv+=1)
    PROCESSING --> FAILED : Terminal error or attempt >= 3 (lv+=1)
    EXTRACTED --> FAILED : Terminal error or attempt >= 3 (lv+=1)
    INDEXING --> FAILED : Terminal error or attempt >= 3 (lv+=1)
    FAILED --> QUEUED : Manual retry on retryable/exhausted (max_attempts=attempt+1)
    READY --> [*]
```

```mermaid
sequenceDiagram
    participant U as User / UI
    participant API as FastAPI API
    participant FS as Storage
    participant DB as PostgreSQL
    participant W as Worker

    U->>API: POST /workspaces/{wid}/documents (CSRF + Cookie)
    API->>API: Magic bytes, byte size, SHA-256
    API->>FS: Write .tmp -> os.replace to final path
    API->>DB: Lock workspace (FOR UPDATE), check <50 PDFs/50 imgs, INSERT doc+job ON CONFLICT DO NOTHING
    API-->>U: 202 Accepted {document_id, job_id, display_status: "Queued"}

    W->>DB: Select oldest eligible job (firm slot free & OCR guard)
    W->>DB: Lock global_slots -> firm_slots -> claim job (now(), attempt=1, lv=1)
    DB-->>W: Claimed {job_id, lv=1}
    W->>W: Extract per page & check <=100 pages (PyMuPDF / OpenCV+Tesseract)
    W->>DB: Upsert extracted_pages (WHERE status='PROCESSING' & lv=1) -> EXTRACTED
    W->>DB: Transition -> INDEXING (WHERE status='EXTRACTED' & lv=1), index_seq += 1
    W->>DB: Upsert chunks at doc new_ver
    W->>DB: Set doc.active_index_version=new_ver, job=READY (WHERE status='INDEXING' & lv=1), release slots (WHERE job_id & lv=1)
```

---

## 5. Test List (To Be Written First)

### Access Control (SQLite / Postgres)
1. `test_unauthenticated_returns_401`
2. `test_cross_firm_access_returns_404`
3. `test_unassigned_same_firm_accountant_returns_404`
4. `test_assigned_accountant_allowed`
5. `test_accountant_owner_only_action_returns_403`
6. `test_client_user_confined_to_own_workspace_and_denied_retry_export_403`
7. `test_signup_does_not_grant_existing_firm_access`
8. `test_csrf_missing_or_bad_origin_rejected_403`
9. `test_citation_link_reauthorized_every_request`
10. `test_export_scoped_to_workspace`
11. `test_dedup_non_disclosure_across_firms_and_workspaces`

### Intake, Jobs & Recovery (Non-concurrency on SQLite; Concurrency on PostgreSQL)
12. `test_magic_bytes_and_limits_rejected` (50 PDFs / 50 images, byte size; >100-page PDF fails in worker as `PDF_PAGE_LIMIT_EXCEEDED`)
13. `test_same_bytes_same_workspace_deduped` (returns `202`, `deduplicated=True`, deletes extra uploaded file)
14. `test_concurrent_identical_uploads_one_wins` **(PostgreSQL)**
15. `test_same_filename_different_bytes_creates_new_doc`
16. `test_valid_and_invalid_state_transitions`
17. `test_transient_failure_retries_and_succeeds` (attempt 1 -> 2, idempotent upserts, `display_status="Queued (retrying)"`)
18. `test_terminal_failure_corrupt_pdf_no_retry` (`FAILED`, `extraction`, `CORRUPT_FILE`, `attempt=1`; manual retry rejected)
19. `test_missing_tesseract_refuses_ocr_job_consumes_no_attempt` (claim skips `needs_ocr=true` job, leaves `QUEUED`, `attempt == 0`, `/health` reports `degraded`)
20. `test_lease_expiry_reclaim_fencing_and_resume_stage` **(PostgreSQL)** (reclaims `EXTRACTED`/`INDEXING` to `QUEUED`, bumps `lease_version`, resumes at `INDEXING` with `attempt+=1`)
21. `test_stale_write_rejected_after_reaper_reclaim` **(PostgreSQL)** (stale worker write rejected immediately after reaper reclaim while job is still `QUEUED`, AND after worker 2 claims)
22. `test_slot_count_returns_to_cap_after_reclaim_single_release` **(PostgreSQL)** (`firm_slots` and `global_slots` return to full capacity with exactly one release on `old_lv`)
23. `test_manual_retry_after_max_retries_exhausted` (manual retry on `FAILED` `MAX_RETRIES_EXHAUSTED` adds at most 1 attempt; 4th manual retry is rejected `409`; terminal `CORRUPT_FILE` cannot be manually retried)
24. `test_restart_survival`
25. `test_atomic_index_swap_preserves_prior_ready_docs` (indexing Doc B preserves Doc A at its own `active_index_version`, and failed Doc B leaves Doc A searchable)
26. `test_per_firm_and_global_concurrency_caps_under_contention` **(PostgreSQL)** (`firm_slots` caps firm at 2, `global_slots` caps total at 4, and busy firm does not starve others)
27. `test_orphan_tmp_sweeper_cleans_crashed_uploads`

*(Note: Cache invalidation tests—e.g. `test_cache_invalidated_when_document_becomes_ready`—are explicitly scoped to the Phase 5 Retrieval & Caching plan.)*

---

## 6. Known Risks, Postgres vs. SQLite Differences & Manual Checks

- **Postgres vs. SQLite**: Tests 14, 20, 21, 22, and 26 require PostgreSQL (`FOR UPDATE SKIP LOCKED`, row-level locking, and concurrent `ON CONFLICT`) and will run against a Compose `postgres` service. Test 15 covers same-filename/different-bytes behavior and is a non-concurrency Phase 2 test. SQLite is used only for fast single-threaded unit tests. Composite tenant foreign-key tests are Phase 3 additions (tests 31 and 32).
- **Known risks**: A worker `SIGKILL` leaves a slot occupied until `lease_expires_at` (120s) passes and the reaper reclaims the job; acceptable for 120s lease.
- **Manual checks**:
  1. Upload `corrupted_invoice_expected_failure.pdf` alongside a valid invoice; verify valid invoice reaches `Ready` while corrupt one shows `Failed (extraction)`.
  2. Kill worker mid-job, wait for lease expiry, restart worker, and verify reclaim resumes from `last_completed_stage` without duplicate rows.

---

## 7. Summary of `AGENTS.md` Ambiguities / Contradictions

1. **Status set discrepancy (Sections 6, 9, 10)**: Section 6 lists 4 statuses, Section 9 adds `EXTRACTED` and `INDEXING`, Section 10 mentions `NEEDS_REVIEW`. Resolved by mapping the 6 internal states to the 4 brief labels (plus `"Queued (retrying)"` when `attempt > 0`) and making `NEEDS_REVIEW` a warning flag.
2. **Owner-only action denial on assigned workspace (Section 7)**: Resolved as `403 Forbidden` (whereas cross-firm and unassigned access return `404`).
3. **Attempt numbering**: Standardized as `attempt=0` at intake, `attempt=1` on first claim, `max_attempts=3`.
