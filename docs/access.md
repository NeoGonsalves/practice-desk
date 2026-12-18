# Tenancy & Access Control Notes

## Hierarchy
`Firm (tenant)` → `Members (owner, admin, accountant)` → `Client Workspaces` → `Assignments (member ↔ workspace)` → `Documents, Jobs, Extracted Data, Chunks, Chat History, Cache, Exports, Citation Links`.

## Core Rules
- **Server-side scoping**: Every query derives `firm_id` and `client_workspace_id` from the authenticated session/token and database membership/assignment records—never trusting client-supplied IDs alone.
- **404 on unauthorized access**: Denied access to a client workspace, document, job, export, or citation link returns **`404 Not Found`** for both:
  1. A member of a different firm.
  2. An unassigned member of the same firm.
  This prevents resource-existence enumeration.
- **Role matrix**:
  - `owner` / `admin`: Create client workspaces, invite/approve members, assign accountants and client users, access all workspaces in their firm.
  - `accountant`: Access only assigned client workspaces in their firm.
  - `client_user`: Access only their assigned client workspace (upload + chat + inspect own workspace); no access to other workspaces or firm admin endpoints.
- **Signup**: Creates a new isolated 1-person firm (as `owner`) or a pending join request requiring firm-owner approval. Never grants immediate access to an existing firm.
- **Context isolation**: Switching client workspace clears active chat context. Chat history, retrieval, and query cache are strictly keyed by `(firm_id, client_workspace_id)`.
- **Citation re-authorization**: Document and page/crop citation URLs re-verify firm + workspace + assignment on every request.
