"""Single-place tenant & workspace scoping repository."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, TypeVar

from sqlalchemy import Select, delete, select
from sqlalchemy.orm import Session

from src.db.models import (
    ClientWorkspace,
    Document,
    ExtractedPage,
    Job,
    Membership,
    WorkspaceAssignment,
)

T = TypeVar("T")


@dataclass(frozen=True)
class AuthContext:
    user_id: str
    firm_id: str
    role: str
    session_jti: str


@dataclass(frozen=True)
class WorkspaceContext:
    auth: AuthContext
    workspace_id: str

    @property
    def firm_id(self) -> str:
        return self.auth.firm_id

    @property
    def user_id(self) -> str:
        return self.auth.user_id

    @property
    def role(self) -> str:
        return self.auth.role


class TenantRepository:
    """Enforces firm_id and client_workspace_id scoping in one place."""

    def __init__(self, db: Session, ctx: AuthContext | WorkspaceContext) -> None:
        self.db = db
        self.ctx = ctx

    @property
    def firm_id(self) -> str:
        return self.ctx.firm_id

    @property
    def workspace_id(self) -> str | None:
        if isinstance(self.ctx, WorkspaceContext):
            return self.ctx.workspace_id
        return None

    def _scope(self, stmt: Select[Any], model: type[Any]) -> Select[Any]:
        stmt = stmt.where(model.firm_id == self.firm_id)
        if hasattr(model, "client_workspace_id") and self.workspace_id is not None:
            stmt = stmt.where(model.client_workspace_id == self.workspace_id)
        return stmt

    def get_membership(self, membership_id: str) -> Membership | None:
        stmt = self._scope(select(Membership).where(Membership.id == membership_id), Membership)
        return self.db.execute(stmt).scalar_one_or_none()

    def get_active_membership_by_user(self, user_id: str) -> Membership | None:
        stmt = self._scope(
            select(Membership).where(Membership.user_id == user_id, Membership.status == "active"),
            Membership,
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def get_workspace(
        self, workspace_id: str, *, for_update: bool = False
    ) -> ClientWorkspace | None:
        stmt = self._scope(
            select(ClientWorkspace).where(ClientWorkspace.id == workspace_id),
            ClientWorkspace,
        )
        if for_update:
            stmt = stmt.with_for_update()
        return self.db.execute(stmt).scalar_one_or_none()

    def get_assignment(self, workspace_id: str, user_id: str) -> WorkspaceAssignment | None:
        stmt = select(WorkspaceAssignment).where(
            WorkspaceAssignment.firm_id == self.firm_id,
            WorkspaceAssignment.client_workspace_id == workspace_id,
            WorkspaceAssignment.user_id == user_id,
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def delete_assignment(self, workspace_id: str, user_id: str) -> int:
        stmt = delete(WorkspaceAssignment).where(
            WorkspaceAssignment.firm_id == self.firm_id,
            WorkspaceAssignment.client_workspace_id == workspace_id,
            WorkspaceAssignment.user_id == user_id,
        )
        result = self.db.execute(stmt)
        return int(result.rowcount or 0)

    def list_documents_with_jobs(self) -> list[tuple[Document, Job]]:
        stmt = self._scope(
            select(Document, Job).join(Job, Job.id == Document.latest_job_id),
            Document,
        ).order_by(Document.created_at.asc())
        return list(self.db.execute(stmt).all())

    def get_document_with_job(self, document_id: str) -> tuple[Document, Job] | None:
        stmt = self._scope(
            select(Document, Job)
            .join(Job, Job.id == Document.latest_job_id)
            .where(Document.id == document_id),
            Document,
        )
        row = self.db.execute(stmt).first()
        return (row[0], row[1]) if row is not None else None

    def get_document_by_sha256(self, sha256: str) -> tuple[Document, Job] | None:
        stmt = self._scope(
            select(Document, Job)
            .join(Job, Job.id == Document.latest_job_id)
            .where(Document.sha256 == sha256),
            Document,
        )
        row = self.db.execute(stmt).first()
        return (row[0], row[1]) if row is not None else None

    def get_job(self, job_id: str) -> Job | None:
        stmt = self._scope(select(Job).where(Job.id == job_id), Job)
        return self.db.execute(stmt).scalar_one_or_none()

    def list_extracted_pages(self, document_id: str) -> list[ExtractedPage]:
        stmt = self._scope(
            select(ExtractedPage)
            .where(ExtractedPage.document_id == document_id)
            .order_by(ExtractedPage.page_no.asc()),
            ExtractedPage,
        )
        return list(self.db.execute(stmt).scalars().all())
