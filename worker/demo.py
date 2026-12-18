"""One-document, selectable-text CLI demo for upload -> READY -> cited answer.

This is a deliberately narrow demonstration path, not the general worker. It
uses the normal intake service and lease-fenced status updates, then builds
page-line chunks from a selectable-text PDF only.
"""

from __future__ import annotations

import argparse
import os
import re
import uuid
from pathlib import Path


def run_demo(pdf_path: Path, question: str) -> int:
    Path("out").mkdir(exist_ok=True)
    os.environ.setdefault("DATABASE_URL", "sqlite:///./out/demo.db")
    os.environ.setdefault("STORAGE_DIR", "./out/demo-storage")

    import pymupdf
    from sqlalchemy import select, update
    from sqlalchemy.orm import Session

    from src.config import get_settings
    from src.db.models import (
        Base,
        Chunk,
        ClientWorkspace,
        Document,
        ExtractedPage,
        Firm,
        FirmSlot,
        GlobalSlot,
        Job,
        JobAttempt,
        Membership,
        User,
    )
    from src.db.repository import AuthContext, WorkspaceContext
    from src.db.session import get_engine
    from src.ingest.service import intake_document
    from src.jobs.state_machine import fenced_status_update
    from src.jobs.worker import claim_next_job, release_slots

    pdf_path = pdf_path.resolve()
    if not pdf_path.is_file():
        raise FileNotFoundError(pdf_path)

    with pymupdf.open(pdf_path) as source_pdf:
        page_texts = [page.get_text("text").strip() for page in source_pdf]
    if not page_texts or any(not text for text in page_texts):
        raise ValueError("The demo accepts selectable-text PDFs only; no OCR is run.")

    settings = get_settings()
    settings.storage_dir.mkdir(parents=True, exist_ok=True)
    engine = get_engine()
    Base.metadata.create_all(engine)

    with Session(engine, expire_on_commit=False) as db:
        for slot_no in range(1, 5):
            if db.get(GlobalSlot, slot_no) is None:
                db.add(GlobalSlot(slot_no=slot_no))

        firm = Firm(name=f"Local demo {uuid.uuid4().hex[:8]}")
        user = User(
            email=f"demo-{uuid.uuid4().hex[:8]}@example.test",
            password_hash="demo-only-no-login",
        )
        db.add_all([firm, user])
        db.flush()
        workspace = ClientWorkspace(firm_id=firm.id, name="Demo workspace")
        db.add_all(
            [
                workspace,
                Membership(firm_id=firm.id, user_id=user.id, role="owner", status="active"),
                FirmSlot(firm_id=firm.id, slot_no=1),
                FirmSlot(firm_id=firm.id, slot_no=2),
            ]
        )
        db.commit()
        db.refresh(workspace)

        context = WorkspaceContext(
            AuthContext(user_id=user.id, firm_id=firm.id, role="owner", session_jti="demo"),
            workspace.id,
        )
        queued = intake_document(db, context, pdf_path.read_bytes(), pdf_path.name)
        print(f"Upload: {queued['display_status']} (document {queued['document_id']})")

        worker_id = f"demo-worker-{uuid.uuid4().hex[:8]}"
        job = claim_next_job(db, worker_id=worker_id, ocr_available=False)
        if job is None:
            raise RuntimeError("Demo job could not be claimed")
        lease_version = job.lease_version

        document = db.get(Document, job.document_id)
        if document is None:
            raise RuntimeError("Claimed job has no document")
        for page_no, text in enumerate(page_texts, start=1):
            db.add(
                ExtractedPage(
                    firm_id=firm.id,
                    client_workspace_id=workspace.id,
                    document_id=document.id,
                    pipeline_version="selectable-text-demo-v1",
                    page_no=page_no,
                    pipeline_path="text_layer",
                    transcription=text,
                    blocks_json={},
                    warnings_json=[],
                    needs_review=False,
                )
            )
        db.flush()
        fenced_status_update(
            db,
            job.id,
            worker_id,
            lease_version,
            "PROCESSING",
            "EXTRACTED",
            values={"last_completed_stage": "extraction"},
        )
        db.commit()

        fenced_status_update(db, job.id, worker_id, lease_version, "EXTRACTED", "INDEXING")
        db.commit()

        workspace_version = db.execute(
            update(ClientWorkspace)
            .where(ClientWorkspace.id == workspace.id)
            .values(index_seq=ClientWorkspace.index_seq + 1)
            .returning(ClientWorkspace.index_seq)
        ).scalar_one()
        for page_no, text in enumerate(page_texts, start=1):
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            for line_no, line in enumerate(lines, start=1):
                db.add(
                    Chunk(
                        firm_id=firm.id,
                        client_workspace_id=workspace.id,
                        document_id=document.id,
                        index_version=workspace_version,
                        chunk_key=f"page-{page_no}-line-{line_no}",
                        page_no=page_no,
                        parent_section=None,
                        content=line,
                    )
                )
        db.execute(
            update(Document)
            .where(Document.id == document.id)
            .values(active_index_version=workspace_version)
        )
        release_slots(db, job_id=job.id, lease_version=lease_version, commit=False)
        fenced_status_update(db, job.id, worker_id, lease_version, "INDEXING", "READY")
        db.execute(
            update(JobAttempt)
            .where(
                JobAttempt.job_id == job.id,
                JobAttempt.lease_version == lease_version,
            )
            .values(status="READY")
        )
        db.commit()
        print(f"Status: Ready (document {document.id})")

        terms = set(re.findall(r"[a-z0-9]+", question.casefold()))
        evidence = (
            db.execute(
                select(Chunk)
                .join(Document, Document.id == Chunk.document_id)
                .join(Job, Job.document_id == Document.id)
                .where(
                    Chunk.firm_id == firm.id,
                    Chunk.client_workspace_id == workspace.id,
                    Chunk.document_id == document.id,
                    Chunk.index_version == Document.active_index_version,
                    Job.status == "READY",
                )
            )
            .scalars()
            .all()
        )
        ranked = sorted(
            evidence,
            key=lambda chunk: len(terms & set(re.findall(r"[a-z0-9]+", chunk.content.casefold()))),
            reverse=True,
        )
        best = ranked[0] if ranked else None
        score = len(terms & set(re.findall(r"[a-z0-9]+", best.content.casefold()))) if best else 0
        if best is None or score == 0:
            print("Answer: Not found in the indexed documents")
        else:
            print(f"Answer: {best.content}")
            print(f"Citation: document {document.id}, page {best.page_no}")
            print(
                f"Citation endpoint: /api/workspaces/{workspace.id}/documents/{document.id}/pages/{best.page_no}"
            )
        print(f"Question: {question}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path, help="Selectable-text PDF to demonstrate")
    parser.add_argument(
        "--question", default="What is the amount due?", help="Question to match against page text"
    )
    args = parser.parse_args()
    return run_demo(args.pdf, args.question)


if __name__ == "__main__":
    raise SystemExit(main())
