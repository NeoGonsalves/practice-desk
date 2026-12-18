# Upload & Processing Limits

Configured via environment variables (see `config/example.env`) and enforced server-side before accepting an upload.

| Limit | Default Value | Enforced At | Reason / Rejection Code |
|---|---|---|---|
| Accepted file types | PDF, PNG, JPEG (magic bytes) | API intake (`400`) | `UNSUPPORTED_FILE_TYPE` |
| Max PDFs per client workspace | `50` | API intake (`409`) | `WORKSPACE_FILE_LIMIT_EXCEEDED` |
| Max images per client workspace | `50` | API intake (`409`) | `WORKSPACE_FILE_LIMIT_EXCEEDED` |
| Max file size (PDF) | `20 MB` (`20 * 1024 * 1024` bytes) | API intake (`413`) | `FILE_TOO_LARGE` |
| Max file size (PNG / JPEG) | `10 MB` (`10 * 1024 * 1024` bytes) | API intake (`413`) | `FILE_TOO_LARGE` |
| Max pages per PDF | `100` | Worker extraction (`FAILED`) | `PDF_PAGE_LIMIT_EXCEEDED` |
| Max concurrent OCR jobs per firm | `2` (`firm_slots`) | Worker claim | Fairness cap (queued, not rejected) |
| Global concurrent worker jobs | `4` (`global_slots`) | Worker claim | Configurable via `MAX_GLOBAL_JOBS` |
| Max job retry attempts | `3` (plus max `3` manual retries) | Worker / API | Exponential backoff + jitter |
| Job lease duration | `120 seconds` | Worker / Reaper | Reclaimed with `lease_version += 1` |
| Query cache TTL | `900 seconds` (15 min) | Search/Chat | Per-workspace cap: `200` entries |
