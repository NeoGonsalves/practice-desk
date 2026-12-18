"""SQLAlchemy ORM models matching docs/plan-access-jobs.md (Part A & schema foundations)."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import JSON

JSONType = JSON().with_variant(JSONB(), "postgresql")


def _uuid_str() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


class Firm(Base):
    __tablename__ = "firms"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("firm_id", "user_id", name="uq_memberships_firm_user"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    firm_id: Mapped[str] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class SessionToken(Base):
    __tablename__ = "sessions"
    __table_args__ = (
        UniqueConstraint("token_jti", name="uq_sessions_jti"),
        ForeignKeyConstraint(
            ["firm_id", "user_id"],
            ["memberships.firm_id", "memberships.user_id"],
            ondelete="CASCADE",
            name="fk_sessions_membership",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    firm_id: Mapped[str] = mapped_column(String(36), nullable=False)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    token_jti: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ClientWorkspace(Base):
    __tablename__ = "client_workspaces"
    __table_args__ = (
        UniqueConstraint("firm_id", "name", name="uq_workspaces_firm_name"),
        UniqueConstraint("id", "firm_id", name="uq_workspaces_id_firm"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    firm_id: Mapped[str] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    index_seq: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class WorkspaceAssignment(Base):
    __tablename__ = "workspace_assignments"
    __table_args__ = (
        UniqueConstraint("client_workspace_id", "user_id", name="uq_assignments_ws_user"),
        ForeignKeyConstraint(
            ["client_workspace_id", "firm_id"],
            ["client_workspaces.id", "client_workspaces.firm_id"],
            ondelete="CASCADE",
            name="fk_assignments_workspace_firm",
        ),
        ForeignKeyConstraint(
            ["firm_id", "user_id"],
            ["memberships.firm_id", "memberships.user_id"],
            ondelete="CASCADE",
            name="fk_assignments_membership",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    firm_id: Mapped[str] = mapped_column(String(36), nullable=False)
    client_workspace_id: Mapped[str] = mapped_column(String(36), nullable=False)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Batch(Base):
    __tablename__ = "batches"
    __table_args__ = (
        ForeignKeyConstraint(
            ["client_workspace_id", "firm_id"],
            ["client_workspaces.id", "client_workspaces.firm_id"],
            ondelete="CASCADE",
            name="fk_batches_workspace_firm",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    firm_id: Mapped[str] = mapped_column(String(36), nullable=False)
    client_workspace_id: Mapped[str] = mapped_column(String(36), nullable=False)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("client_workspace_id", "sha256", name="uq_documents_ws_sha256"),
        ForeignKeyConstraint(
            ["client_workspace_id", "firm_id"],
            ["client_workspaces.id", "client_workspaces.firm_id"],
            ondelete="CASCADE",
            name="fk_documents_workspace_firm",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    firm_id: Mapped[str] = mapped_column(String(36), nullable=False)
    client_workspace_id: Mapped[str] = mapped_column(String(36), nullable=False)
    batch_id: Mapped[str | None] = mapped_column(ForeignKey("batches.id"), nullable=True)
    latest_job_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(64), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_path: Mapped[str] = mapped_column(Text, nullable=False)
    active_index_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    needs_review: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["client_workspace_id", "firm_id"],
            ["client_workspaces.id", "client_workspaces.firm_id"],
            ondelete="CASCADE",
            name="fk_jobs_workspace_firm",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    firm_id: Mapped[str] = mapped_column(String(36), nullable=False)
    client_workspace_id: Mapped[str] = mapped_column(String(36), nullable=False)
    document_id: Mapped[str] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="QUEUED")
    needs_ocr: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    last_completed_stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    max_attempts: Mapped[int] = mapped_column(
        Integer, default=3, server_default="3", nullable=False
    )
    manual_retry_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    max_manual_retries: Mapped[int] = mapped_column(
        Integer, default=3, server_default="3", nullable=False
    )
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_version: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    next_run_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    failure_stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    failure_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class FirmSlot(Base):
    __tablename__ = "firm_slots"
    __table_args__ = (CheckConstraint("slot_no BETWEEN 1 AND 2", name="ck_firm_slots_range"),)

    firm_id: Mapped[str] = mapped_column(
        ForeignKey("firms.id", ondelete="CASCADE"), primary_key=True
    )
    slot_no: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[str | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True
    )
    lease_version: Mapped[int | None] = mapped_column(Integer, nullable=True)


class GlobalSlot(Base):
    __tablename__ = "global_slots"
    __table_args__ = (CheckConstraint("slot_no BETWEEN 1 AND 4", name="ck_global_slots_range"),)

    slot_no: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[str | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True
    )
    lease_version: Mapped[int | None] = mapped_column(Integer, nullable=True)


class JobAttempt(Base):
    __tablename__ = "job_attempts"
    __table_args__ = (
        UniqueConstraint("job_id", "attempt_number", name="uq_job_attempts_num"),
        ForeignKeyConstraint(
            ["client_workspace_id", "firm_id"],
            ["client_workspaces.id", "client_workspaces.firm_id"],
            ondelete="CASCADE",
            name="fk_job_attempts_workspace_firm",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    firm_id: Mapped[str] = mapped_column(String(36), nullable=False)
    client_workspace_id: Mapped[str] = mapped_column(String(36), nullable=False)
    job_id: Mapped[str] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    lease_version: Mapped[int] = mapped_column(Integer, nullable=False)
    worker_id: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    failure_stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ExtractedPage(Base):
    __tablename__ = "extracted_pages"
    __table_args__ = (
        UniqueConstraint(
            "document_id", "pipeline_version", "page_no", name="uq_extracted_pages_doc_ver_page"
        ),
        ForeignKeyConstraint(
            ["client_workspace_id", "firm_id"],
            ["client_workspaces.id", "client_workspaces.firm_id"],
            ondelete="CASCADE",
            name="fk_extracted_pages_workspace_firm",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    firm_id: Mapped[str] = mapped_column(String(36), nullable=False)
    client_workspace_id: Mapped[str] = mapped_column(String(36), nullable=False)
    document_id: Mapped[str] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    pipeline_version: Mapped[str] = mapped_column(String(32), nullable=False)
    page_no: Mapped[int] = mapped_column(Integer, nullable=False)
    pipeline_path: Mapped[str] = mapped_column(String(32), nullable=False)
    transcription: Mapped[str] = mapped_column(Text, nullable=False)
    blocks_json: Mapped[dict] = mapped_column(JSONType, nullable=False, default=dict)
    warnings_json: Mapped[list] = mapped_column(JSONType, nullable=False, default=list)
    needs_review: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Chunk(Base):
    __tablename__ = "chunks"
    __table_args__ = (
        UniqueConstraint("document_id", "index_version", "chunk_key", name="uq_chunks_doc_ver_key"),
        ForeignKeyConstraint(
            ["client_workspace_id", "firm_id"],
            ["client_workspaces.id", "client_workspaces.firm_id"],
            ondelete="CASCADE",
            name="fk_chunks_workspace_firm",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    firm_id: Mapped[str] = mapped_column(String(36), nullable=False)
    client_workspace_id: Mapped[str] = mapped_column(String(36), nullable=False)
    document_id: Mapped[str] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    index_version: Mapped[int] = mapped_column(Integer, nullable=False)
    chunk_key: Mapped[str] = mapped_column(String(128), nullable=False)
    page_no: Mapped[int] = mapped_column(Integer, nullable=False)
    parent_section: Mapped[str | None] = mapped_column(Text, nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    context_before: Mapped[str | None] = mapped_column(Text, nullable=True)
    context_after: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class QueryCache(Base):
    __tablename__ = "query_cache"
    __table_args__ = (
        UniqueConstraint("client_workspace_id", "cache_key", name="uq_query_cache_ws_key"),
        ForeignKeyConstraint(
            ["client_workspace_id", "firm_id"],
            ["client_workspaces.id", "client_workspaces.firm_id"],
            ondelete="CASCADE",
            name="fk_query_cache_workspace_firm",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    firm_id: Mapped[str] = mapped_column(String(36), nullable=False)
    client_workspace_id: Mapped[str] = mapped_column(String(36), nullable=False)
    cache_key: Mapped[str] = mapped_column(String(64), nullable=False)
    index_snapshot_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    response_json: Mapped[dict] = mapped_column(JSONType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_accessed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class WorkerHeartbeat(Base):
    __tablename__ = "worker_heartbeats"

    worker_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    mode: Mapped[str] = mapped_column(String(32), nullable=False)
    ocr_available: Mapped[bool] = mapped_column(Boolean, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
