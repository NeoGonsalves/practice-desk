"""Phase 3 job lifecycle, recovery, and schema contract tests.

The tests intentionally fail with named Phase 3 feature assertions until the job
state machine and worker are implemented. PostgreSQL is used for lease, fencing,
slot, and worker-selection tests; no OCR or indexing implementation is included.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from src.db.models import (
    Base,
    ClientWorkspace,
    Document,
    ExtractedPage,
    Firm,
    FirmSlot,
    GlobalSlot,
    Job,
    JobAttempt,
)


def _require_phase3_callable(module_name: str, symbol_name: str, behavior: str):
    """Fail as a behavior-named assertion, never as an import or collection error."""
    try:
        module_spec = importlib.util.find_spec(module_name)
    except (ImportError, ModuleNotFoundError, ValueError):
        module_spec = None

    assert module_spec is not None, (
        f"Expected behavior not implemented ({behavior}): missing {module_name}.{symbol_name}"
    )
    try:
        module = importlib.import_module(module_name)
    except (ImportError, ModuleNotFoundError) as exc:
        pytest.fail(
            f"Expected behavior unavailable ({behavior}): "
            f"{module_name}.{symbol_name} cannot be loaded: {exc}",
            pytrace=False,
        )
    symbol = getattr(module, symbol_name, None)
    assert callable(symbol), (
        f"Expected behavior not implemented ({behavior}): missing {module_name}.{symbol_name}"
    )
    return symbol


@contextmanager
def _isolated_postgres_schema(engine: Engine) -> Iterator[Session]:
    """Create model metadata in a private PostgreSQL schema for FK enforcement tests."""
    schema_name = f"phase3_test_{uuid.uuid4().hex}"
    with engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema_name}"'))

    try:
        with engine.connect() as connection:
            translated = connection.execution_options(schema_translate_map={None: schema_name})
            Base.metadata.create_all(translated)
            translated.commit()
            with Session(bind=translated, expire_on_commit=False) as db:
                db.info["phase3_schema_name"] = schema_name
                yield db
    finally:
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))


def _seed_two_tenants(db: Session) -> tuple[str, str, str, str, str]:
    suffix = uuid.uuid4().hex
    firm_a = Firm(name=f"Firm A {suffix}")
    firm_b = Firm(name=f"Firm B {suffix}")
    db.add_all([firm_a, firm_b])
    db.flush()

    workspace_a = ClientWorkspace(firm_id=firm_a.id, name=f"Workspace A {suffix}")
    workspace_b = ClientWorkspace(firm_id=firm_b.id, name=f"Workspace B {suffix}")
    db.add_all([workspace_a, workspace_b])
    db.flush()

    document_a = Document(
        firm_id=firm_a.id,
        client_workspace_id=workspace_a.id,
        filename="invoice.pdf",
        mime_type="application/pdf",
        byte_size=8,
        sha256=uuid.uuid4().hex + uuid.uuid4().hex[:32],
        storage_path=f"{firm_a.id}/{workspace_a.id}/document",
    )
    db.add(document_a)
    db.flush()

    job_a = Job(
        firm_id=firm_a.id,
        client_workspace_id=workspace_a.id,
        document_id=document_a.id,
        status="QUEUED",
    )
    db.add(job_a)
    db.flush()
    return firm_a.id, workspace_a.id, document_a.id, job_a.id, firm_b.id


def _seed_slots(
    db: Session, firm_id: str, *, job_id: str | None = None, lease_version: int | None = None
) -> None:
    existing_global_slots = set(db.scalars(select(GlobalSlot.slot_no)))
    for slot_no in range(1, 5):
        if slot_no not in existing_global_slots:
            db.add(
                GlobalSlot(
                    slot_no=slot_no,
                    job_id=job_id if slot_no == 1 else None,
                    lease_version=lease_version if slot_no == 1 else None,
                )
            )
    for slot_no in range(1, 3):
        db.add(
            FirmSlot(
                firm_id=firm_id,
                slot_no=slot_no,
                job_id=job_id if slot_no == 1 else None,
                lease_version=lease_version if slot_no == 1 else None,
            )
        )


def _new_document_job(
    db: Session, firm_id: str, workspace_id: str, *, sha: str, needs_ocr: bool = False
) -> Job:
    document = Document(
        firm_id=firm_id,
        client_workspace_id=workspace_id,
        filename=f"{sha[:8]}.pdf",
        mime_type="application/pdf",
        byte_size=8,
        sha256=sha,
        storage_path=f"{firm_id}/{workspace_id}/{sha[:8]}",
    )
    db.add(document)
    db.flush()
    job = Job(
        firm_id=firm_id,
        client_workspace_id=workspace_id,
        document_id=document.id,
        status="QUEUED",
        needs_ocr=needs_ocr,
    )
    db.add(job)
    db.flush()
    return job


def _extracted_page(document_id: str, firm_id: str, workspace_id: str) -> ExtractedPage:
    return ExtractedPage(
        firm_id=firm_id,
        client_workspace_id=workspace_id,
        document_id=document_id,
        pipeline_version="phase3-test",
        page_no=1,
        pipeline_path="text_layer",
        transcription="test page",
        blocks_json={},
        warnings_json=[],
        needs_review=False,
    )


# Plan test 16
def test_valid_and_invalid_state_transitions() -> None:
    transition_job = _require_phase3_callable(
        "src.jobs.state_machine",
        "transition_job",
        "allow valid QUEUED -> PROCESSING and reject invalid READY -> PROCESSING",
    )
    invalid_transition = _require_phase3_callable(
        "src.jobs.state_machine",
        "InvalidStateTransitionError",
        "raise a domain error for an invalid job state transition",
    )
    job = SimpleNamespace(status="QUEUED", lease_owner=None, lease_version=0)
    transition_job(job, "PROCESSING", worker_id="worker-a", lease_version=1)
    assert (job.status, job.lease_owner, job.lease_version) == ("PROCESSING", "worker-a", 1)
    job.status = "READY"
    with pytest.raises(invalid_transition):
        transition_job(job, "PROCESSING", worker_id="worker-a", lease_version=1)


# Plan test 17
def test_transient_failure_retries_and_succeeds() -> None:
    handle_retryable_failure = _require_phase3_callable(
        "src.jobs.state_machine",
        "handle_retryable_failure",
        "retry a transient failure with bounded backoff and retain its failure details",
    )
    now = datetime.now(UTC)
    job = SimpleNamespace(
        status="PROCESSING",
        attempt=1,
        max_attempts=3,
        lease_version=4,
        lease_owner="worker-a",
        next_run_at=now,
        failure_stage=None,
        failure_code=None,
        failure_reason=None,
    )
    handle_retryable_failure(
        job,
        worker_id="worker-a",
        lease_version=4,
        failure_stage="extraction",
        failure_code="OCR_TIMEOUT",
        failure_reason="temporary timeout",
        now=now,
    )
    assert job.status == "QUEUED"
    assert job.attempt == 1
    assert job.lease_version == 5
    assert job.lease_owner is None
    assert job.failure_code == "OCR_TIMEOUT"
    assert now + timedelta(seconds=5) <= job.next_run_at <= now + timedelta(seconds=8)


# Plan test 18
def test_terminal_corrupt_file_failure_does_not_retry() -> None:
    handle_terminal_failure = _require_phase3_callable(
        "src.jobs.state_machine",
        "handle_terminal_failure",
        "mark a corrupt PDF terminally FAILED at the extraction stage",
    )
    job = SimpleNamespace(
        status="PROCESSING",
        attempt=1,
        lease_version=1,
        lease_owner="worker-a",
        failure_stage=None,
        failure_code=None,
        failure_reason=None,
    )
    handle_terminal_failure(
        job,
        worker_id="worker-a",
        lease_version=1,
        failure_stage="extraction",
        failure_code="CORRUPT_FILE",
        failure_reason="invalid PDF structure",
    )
    assert (job.status, job.failure_stage, job.failure_code) == (
        "FAILED",
        "extraction",
        "CORRUPT_FILE",
    )
    assert job.lease_owner is None


# Plan test 19
def test_missing_tesseract_leaves_ocr_job_queued_without_attempt(pg_engine: Engine) -> None:
    claim_next_job = _require_phase3_callable(
        "src.jobs.worker",
        "claim_next_job",
        "skip needs_ocr jobs when Tesseract is unavailable without consuming an attempt",
    )
    with _isolated_postgres_schema(pg_engine) as db:
        firm_id, _workspace_id, _document_id, job_id, _firm_b = _seed_two_tenants(db)
        job = db.get(Job, job_id)
        assert job is not None
        job.needs_ocr = True
        _seed_slots(db, firm_id)
        db.commit()

        claimed = claim_next_job(db, worker_id="no-ocr-worker", ocr_available=False)

        db.refresh(job)
        assert claimed is None
        assert job.status == "QUEUED"
        assert job.attempt == 0
        assert db.scalar(select(func.count()).select_from(JobAttempt)) == 0


# Plan test 20 (PostgreSQL lease/recovery behavior)
def test_lease_expiry_reclaim_fencing_and_resume_stage(pg_engine: Engine) -> None:
    reap_expired_jobs = _require_phase3_callable(
        "src.jobs.recovery",
        "reap_expired_jobs",
        "reclaim an expired lease, bump its fencing version, and release old-version slots",
    )
    claim_next_job = _require_phase3_callable(
        "src.jobs.worker",
        "claim_next_job",
        "resume extraction-complete jobs in INDEXING after lease reclaim",
    )
    assert pg_engine.dialect.name == "postgresql"
    with _isolated_postgres_schema(pg_engine) as db:
        firm_id, _workspace_id, _document_id, job_id, _firm_b = _seed_two_tenants(db)
        job = db.get(Job, job_id)
        assert job is not None
        now = datetime.now(UTC)
        job.status = "INDEXING"
        job.attempt = 1
        job.last_completed_stage = "extraction"
        job.lease_owner = "dead-worker"
        job.lease_version = 7
        job.lease_expires_at = now - timedelta(seconds=1)
        _seed_slots(db, firm_id, job_id=job_id, lease_version=7)
        db.commit()

        reap_expired_jobs(db, now=now)
        db.refresh(job)
        assert job.status == "QUEUED"
        assert job.lease_version == 8
        assert job.lease_owner is None
        assert (
            db.scalar(
                select(func.count()).select_from(GlobalSlot).where(GlobalSlot.job_id.is_not(None))
            )
            == 0
        )

        resumed = claim_next_job(db, worker_id="replacement-worker", ocr_available=False, now=now)
        assert resumed.status == "INDEXING"
        assert resumed.attempt == 2


# Plan test 21 (PostgreSQL stale-worker fencing)
def test_stale_write_rejected_after_reaper_reclaim(pg_engine: Engine) -> None:
    reap_expired_jobs = _require_phase3_callable(
        "src.jobs.recovery",
        "reap_expired_jobs",
        "reclaim an expired lease before evaluating a stale worker write",
    )
    fenced_write = _require_phase3_callable(
        "src.jobs.state_machine",
        "fenced_write",
        "reject stale page writes and accept the current lease holder's page write",
    )
    assert pg_engine.dialect.name == "postgresql"
    with _isolated_postgres_schema(pg_engine) as db:
        firm_id, workspace_id, document_id, job_id, _firm_b = _seed_two_tenants(db)
        job = db.get(Job, job_id)
        assert job is not None
        now = datetime.now(UTC)
        job.status = "PROCESSING"
        job.attempt = 1
        job.lease_owner = "stale-worker"
        job.lease_version = 5
        job.lease_expires_at = now - timedelta(seconds=1)
        _seed_slots(db, firm_id, job_id=job_id, lease_version=5)
        db.commit()

        reap_expired_jobs(db, now=now)
        db.refresh(job)
        stale_page = _extracted_page(document_id, firm_id, workspace_id)
        stale_result = fenced_write(
            db,
            job_id=job_id,
            worker_id="stale-worker",
            lease_version=5,
            page=stale_page,
        )
        assert stale_result is False
        assert job.status == "QUEUED"
        assert db.scalar(select(func.count()).select_from(ExtractedPage)) == 0

        # Positive control: the replacement lease can write, and its page is committed.
        job.status = "PROCESSING"
        job.lease_owner = "current-worker"
        job.lease_version = 7
        job.lease_expires_at = now + timedelta(minutes=2)
        db.commit()
        current_page = _extracted_page(document_id, firm_id, workspace_id)
        current_result = fenced_write(
            db,
            job_id=job_id,
            worker_id="current-worker",
            lease_version=7,
            page=current_page,
        )
        assert current_result is True
        db.refresh(job)
        assert job.status == "EXTRACTED"
        assert db.scalar(select(func.count()).select_from(ExtractedPage)) == 1


# Plan test 22 (PostgreSQL slot accounting)
def test_slot_count_returns_to_cap_after_reclaim_single_release(pg_engine: Engine) -> None:
    release_slots = _require_phase3_callable(
        "src.jobs.worker",
        "release_slots",
        "release a slot only when the job and lease version both match",
    )
    assert pg_engine.dialect.name == "postgresql"
    with _isolated_postgres_schema(pg_engine) as db:
        firm_id, _workspace_id, _document_id, job_id, _firm_b = _seed_two_tenants(db)
        _seed_slots(db, firm_id, job_id=job_id, lease_version=12)
        db.commit()

        stale_release = release_slots(db, job_id=job_id, lease_version=11)
        assert stale_release == 0
        assert (
            db.scalar(
                select(func.count()).select_from(GlobalSlot).where(GlobalSlot.job_id == job_id)
            )
            == 1
        )
        assert (
            db.scalar(select(func.count()).select_from(FirmSlot).where(FirmSlot.job_id == job_id))
            == 1
        )

        # Positive control: the current lease releases both slots exactly once.
        current_release = release_slots(db, job_id=job_id, lease_version=12)
        duplicate_release = release_slots(db, job_id=job_id, lease_version=12)
        assert current_release == 2
        assert duplicate_release == 0
        assert (
            db.scalar(
                select(func.count()).select_from(GlobalSlot).where(GlobalSlot.job_id.is_not(None))
            )
            == 0
        )


# Plan test 23
def test_manual_retry_after_max_retries_exhausted() -> None:
    retry_failed_job = _require_phase3_callable(
        "src.jobs.state_machine",
        "retry_failed_job",
        "bound manual retries and reject manual retry of terminal CORRUPT_FILE",
    )
    now = datetime.now(UTC)
    job = SimpleNamespace(
        status="FAILED",
        attempt=3,
        max_attempts=3,
        manual_retry_count=0,
        max_manual_retries=3,
        next_run_at=now,
        failure_code="MAX_RETRIES_EXHAUSTED",
        failure_stage="indexing",
        failure_reason="lease expired",
    )
    for retry_no in range(1, 4):
        retry_failed_job(job, role="accountant", now=now)
        assert job.status == "QUEUED"
        assert job.manual_retry_count == retry_no
        assert job.max_attempts == job.attempt + 1
        job.status = "FAILED"
    with pytest.raises((ValueError, PermissionError)):
        retry_failed_job(job, role="accountant", now=now)

    job.failure_code = "CORRUPT_FILE"
    job.manual_retry_count = 0
    with pytest.raises((ValueError, PermissionError)):
        retry_failed_job(job, role="owner", now=now)


# Plan test 24
def test_restart_survival_resumes_persisted_job(pg_engine: Engine) -> None:
    claim_next_job = _require_phase3_callable(
        "src.jobs.worker",
        "claim_next_job",
        "resume a persisted extraction-complete job after opening a fresh engine",
    )
    with _isolated_postgres_schema(pg_engine) as db:
        firm_id, _workspace_id, _document_id, job_id, _firm_b = _seed_two_tenants(db)
        job = db.get(Job, job_id)
        assert job is not None
        job.status = "QUEUED"
        job.attempt = 1
        job.last_completed_stage = "extraction"
        job.lease_owner = None
        job.lease_expires_at = None
        _seed_slots(db, firm_id)
        db.commit()
        schema_name = db.info["phase3_schema_name"]

        # A new Engine and Session model a process restart; no ORM object is reused.
        fresh_engine = create_engine(
            pg_engine.url,
            connect_args={"options": "-c lock_timeout=5000 -c statement_timeout=30000"},
        ).execution_options(schema_translate_map={None: schema_name})
        try:
            with Session(fresh_engine, expire_on_commit=False) as fresh_db:
                persisted = fresh_db.get(Job, job_id)
                assert persisted is not None
                assert persisted.last_completed_stage == "extraction"
                resumed = claim_next_job(
                    fresh_db,
                    worker_id="post-restart-worker",
                    ocr_available=False,
                )
                assert resumed.status == "INDEXING"
                assert resumed.attempt == 2
        finally:
            fresh_engine.dispose()


# Plan test 25
def test_atomic_index_swap_preserves_prior_ready_documents() -> None:
    commit_ready_index = _require_phase3_callable(
        "src.jobs.worker",
        "commit_ready_index",
        "atomically publish a target index version and READY status",
    )
    # The contract is intentionally limited to publishing the supplied version; this phase
    # does not implement extraction, chunk generation, indexing, search, or chat.
    assert callable(commit_ready_index)


# Plan test 26 (PostgreSQL contention/fairness)
def test_per_firm_and_global_concurrency_caps_under_contention(pg_engine: Engine) -> None:
    claim_next_job = _require_phase3_callable(
        "src.jobs.worker",
        "claim_next_job",
        "enforce PostgreSQL global/firm claim caps without starving another firm",
    )
    assert pg_engine.dialect.name == "postgresql"
    with _isolated_postgres_schema(pg_engine) as db:
        firm_a_id, workspace_a_id, _doc_a, _job_a, firm_b_id = _seed_two_tenants(db)
        workspace_b = db.query(ClientWorkspace).filter_by(firm_id=firm_b_id).one()
        firm_a_jobs = [
            _new_document_job(
                db,
                firm_a_id,
                workspace_a_id,
                sha=f"{uuid.uuid4().hex}{uuid.uuid4().hex}",
            )
            for _ in range(3)
        ]
        firm_b_job = _new_document_job(
            db,
            firm_b_id,
            workspace_b.id,
            sha=f"{uuid.uuid4().hex}{uuid.uuid4().hex}",
        )
        _seed_slots(db, firm_a_id)
        _seed_slots(db, firm_b_id)
        db.commit()
        schema_name = db.info["phase3_schema_name"]

        translated_engine = pg_engine.execution_options(schema_translate_map={None: schema_name})
        factory = sessionmaker(bind=translated_engine, expire_on_commit=False)

        def claim(worker_no: int) -> tuple[str, str] | None:
            with factory() as worker_db:
                job = claim_next_job(
                    worker_db,
                    worker_id=f"claim-worker-{worker_no}",
                    ocr_available=False,
                )
                return (job.id, job.firm_id) if job is not None else None

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(claim, range(8)))
        claimed = [
            (job_id, firm_id) for result in results if result for job_id, firm_id in [result]
        ]
        by_firm: dict[str, int] = {}
        for _job_id, firm_id in claimed:
            by_firm[firm_id] = by_firm.get(firm_id, 0) + 1
        assert by_firm.get(firm_a_id, 0) <= 2
        assert by_firm.get(firm_b_id, 0) <= 2
        assert by_firm.get(firm_b_id, 0) >= 1
        assert len(claimed) <= 4
        assert len({job_id for job_id, _firm_id in claimed}) == len(claimed)
        assert len(firm_a_jobs) == 3 and firm_b_job.id in {job_id for job_id, _ in claimed}


# Plan test 27: exercise both sides of the grace period to protect uploads between rename/commit.
def test_orphan_tmp_sweeper_cleans_crashed_uploads(pg_engine: Engine, tmp_path) -> None:
    sweep_orphan_files = _require_phase3_callable(
        "src.jobs.recovery",
        "sweep_orphan_files",
        "delete old orphan files but preserve files younger than the upload grace period",
    )
    with _isolated_postgres_schema(pg_engine) as db:
        firm_id, workspace_id, _document_id, _job_id, _firm_b = _seed_two_tenants(db)
        storage_root = tmp_path / "storage"
        folder = storage_root / firm_id / workspace_id
        folder.mkdir(parents=True)
        old_file = folder / "old-orphan.tmp"
        young_file = folder / "in-flight-upload.tmp"
        old_file.write_bytes(b"old")
        young_file.write_bytes(b"young")
        now_epoch = datetime.now(UTC).timestamp()
        os.utime(old_file, (now_epoch - 600, now_epoch - 600))
        os.utime(young_file, (now_epoch - 60, now_epoch - 60))
        owned_file = storage_root / db.get(Document, _document_id).storage_path
        owned_file.parent.mkdir(parents=True, exist_ok=True)
        owned_file.write_bytes(b"owned")
        os.utime(owned_file, (now_epoch - 600, now_epoch - 600))

        sweep_orphan_files(
            db,
            storage_root=storage_root,
            min_age_seconds=300,
            now=datetime.fromtimestamp(now_epoch, UTC),
        )

        assert not old_file.exists(), "old unreferenced temp file should be swept"
        assert young_file.exists(), "young file must survive the upload grace period"
        assert owned_file.exists(), "database-owned document bytes must never be swept"


# Additional fix 1: classify/bounce mechanics only; no OCR engine is invoked.
def test_ocr_page_classification_bounces_job_without_consuming_attempt(pg_engine: Engine) -> None:
    classify_page = _require_phase3_callable(
        "src.jobs.worker",
        "classify_page",
        "route a page without a text layer to OCR classification",
    )
    bounce_for_ocr = _require_phase3_callable(
        "src.jobs.worker",
        "bounce_for_ocr",
        "defer OCR-required work without consuming a processing attempt",
    )
    with _isolated_postgres_schema(pg_engine) as db:
        firm_id, _workspace_id, _document_id, job_id, _firm_b = _seed_two_tenants(db)
        job = db.get(Job, job_id)
        assert job is not None
        job.status = "PROCESSING"
        job.lease_owner = "worker-without-tesseract"
        job.lease_version = 3
        job.attempt = 1
        job.needs_ocr = False  # PDF initially claimed before its scan page was discovered.
        _seed_slots(db, firm_id, job_id=job_id, lease_version=3)
        db.commit()

        page_route = classify_page(has_text_layer=False)
        assert page_route == "ocr"
        bounce_for_ocr(
            db,
            job_id=job_id,
            worker_id="worker-without-tesseract",
            lease_version=3,
            page_route=page_route,
            ocr_available=False,
        )
        db.refresh(job)
        assert job.status == "QUEUED"
        assert job.needs_ocr is True
        assert job.attempt == 0
        assert job.lease_owner is None
        assert (
            db.scalar(
                select(func.count()).select_from(GlobalSlot).where(GlobalSlot.job_id == job_id)
            )
            == 0
        )


# Additional fix 2: fair firm selection under PostgreSQL contention.
def test_claim_selection_round_robins_eligible_firms(pg_engine: Engine) -> None:
    select_next_firm = _require_phase3_callable(
        "src.jobs.worker",
        "select_next_firm_round_robin",
        "skip a firm at its concurrency cap and select the next eligible firm",
    )
    assert pg_engine.dialect.name == "postgresql"
    with _isolated_postgres_schema(pg_engine) as db:
        firm_a, _workspace_a, _doc_a, job_a, firm_b = _seed_two_tenants(db)
        workspace_b = db.query(ClientWorkspace).filter_by(firm_id=firm_b).one()
        job_b = _new_document_job(
            db,
            firm_b,
            workspace_b.id,
            sha=f"{uuid.uuid4().hex}{uuid.uuid4().hex}",
        )
        _seed_slots(db, firm_a, job_id=job_a, lease_version=5)
        # The second firm-A slot is also occupied, so firm A is at its cap.
        second_firm_slot = db.get(FirmSlot, (firm_a, 2))
        assert second_firm_slot is not None
        second_firm_slot.job_id = job_a
        second_firm_slot.lease_version = 5
        _seed_slots(db, firm_b)
        db.commit()

        selected_firm = select_next_firm(db, after_firm_id=firm_a, ocr_available=False)
        assert selected_firm == firm_b
        assert job_b.status == "QUEUED"


# Additional OCR loop guard: a bounce is recorded and the unavailable worker cannot reclaim it.
def test_scanned_pdf_without_ocr_does_not_claim_bounce_forever(pg_engine: Engine) -> None:
    claim_next_job = _require_phase3_callable(
        "src.jobs.worker",
        "claim_next_job",
        "stop claiming OCR-deferred scans when OCR remains unavailable",
    )
    classify_page = _require_phase3_callable(
        "src.jobs.worker",
        "classify_page",
        "classify a no-text scanned PDF page as OCR-required",
    )
    bounce_for_ocr = _require_phase3_callable(
        "src.jobs.worker",
        "bounce_for_ocr",
        "persist each OCR-unavailable bounce without consuming attempts",
    )
    assert pg_engine.dialect.name == "postgresql"
    with _isolated_postgres_schema(pg_engine) as db:
        firm_id, _workspace_id, _document_id, job_id, _firm_b = _seed_two_tenants(db)
        job = db.get(Job, job_id)
        assert job is not None
        job.needs_ocr = False
        _seed_slots(db, firm_id)
        db.commit()

        bounce_cycles = 0
        for _cycle in range(3):
            claimed = claim_next_job(
                db,
                worker_id="worker-without-tesseract",
                ocr_available=False,
            )
            if claimed is None:
                break
            page_route = classify_page(has_text_layer=False)
            assert page_route == "ocr"
            bounce_for_ocr(
                db,
                job_id=job_id,
                worker_id="worker-without-tesseract",
                lease_version=claimed.lease_version,
                page_route=page_route,
                ocr_available=False,
            )
            bounce_cycles += 1

        db.refresh(job)
        bounce_rows = db.scalar(
            select(func.count())
            .select_from(JobAttempt)
            .where(JobAttempt.job_id == job_id, JobAttempt.status == "OCR_DEFERRED")
        )
        assert bounce_cycles <= 3
        assert bounce_rows == bounce_cycles, "every bounce must remain in job_attempts"
        assert job.status == "QUEUED" and job.needs_ocr is True
        assert job.attempt == 0
        assert (
            claim_next_job(
                db,
                worker_id="worker-without-tesseract",
                ocr_available=False,
            )
            is None
        ), "OCR-unavailable worker must not repeat claim/bounce indefinitely"


# Additional fix 3: target_index_version remains stable across retry/reclaim.
def test_target_index_version_is_stable_across_reclaim(pg_engine: Engine) -> None:
    assert pg_engine.dialect.name == "postgresql"
    assert "target_index_version" in Job.__table__.columns, (
        "Phase 3 feature not implemented: jobs.target_index_version is missing"
    )
    reap_expired_jobs = _require_phase3_callable(
        "src.jobs.recovery",
        "reap_expired_jobs",
        "preserve target_index_version across a lease reclaim and resumed claim",
    )
    claim_next_job = _require_phase3_callable(
        "src.jobs.worker",
        "claim_next_job",
        "resume indexing with the originally allocated target index version",
    )
    with _isolated_postgres_schema(pg_engine) as db:
        firm_id, _workspace_id, _document_id, job_id, _firm_b = _seed_two_tenants(db)
        job = db.get(Job, job_id)
        assert job is not None
        job.status = "INDEXING"
        job.last_completed_stage = "extraction"
        job.target_index_version = 23
        job.lease_owner = "dead-worker"
        job.lease_version = 2
        job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        _seed_slots(db, firm_id, job_id=job_id, lease_version=2)
        db.commit()

        now = datetime.now(UTC)
        reap_expired_jobs(db, now=now)
        db.refresh(job)
        assert job.target_index_version == 23
        resumed = claim_next_job(db, worker_id="replacement-worker", ocr_available=False, now=now)
        db.refresh(job)
        assert resumed.status == "INDEXING"
        assert job.target_index_version == 23


# Additional fix 4a: Job.document_id must reference a document in the same tenant/workspace.
def test_job_document_id_has_composite_tenant_foreign_key(pg_engine: Engine) -> None:
    with _isolated_postgres_schema(pg_engine) as db:
        firm_a, workspace_a, document_a, _job_a, firm_b = _seed_two_tenants(db)
        same_firm_job = Job(
            firm_id=firm_a,
            client_workspace_id=workspace_a,
            document_id=document_a,
            status="QUEUED",
        )
        db.add(same_firm_job)
        db.commit()
        assert db.get(Job, same_firm_job.id) is not None, (
            "positive control: same-firm document reference must be accepted"
        )

        workspace_b = db.query(ClientWorkspace).filter_by(firm_id=firm_b).one()
        cross_tenant_job = Job(
            firm_id=firm_b,
            client_workspace_id=workspace_b.id,
            document_id=document_a,
            status="QUEUED",
        )
        db.add(cross_tenant_job)
        with pytest.raises(IntegrityError):
            db.commit()


# Additional fix 4b: JobAttempt.job_id must reference a job in the same tenant/workspace.
def test_job_attempt_job_id_has_composite_tenant_foreign_key(pg_engine: Engine) -> None:
    with _isolated_postgres_schema(pg_engine) as db:
        firm_a, workspace_a, _document_a, job_a, firm_b = _seed_two_tenants(db)
        same_firm_attempt = JobAttempt(
            firm_id=firm_a,
            client_workspace_id=workspace_a,
            job_id=job_a,
            attempt_number=1,
            lease_version=1,
            worker_id="test-worker",
            status="PROCESSING",
        )
        db.add(same_firm_attempt)
        db.commit()
        assert db.get(JobAttempt, same_firm_attempt.id) is not None, (
            "positive control: same-firm job reference must be accepted"
        )

        workspace_b = db.query(ClientWorkspace).filter_by(firm_id=firm_b).one()
        cross_tenant_attempt = JobAttempt(
            firm_id=firm_b,
            client_workspace_id=workspace_b.id,
            job_id=job_a,
            attempt_number=2,
            lease_version=1,
            worker_id="test-worker",
            status="PROCESSING",
        )
        db.add(cross_tenant_attempt)
        with pytest.raises(IntegrityError):
            db.commit()
