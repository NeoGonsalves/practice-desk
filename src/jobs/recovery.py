"""Lease expiry recovery for persisted jobs."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from src.db.models import FirmSlot, GlobalSlot, Job, JobAttempt
from src.jobs.state_machine import fenced_status_update
from src.jobs.worker import release_slots


def reap_expired_jobs(db: Session, *, now: datetime | None = None) -> int:
    """Fence expired workers, then release their slots using the old lease version."""
    timestamp = now or datetime.now(UTC)
    candidates = db.execute(
        select(Job.id, Job.firm_id, Job.lease_owner, Job.lease_version)
        .where(
            Job.status.in_(("PROCESSING", "EXTRACTED", "INDEXING")),
            Job.lease_expires_at.is_not(None),
            Job.lease_expires_at < timestamp,
        )
        .order_by(Job.lease_expires_at, Job.id)
    ).all()

    reclaimed = 0
    for job_id, firm_id, observed_owner, observed_version in candidates:
        # The documented lock order is global_slots -> firm_slots -> jobs.
        db.execute(
            select(GlobalSlot.slot_no)
            .where(
                GlobalSlot.job_id == job_id,
                GlobalSlot.lease_version == observed_version,
            )
            .order_by(GlobalSlot.slot_no)
            .with_for_update()
        ).all()
        db.execute(
            select(FirmSlot.slot_no)
            .where(
                FirmSlot.firm_id == firm_id,
                FirmSlot.job_id == job_id,
                FirmSlot.lease_version == observed_version,
            )
            .order_by(FirmSlot.slot_no)
            .with_for_update()
        ).all()
        job = db.execute(select(Job).where(Job.id == job_id).with_for_update()).scalar_one_or_none()
        if (
            job is None
            or job.lease_owner != observed_owner
            or job.lease_version != observed_version
            or job.status not in {"PROCESSING", "EXTRACTED", "INDEXING"}
            or job.lease_expires_at is None
            or job.lease_expires_at >= timestamp
        ):
            db.rollback()
            continue

        old_version = job.lease_version
        old_status = job.status
        exhausted = job.attempt >= job.max_attempts
        next_status = "FAILED" if exhausted else "QUEUED"
        values = {
            "lease_version": old_version + 1,
            "lease_owner": None,
            "lease_expires_at": None,
            "next_run_at": timestamp,
        }
        if exhausted:
            values.update(
                failure_code="MAX_RETRIES_EXHAUSTED",
                failure_reason="Max attempts exceeded after lease expiry",
            )

        try:
            fenced_status_update(
                db,
                job_id,
                observed_owner,
                old_version,
                old_status,
                next_status,
                values=values,
                extra_conditions=(Job.lease_expires_at < timestamp,),
            )
            db.execute(
                update(JobAttempt)
                .where(
                    JobAttempt.job_id == job_id,
                    JobAttempt.lease_version == old_version,
                    JobAttempt.status == "PROCESSING",
                )
                .values(status="EXPIRED", finished_at=timestamp)
                .execution_options(synchronize_session=False)
            )
            release_slots(
                db,
                job_id=job_id,
                lease_version=old_version,
                commit=False,
                prelocked=True,
            )
            db.commit()
            reclaimed += 1
        except Exception:
            db.rollback()
            raise

    return reclaimed
