# LLD: Tenancy, Access Control & Upload Intake (Phase 2)

## 1. API Contracts (Phase 2)

- `POST /auth/signup` (`201`): Solo signup creates a new firm (`owner`, `active`) + 2 `firm_slots`; `join_firm_id` creates a `pending_approval` membership.
- `POST /auth/login` (`200`): Verifies `bcrypt` hash and active membership; sets `pd_session` (`HttpOnly`, `SameSite=Lax`, JWT carrying `sub` + `jti` only) and `pd_csrf`.
- `POST /auth/logout` (`200`): Marks `sessions.revoked_at = now()` and clears cookies.
- `POST /api/firm/members/{membership_id}/approve` (`200`, `owner` only): Activates pending member within caller's firm (`404` across firms).
- `POST /api/workspaces` (`201`, `owner | admin`): Creates a client workspace in caller's firm.
- `POST /api/workspaces/{wid}/assignments` / `DELETE .../{user_id}` (`owner | admin`): Assigns/removes firm members (`404` if workspace or member not in firm).
- `POST /api/workspaces/{wid}/documents` (`202`): Validates magic bytes, size, workspace lock (`<= 50` PDFs, `<= 50` images), writes `<STORAGE_DIR>/<firm_id>/<workspace_id>/<document_id>` via `.tmp -> fsync -> os.replace` before DB commit, and deduplicates on `(client_workspace_id, sha256)`.
- `GET /api/workspaces/{wid}/documents`, `.../documents/{doc_id}`, `.../pages/{page_no}`, `.../export` (`403` for `client_user` on export; `404` for cross-firm or unassigned access).

## 2. Access & Scoping Rules

- `get_auth_context` -> `401` when session is missing, expired, revoked, or membership inactive.
- `get_auth_context_csrf` -> `403` when `Origin`/`Referer` mismatches or `X-CSRF-Token` mismatches `pd_csrf`.
- `get_workspace_context` -> `404` for cross-firm workspaces, unassigned accountants, or unassigned `client_user`.
- `TenantRepository(db, ctx)` appends `firm_id` (and `client_workspace_id`) on every query in one place.
