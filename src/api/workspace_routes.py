"""Workspace management, assignment, intake, citation, and export routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile, status
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.auth.dependencies import (
    get_workspace_context,
    require_firm_roles,
    require_workspace_roles,
)
from src.config import get_settings
from src.db.models import ClientWorkspace, WorkspaceAssignment
from src.db.repository import AuthContext, TenantRepository, WorkspaceContext
from src.db.session import get_db
from src.ingest.service import (
    _serialize_document_status,
    detect_mime_by_magic,
    intake_document,
)

router = APIRouter(prefix="/api/workspaces", tags=["workspaces"])


class CreateWorkspaceRequest(BaseModel):
    name: str


class AssignUserRequest(BaseModel):
    user_id: str


async def read_upload_with_limit(file: UploadFile) -> bytes:
    """Read only up to the detected type's configured limit plus one byte."""
    settings = get_settings()
    prefix = await file.read(8)
    mime_type = detect_mime_by_magic(prefix)
    if mime_type is None:
        # Intake returns the standard unsupported/empty-file response based on these bytes.
        return prefix

    max_bytes = (
        settings.max_pdf_bytes if mime_type == "application/pdf" else settings.max_image_bytes
    )
    data = bytearray(prefix)
    while len(data) <= max_bytes:
        chunk = await file.read(min(64 * 1024, max_bytes + 1 - len(data)))
        if not chunk:
            break
        data.extend(chunk)

    if len(data) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail={
                "code": "FILE_TOO_LARGE",
                "message": f"File exceeds limit of {max_bytes} bytes",
            },
        )
    return bytes(data)


@router.post("", status_code=status.HTTP_201_CREATED)
def create_workspace(
    payload: CreateWorkspaceRequest,
    auth: AuthContext = Depends(require_firm_roles("owner", "admin")),
    db: Session = Depends(get_db),
) -> dict:
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Workspace name required")
    ws = ClientWorkspace(firm_id=auth.firm_id, name=name)
    db.add(ws)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Workspace name already exists") from exc
    return {"workspace_id": ws.id, "firm_id": ws.firm_id, "name": ws.name}


@router.post("/{workspace_id}/assignments")
def assign_user(
    workspace_id: str,
    payload: AssignUserRequest,
    auth: AuthContext = Depends(require_firm_roles("owner", "admin")),
    db: Session = Depends(get_db),
) -> dict:
    repo = TenantRepository(db, auth)
    ws = repo.get_workspace(workspace_id)
    if ws is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    target_member = repo.get_active_membership_by_user(payload.user_id)
    if target_member is None:
        raise HTTPException(status_code=404, detail="Member not found")

    existing = repo.get_assignment(workspace_id, payload.user_id)
    if existing is None:
        db.add(
            WorkspaceAssignment(
                firm_id=auth.firm_id,
                client_workspace_id=workspace_id,
                user_id=payload.user_id,
            )
        )
        db.commit()
    return {"workspace_id": workspace_id, "user_id": payload.user_id, "assigned": True}


@router.delete("/{workspace_id}/assignments/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_assignment(
    workspace_id: str,
    user_id: str,
    auth: AuthContext = Depends(require_firm_roles("owner", "admin")),
    db: Session = Depends(get_db),
) -> Response:
    repo = TenantRepository(db, auth)
    ws = repo.get_workspace(workspace_id)
    if ws is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    repo.delete_assignment(workspace_id, user_id)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{workspace_id}/documents", status_code=status.HTTP_202_ACCEPTED)
async def upload_document(
    file: UploadFile = File(...),
    ctx: WorkspaceContext = Depends(get_workspace_context),
    db: Session = Depends(get_db),
) -> dict:
    raw_bytes = await read_upload_with_limit(file)
    return intake_document(db, ctx, raw_bytes, file.filename)


@router.get("/{workspace_id}/documents")
def list_documents(
    ctx: WorkspaceContext = Depends(get_workspace_context),
    db: Session = Depends(get_db),
) -> dict:
    repo = TenantRepository(db, ctx)
    items = [
        _serialize_document_status(doc, job, deduplicated=False)
        for doc, job in repo.list_documents_with_jobs()
    ]
    return {"firm_id": ctx.firm_id, "client_workspace_id": ctx.workspace_id, "documents": items}


@router.get("/{workspace_id}/documents/{document_id}")
def get_document(
    document_id: str,
    ctx: WorkspaceContext = Depends(get_workspace_context),
    db: Session = Depends(get_db),
) -> dict:
    repo = TenantRepository(db, ctx)
    row = repo.get_document_with_job(document_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Document not found")
    doc, job = row
    return _serialize_document_status(doc, job, deduplicated=False)


@router.get("/{workspace_id}/documents/{document_id}/pages/{page_no}")
def get_citation_page(
    document_id: str,
    page_no: int,
    ctx: WorkspaceContext = Depends(get_workspace_context),
    db: Session = Depends(get_db),
) -> dict:
    if page_no < 1:
        raise HTTPException(status_code=404, detail="Page not found")
    repo = TenantRepository(db, ctx)
    row = repo.get_document_with_job(document_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Document not found")
    doc, job = row
    pages = repo.list_extracted_pages(document_id)
    matching = next((p for p in pages if p.page_no == page_no), None)
    return {
        "document_id": doc.id,
        "firm_id": doc.firm_id,
        "client_workspace_id": doc.client_workspace_id,
        "page_number": page_no,
        "internal_status": job.status,
        "transcription": matching.transcription if matching is not None else None,
    }


@router.get("/{workspace_id}/documents/{document_id}/export")
def export_document(
    document_id: str,
    ctx: WorkspaceContext = Depends(require_workspace_roles("owner", "admin", "accountant")),
    db: Session = Depends(get_db),
) -> dict:
    repo = TenantRepository(db, ctx)
    row = repo.get_document_with_job(document_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Document not found")
    doc, job = row
    pages = repo.list_extracted_pages(document_id)
    return {
        "document": _serialize_document_status(doc, job, deduplicated=False),
        "pages": [
            {
                "page_number": p.page_no,
                "pipeline_path": p.pipeline_path,
                "transcription": p.transcription,
                "blocks": p.blocks_json,
                "warnings": p.warnings_json,
                "needs_review": p.needs_review,
            }
            for p in pages
        ],
    }


@router.post("/{workspace_id}/jobs/{job_id}/retry")
def retry_job_placeholder(
    job_id: str,
    ctx: WorkspaceContext = Depends(require_workspace_roles("owner", "admin", "accountant")),
    db: Session = Depends(get_db),
) -> dict:
    repo = TenantRepository(db, ctx)
    job = repo.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    raise HTTPException(
        status_code=409,
        detail="Job retry state machine belongs to Phase 3",
    )
