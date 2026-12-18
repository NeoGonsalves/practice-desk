"""Job state transitions and lease-fenced database writes."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, update
from sqlalchemy.orm import Session

from src.db.models import Job

logger = logging.getLogger(__name__)


class InvalidStateTransitionError(ValueError):
    """Raised when a job status move is not present in the plan's transition table."""


class StaleLeaseError(RuntimeError):
    """Raised when a fenced update no longer owns the current job lease."""


@dataclass(frozen=True)
class TransitionRule:
    from_statuses: tuple[str, ...]
    to_status: str
    trigger: str
    guard: str
    writes: tuple[str, ...]


# B2 is the single source of allowed status moves. Operational behavior for
# claiming, retries, OCR, indexing, and manual retry is implemented in later steps.
TRANSITIONS = (
    TransitionRule(
        (),
        "QUEUED",
        "valid upload intake",
        "magic bytes, size, workspace limits, no duplicate",
        ("documents", "job"),
    ),
    TransitionRule(
        ("QUEUED",),
        "PROCESSING",
        "worker claim",
        "due, under attempt budget, OCR allowed, slots available",
        ("status", "attempt", "lease", "slots", "job_attempt"),
    ),
    TransitionRule(
        ("QUEUED",),
        "INDEXING",
        "claim extraction-complete job",
        "due, under attempt budget, slots available",
        ("status", "attempt", "lease", "slots", "job_attempt"),
    ),
    TransitionRule(
        ("PROCESSING",),
        "QUEUED",
        "scan detected without OCR",
        "current status, owner, and lease version",
        ("needs_ocr", "status", "attempt", "lease", "slots", "job_attempt"),
    ),
    TransitionRule(
        ("PROCESSING",),
        "EXTRACTED",
        "validated extraction",
        "current status, owner, and lease version",
        ("extracted_pages", "status", "last_completed_stage"),
    ),
    TransitionRule(
        ("EXTRACTED",),
        "INDEXING",
        "start indexing",
        "current status, owner, and lease version",
        ("status",),
    ),
    TransitionRule(
        ("INDEXING",),
        "READY",
        "index version committed",
        "current status, owner, and lease version",
        ("chunks", "document_version", "status", "slots", "job_attempt"),
    ),
    TransitionRule(
        ("PROCESSING", "EXTRACTED", "INDEXING"),
        "QUEUED",
        "expired lease under attempt budget",
        "expired lease and attempt below maximum",
        ("status", "lease_version", "lease", "slots", "job_attempt"),
    ),
    TransitionRule(
        ("PROCESSING", "EXTRACTED", "INDEXING"),
        "FAILED",
        "expired lease at attempt limit",
        "expired lease and attempt at maximum",
        ("status", "failure", "lease_version", "lease", "slots", "job_attempt"),
    ),
    TransitionRule(
        ("PROCESSING", "EXTRACTED", "INDEXING"),
        "QUEUED",
        "retryable failure",
        "current status, owner, and lease version; attempt below maximum",
        ("status", "failure", "backoff", "lease_version", "lease", "slots", "job_attempt"),
    ),
    TransitionRule(
        ("PROCESSING", "EXTRACTED", "INDEXING"),
        "FAILED",
        "terminal failure or exhausted attempts",
        "current status, owner, and lease version",
        ("status", "failure", "lease_version", "lease", "slots", "job_attempt"),
    ),
    TransitionRule(
        ("FAILED",),
        "QUEUED",
        "authorized manual retry",
        "retryable reason and remaining manual retry allowance",
        ("status", "manual_retry_count", "max_attempts", "next_run_at", "failure"),
    ),
)


def _require_transition(current_status: str, new_status: str) -> TransitionRule:
    for rule in TRANSITIONS:
        if current_status in rule.from_statuses and new_status == rule.to_status:
            return rule
    message = f"Invalid job state transition: {current_status} -> {new_status}"
    logger.warning(message)
    raise InvalidStateTransitionError(message)


def transition_job(
    job: Any,
    new_status: str,
    *,
    worker_id: str,
    lease_version: int,
) -> None:
    """Apply a table-approved transition to a job-like object.

    This small operation is used by the state-machine unit contract. Database
    transitions that persist a lease are performed by ``fenced_status_update``.
    """
    _require_transition(job.status, new_status)

    if job.status == "QUEUED" and new_status in {"PROCESSING", "INDEXING"}:
        if job.lease_owner is not None or lease_version <= job.lease_version:
            message = "Queued job claim requires an unleased job and a newer lease version"
            logger.warning(message)
            raise StaleLeaseError(message)
        job.status = new_status
        job.lease_owner = worker_id
        job.lease_version = lease_version
        return

    if job.lease_owner != worker_id or job.lease_version != lease_version:
        message = "Job transition rejected because worker lease is stale"
        logger.warning(message)
        raise StaleLeaseError(message)

    job.status = new_status


def fenced_status_update(
    db: Session,
    job_id: str,
    worker_id: str,
    lease_version: int,
    expected_status: str,
    new_status: str,
    *,
    values: dict[str, Any] | None = None,
    extra_conditions: tuple[Any, ...] = (),
) -> int:
    """Update a job only for the current owner, version, and expected status.

    A stale update rolls back the transaction before raising, so callers cannot
    leave page or slot writes behind when the fence fails.
    """
    _require_transition(expected_status, new_status)
    statement = (
        update(Job)
        .where(
            Job.id == job_id,
            Job.status == expected_status,
            Job.lease_owner == worker_id,
            Job.lease_version == lease_version,
            *extra_conditions,
        )
        .values(status=new_status, updated_at=func.now(), **(values or {}))
        .execution_options(synchronize_session=False)
    )
    result = db.execute(statement)
    rowcount = result.rowcount or 0
    if rowcount == 0:
        db.rollback()
        raise StaleLeaseError(
            f"Fenced transition rejected for job {job_id}: stale owner, version, or status"
        )
    return rowcount


def fenced_write(
    db: Session,
    *,
    job_id: str,
    worker_id: str,
    lease_version: int,
    page: Any,
) -> bool:
    """Persist an extracted page and advance PROCESSING -> EXTRACTED atomically."""
    db.add(page)
    try:
        db.flush()
        fenced_status_update(
            db,
            job_id,
            worker_id,
            lease_version,
            "PROCESSING",
            "EXTRACTED",
            values={"last_completed_stage": "extraction"},
        )
    except StaleLeaseError:
        return False
    except Exception:
        db.rollback()
        raise
    db.commit()
    return True
