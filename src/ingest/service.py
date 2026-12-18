"""Upload intake validation, atomic storage writes, and workspace-scoped deduplication."""

from __future__ import annotations

import hashlib
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from src.config import get_settings
from src.db.models import Document, Job
from src.db.repository import TenantRepository, WorkspaceContext


def format_display_status(internal_status: str, attempt: int) -> str:
    if internal_status == "QUEUED":
        return "Queued (retrying)" if attempt > 0 else "Queued"
    if internal_status in ("PROCESSING", "EXTRACTED", "INDEXING"):
        return "Processing"
    if internal_status == "READY":
        return "Ready"
    if internal_status == "FAILED":
        return "Failed"
    return "Processing"


def detect_mime_by_magic(data: bytes) -> str | None:
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    return None


def sanitize_filename(raw_name: str | None) -> str:
    if not raw_name:
        return "upload"
    cleaned = Path(raw_name).name.strip()
    return (cleaned or "upload")[:255]


def _serialize_document_status(doc: Document, job: Job, *, deduplicated: bool) -> dict:
    created_at = doc.created_at or datetime.now(UTC)
    updated_at = job.updated_at or doc.updated_at or created_at
    return {
        "document_id": doc.id,
        "job_id": job.id,
        "batch_id": doc.batch_id,
        "firm_id": doc.firm_id,
        "client_workspace_id": doc.client_workspace_id,
        "filename": doc.filename,
        "mime_type": doc.mime_type,
        "sha256": doc.sha256,
        "deduplicated": deduplicated,
        "internal_status": job.status,
        "display_status": format_display_status(job.status, job.attempt),
        "failure_stage": job.failure_stage,
        "failure_reason": job.failure_reason,
        "needs_review": doc.needs_review,
        "attempt": job.attempt,
        "max_attempts": job.max_attempts,
        "created_at": created_at.isoformat(),
        "updated_at": updated_at.isoformat(),
    }


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def intake_document(
    db: Session,
    ctx: WorkspaceContext,
    raw_bytes: bytes,
    raw_filename: str | None,
    batch_id: str | None = None,
) -> dict:
    """Validate magic bytes/limits, write file safely, and deduplicate by (workspace_id, sha256)."""
    settings = get_settings()

    if not raw_bytes:
        raise HTTPException(
            status_code=400,
            detail={"code": "UNSUPPORTED_FILE_TYPE", "message": "Empty file"},
        )

    mime_type = detect_mime_by_magic(raw_bytes)
    if mime_type is None:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "UNSUPPORTED_FILE_TYPE",
                "message": "Unsupported file type; only PDF, PNG, and JPEG are accepted",
            },
        )

    max_bytes = (
        settings.max_pdf_bytes if mime_type == "application/pdf" else settings.max_image_bytes
    )
    if len(raw_bytes) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail={
                "code": "FILE_TOO_LARGE",
                "message": f"File exceeds limit of {max_bytes} bytes",
            },
        )

    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    filename = sanitize_filename(raw_filename)
    doc_id = str(uuid.uuid4())
    job_id = str(uuid.uuid4())

    rel_storage = f"{ctx.firm_id}/{ctx.workspace_id}/{doc_id}"
    final_path = settings.storage_dir / ctx.firm_id / ctx.workspace_id / doc_id
    tmp_path = final_path.with_suffix(".tmp")
    repo = TenantRepository(db, ctx)
    try:
        final_path.parent.mkdir(parents=True, exist_ok=True)
        # Write .tmp -> fsync -> atomic rename BEFORE DB commit so committed docs never lack bytes.
        with open(tmp_path, "wb") as f:
            f.write(raw_bytes)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, final_path)

        ws = repo.get_workspace(ctx.workspace_id, for_update=True)
        if ws is None:
            raise HTTPException(status_code=404, detail="Workspace not found")

        existing = repo.get_document_by_sha256(sha256_hex)
        if existing is not None:
            _safe_unlink(final_path)
            existing_doc, existing_job = existing
            response = _serialize_document_status(existing_doc, existing_job, deduplicated=True)
            # Release the workspace FOR UPDATE lock before another duplicate request waits on it.
            db.commit()
            return response

        if mime_type == "application/pdf":
            pdf_count = db.execute(
                select(func.count())
                .select_from(Document)
                .where(
                    Document.firm_id == ctx.firm_id,
                    Document.client_workspace_id == ctx.workspace_id,
                    Document.mime_type == "application/pdf",
                )
            ).scalar_one()
            if pdf_count >= settings.max_pdfs_per_workspace:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "WORKSPACE_FILE_LIMIT_EXCEEDED",
                        "message": "Workspace PDF limit reached",
                    },
                )
        else:
            img_count = db.execute(
                select(func.count())
                .select_from(Document)
                .where(
                    Document.firm_id == ctx.firm_id,
                    Document.client_workspace_id == ctx.workspace_id,
                    Document.mime_type != "application/pdf",
                )
            ).scalar_one()
            if img_count >= settings.max_images_per_workspace:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "WORKSPACE_FILE_LIMIT_EXCEEDED",
                        "message": "Workspace image limit reached",
                    },
                )

        dialect = db.bind.dialect.name if db.bind is not None else "postgresql"
        if dialect == "postgresql":
            stmt = (
                pg_insert(Document)
                .values(
                    id=doc_id,
                    firm_id=ctx.firm_id,
                    client_workspace_id=ctx.workspace_id,
                    batch_id=batch_id,
                    latest_job_id=job_id,
                    filename=filename,
                    mime_type=mime_type,
                    byte_size=len(raw_bytes),
                    sha256=sha256_hex,
                    storage_path=rel_storage,
                    needs_review=False,
                )
                .on_conflict_do_nothing(index_elements=["client_workspace_id", "sha256"])
                .returning(Document.id)
            )
            inserted_id = db.execute(stmt).scalar_one_or_none()
            if inserted_id is None:
                _safe_unlink(final_path)
                dup = repo.get_document_by_sha256(sha256_hex)
                assert dup is not None
                existing_doc, existing_job = dup
                response = _serialize_document_status(existing_doc, existing_job, deduplicated=True)
                db.commit()
                return response
            doc = db.get(Document, inserted_id)
            assert doc is not None
        else:
            doc = Document(
                id=doc_id,
                firm_id=ctx.firm_id,
                client_workspace_id=ctx.workspace_id,
                batch_id=batch_id,
                latest_job_id=job_id,
                filename=filename,
                mime_type=mime_type,
                byte_size=len(raw_bytes),
                sha256=sha256_hex,
                storage_path=rel_storage,
                needs_review=False,
            )
            db.add(doc)
            db.flush()

        job = Job(
            id=job_id,
            firm_id=ctx.firm_id,
            client_workspace_id=ctx.workspace_id,
            document_id=doc.id,
            status="QUEUED",
            needs_ocr=(mime_type != "application/pdf"),
            attempt=0,
            max_attempts=3,
        )
        db.add(job)
        db.commit()
        db.refresh(doc)
        db.refresh(job)
        return _serialize_document_status(doc, job, deduplicated=False)
    except Exception:
        db.rollback()
        _safe_unlink(final_path)
        _safe_unlink(tmp_path)
        raise
