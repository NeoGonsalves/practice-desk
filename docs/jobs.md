# Job Lifecycle & Recovery Notes

## State Machine
Internal states map to the brief's display labels:

| Internal State | Brief Display Label | Description |
|---|---|---|
| `QUEUED` | `Queued` | Persisted in DB, waiting for worker lease |
| `PROCESSING` | `Processing` | Worker claimed lease; running extraction/OCR |
| `EXTRACTED` | `Processing` | Extraction validated against schema; ready for indexing |
| `INDEXING` | `Processing` | Building new workspace `index_version` atomically |
| `READY` | `Ready` | Indexed and searchable; atomic version swap complete |
| `FAILED` | `Failed` | Failed with `failure_stage` (`extraction` \| `indexing`) and `failure_reason` |

## Lease, Retry & Restart Survival
- **Persistence**: All job states, `attempt`, `max_attempts` (3), `manual_retry_count`, `max_manual_retries` (3), `lease_owner`, `lease_version`, `lease_expires_at`, `next_run_at`, `last_completed_stage`, `needs_ocr`, `failure_stage`, `failure_code`, and `failure_reason` are stored in the `jobs` table (`jobs.status` is the single source of truth).
- **Atomic claim & caps**: Workers select the oldest eligible `QUEUED` job across firms skipping firms at cap, and lock `global_slots` (cap 4) -> `firm_slots` (cap 2) -> `jobs` in fixed order using DB `now()` and `(needs_ocr = false OR :ocr_available = true)`.
- **Retries & manual retry cap**: Transient failures transition to `QUEUED` with exponential backoff + jitter up to `MAX_ATTEMPTS = 3`. Reclaiming an expired lease increments `lease_version` (fencing stale workers) and `attempt`. Manual retry on `FAILED` is restricted to retryable errors and `MAX_RETRIES_EXHAUSTED` (excluding terminal errors like `CORRUPT_FILE`), adds at most 1 attempt (`max_attempts = attempt + 1`), and is capped at **3 manual retries per job/document** (`manual_retry_count < 3`).
- **Idempotency**: Document writes (`extracted_pages`, `chunks`) are upserted inside fenced transactions (`WHERE status = ... AND lease_owner = ... AND lease_version = ...`).
- **Atomic index visibility**: Each document commits its own `documents.active_index_version` allocated via `client_workspaces.index_seq += 1`; search joins `chunks.index_version = documents.active_index_version AND jobs.status = 'READY'`.
