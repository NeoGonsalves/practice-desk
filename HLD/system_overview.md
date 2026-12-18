# HLD: Practice Desk System Overview

## Current scope

Practice Desk currently implements tenant-scoped account/workspace access and file intake. Uploads are validated, written to storage, and represented by a `QUEUED` document/job. PostgreSQL-backed job claiming, lease fencing, slot caps, and expired-lease reclaim are implemented and covered by Phase 3 tests. The application does not yet run a general processing worker, so normal API uploads do not reach `READY`.

## Boundaries and data flow

```mermaid
flowchart LR
  U[Practice member] --> API[FastAPI API]
  API --> AUTH[Session, role, firm and workspace checks]
  AUTH --> INTAKE[Magic-byte and size validation]
  INTAKE --> STORE[Workspace-scoped file storage]
  INTAKE --> DB[(PostgreSQL: documents and queued jobs)]
  DB --> CLAIM[Implemented claim and lease primitives]
  CLAIM -. general extraction/indexing worker not implemented .-> READY[READY documents]
  READY -. search/chat not implemented .-> Q[Answer with page citation]
```

Firm and workspace IDs are derived from the authenticated membership and enforced server-side. Storage paths and database records carry firm/workspace scope. Cross-firm and unassigned workspace requests are denied without exposing resource existence.

## Capacity assumptions and limits

- Slot tables enforce a global maximum of 4 claimed jobs and a maximum of 2 jobs per firm.
- Claims use PostgreSQL row locks and `SKIP LOCKED`; test connections use a 5-second lock timeout and 30-second statement timeout.
- No production traffic, backlog, or deployment capacity has been measured. OCR throughput, indexing capacity, and hosting cost are therefore not estimated.
- Per-firm fairness is selected from persisted job-attempt history. The claim tests passed repeated contention runs, but they do not establish production-scale capacity.

## Incomplete processing path

General extraction, OCR, retries, indexing publication, search/chat, orphan cleanup, and composite tenant foreign keys remain incomplete. The local `worker.demo` command handles only a selectable-text PDF for a narrow offline demonstration; it is not the production worker or an external deployment.
