"""Small worker-side persistence helpers used by the job state machine."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import case, false, func, or_, select, update
from sqlalchemy.orm import Session

from src.db.models import FirmSlot, GlobalSlot, Job, JobAttempt

LEASE_SECONDS = 120
MAX_CANDIDATE_RETRIES_PER_POLL = 8


def _ocr_claim_guard(ocr_available: bool):
    return or_(Job.needs_ocr.is_(False), Job.needs_ocr.is_(True) if ocr_available else false())


def _last_claimed_firm_id(db: Session) -> str | None:
    return db.scalar(
        select(JobAttempt.firm_id)
        .order_by(JobAttempt.started_at.desc(), JobAttempt.id.desc())
        .limit(1)
    )


def select_next_firm_round_robin(
    db: Session,
    *,
    after_firm_id: str | None = None,
    ocr_available: bool,
    now: datetime | None = None,
) -> str | None:
    """Select an eligible firm in round-robin order without taking row locks."""
    current_time = now or datetime.now(UTC)
    cursor = after_firm_id if after_firm_id is not None else _last_claimed_firm_id(db)
    has_open_firm_slot = (
        select(FirmSlot.slot_no)
        .where(FirmSlot.firm_id == Job.firm_id, FirmSlot.job_id.is_(None))
        .exists()
    )
    eligible_firms = list(
        db.scalars(
            select(Job.firm_id)
            .where(
                Job.status == "QUEUED",
                Job.next_run_at <= current_time,
                Job.attempt < Job.max_attempts,
                _ocr_claim_guard(ocr_available),
                has_open_firm_slot,
            )
            .distinct()
        )
    )
    if not eligible_firms:
        return None
    if cursor is None:
        eligible_firms.sort()
    else:
        eligible_firms.sort(key=lambda firm_id: (firm_id <= cursor, firm_id))
    return eligible_firms[0]


def _next_queued_job_for_firm(
    db: Session,
    firm_id: str,
    *,
    ocr_available: bool,
    now: datetime,
) -> Job | None:
    return db.scalars(
        select(Job)
        .where(
            Job.firm_id == firm_id,
            Job.status == "QUEUED",
            Job.next_run_at <= now,
            Job.attempt < Job.max_attempts,
            _ocr_claim_guard(ocr_available),
        )
        .order_by(Job.created_at, Job.id)
        .limit(1)
    ).first()


def _lock_first_open_global_slot(db: Session) -> GlobalSlot | None:
    return db.scalars(
        select(GlobalSlot)
        .where(GlobalSlot.job_id.is_(None))
        .order_by(GlobalSlot.slot_no)
        .limit(1)
        .with_for_update(skip_locked=True)
    ).first()


def _lock_first_open_firm_slot(db: Session, firm_id: str) -> FirmSlot | None:
    return db.scalars(
        select(FirmSlot)
        .where(FirmSlot.firm_id == firm_id, FirmSlot.job_id.is_(None))
        .order_by(FirmSlot.slot_no)
        .limit(1)
        .with_for_update(skip_locked=True)
    ).first()


def claim_next_job(
    db: Session,
    *,
    worker_id: str,
    ocr_available: bool,
    now: datetime | None = None,
) -> Job | None:
    """Claim one queued job with bounded firm-first round-robin retries."""
    current_time = now or datetime.now(UTC)
    after_firm_id = None

    for _candidate_try in range(MAX_CANDIDATE_RETRIES_PER_POLL):
        firm_id = select_next_firm_round_robin(
            db,
            after_firm_id=after_firm_id,
            ocr_available=ocr_available,
            now=current_time,
        )
        if firm_id is None:
            db.rollback()
            return None
        after_firm_id = firm_id
        candidate = _next_queued_job_for_firm(
            db,
            firm_id,
            ocr_available=ocr_available,
            now=current_time,
        )
        if candidate is None:
            db.rollback()
            continue

        try:
            # Candidate selection is lock-free. Acquire slots in the required
            # global_slots -> firm_slots -> jobs order.
            global_slot = _lock_first_open_global_slot(db)
            if global_slot is None:
                db.rollback()
                return None
            firm_slot = _lock_first_open_firm_slot(db, firm_id)
            if firm_slot is None:
                db.rollback()
                continue

            reserved_global = (
                db.execute(
                    update(GlobalSlot)
                    .where(
                        GlobalSlot.slot_no == global_slot.slot_no,
                        GlobalSlot.job_id.is_(None),
                    )
                    .values(job_id=candidate.id, lease_version=-1)
                ).rowcount
                or 0
            )
            reserved_firm = (
                db.execute(
                    update(FirmSlot)
                    .where(
                        FirmSlot.firm_id == firm_id,
                        FirmSlot.slot_no == firm_slot.slot_no,
                        FirmSlot.job_id.is_(None),
                    )
                    .values(job_id=candidate.id, lease_version=-1)
                ).rowcount
                or 0
            )
            if reserved_global != 1 or reserved_firm != 1:
                db.rollback()
                continue

            # This single conditional UPDATE rechecks every eligibility guard.
            claimed_row = db.execute(
                update(Job)
                .where(
                    Job.id == candidate.id,
                    Job.status == "QUEUED",
                    Job.next_run_at <= current_time,
                    Job.attempt < Job.max_attempts,
                    _ocr_claim_guard(ocr_available),
                )
                .values(
                    status=case(
                        (Job.last_completed_stage == "extraction", "INDEXING"),
                        else_="PROCESSING",
                    ),
                    attempt=Job.attempt + 1,
                    lease_owner=worker_id,
                    lease_version=Job.lease_version + 1,
                    lease_expires_at=current_time + timedelta(seconds=LEASE_SECONDS),
                    updated_at=func.now(),
                )
                .returning(Job.attempt, Job.lease_version)
                .execution_options(synchronize_session=False)
            ).one_or_none()
            if claimed_row is None:
                db.rollback()
                continue

            attempt_number, new_lease_version = claimed_row
            global_updated = (
                db.execute(
                    update(GlobalSlot)
                    .where(
                        GlobalSlot.slot_no == global_slot.slot_no,
                        GlobalSlot.job_id == candidate.id,
                        GlobalSlot.lease_version == -1,
                    )
                    .values(lease_version=new_lease_version)
                ).rowcount
                or 0
            )
            firm_updated = (
                db.execute(
                    update(FirmSlot)
                    .where(
                        FirmSlot.firm_id == firm_id,
                        FirmSlot.slot_no == firm_slot.slot_no,
                        FirmSlot.job_id == candidate.id,
                        FirmSlot.lease_version == -1,
                    )
                    .values(lease_version=new_lease_version)
                ).rowcount
                or 0
            )
            if global_updated != 1 or firm_updated != 1:
                db.rollback()
                continue

            db.add(
                JobAttempt(
                    firm_id=candidate.firm_id,
                    client_workspace_id=candidate.client_workspace_id,
                    job_id=candidate.id,
                    attempt_number=attempt_number,
                    lease_version=new_lease_version,
                    worker_id=worker_id,
                    status="PROCESSING",
                )
            )
            db.flush()
            db.refresh(candidate)
            db.commit()
            return candidate
        except Exception:
            db.rollback()
            raise

    db.rollback()
    return None


def release_slots(
    db: Session,
    *,
    job_id: str,
    lease_version: int,
    commit: bool = True,
    prelocked: bool = False,
) -> int:
    """Release this job's slots once, matching both job ID and fencing version.

    Locks follow the global_slots -> firm_slots order. ``prelocked`` is used by
    the reaper after it has acquired both sets of locks before locking the job.
    """
    try:
        if not prelocked:
            db.execute(
                select(GlobalSlot.slot_no)
                .where(
                    GlobalSlot.job_id == job_id,
                    GlobalSlot.lease_version == lease_version,
                )
                .order_by(GlobalSlot.slot_no)
                .with_for_update()
            ).all()
            db.execute(
                select(FirmSlot.firm_id, FirmSlot.slot_no)
                .where(
                    FirmSlot.job_id == job_id,
                    FirmSlot.lease_version == lease_version,
                )
                .order_by(FirmSlot.firm_id, FirmSlot.slot_no)
                .with_for_update()
            ).all()

        global_rows = (
            db.execute(
                update(GlobalSlot)
                .where(
                    GlobalSlot.job_id == job_id,
                    GlobalSlot.lease_version == lease_version,
                )
                .values(job_id=None, lease_version=None)
                .execution_options(synchronize_session=False)
            ).rowcount
            or 0
        )
        firm_rows = (
            db.execute(
                update(FirmSlot)
                .where(
                    FirmSlot.job_id == job_id,
                    FirmSlot.lease_version == lease_version,
                )
                .values(job_id=None, lease_version=None)
                .execution_options(synchronize_session=False)
            ).rowcount
            or 0
        )
        if commit:
            db.commit()
        return global_rows + firm_rows
    except Exception:
        db.rollback()
        raise
