"""Phase 2 intake and deduplication tests (Plan tests 12-15, Postgres-backed).

Covers magic-byte/limit rejections, byte-level dedup, filename non-identity, and
concurrent identical uploads against PostgreSQL.
"""

from __future__ import annotations

import asyncio
import io
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import HTTPException, UploadFile
from sqlalchemy import text
from sqlalchemy.engine import Engine

from src.api.workspace_routes import read_upload_with_limit
from src.db.repository import AuthContext, WorkspaceContext
from src.db.session import get_engine
from src.ingest.service import intake_document
from tests.conftest import PracticeClient


def _setup_owner_and_workspace(client: PracticeClient) -> tuple[str, str]:
    resp = client.signup(
        email="intake@firma.test", password="StrongPass!123", firm_name="Intake Firm"
    )
    assert resp.status_code == 201, f"Expected 201 on signup, got {resp.status_code}: {resp.text}"
    login = client.login(email="intake@firma.test", password="StrongPass!123")
    assert login.status_code == 200, f"Expected 200 on login, got {login.status_code}: {login.text}"
    ws = client.post("/api/workspaces", json={"name": "Intake Workspace"})
    assert ws.status_code == 201, (
        f"Expected 201 creating workspace, got {ws.status_code}: {ws.text}"
    )
    return resp.json()["firm_id"], ws.json()["workspace_id"]


# Test 12
def test_magic_bytes_and_limits_rejected(make_client, sample_pdf_bytes: bytes) -> None:
    owner = make_client()
    _, ws_id = _setup_owner_and_workspace(owner)

    # Non-PDF/PNG/JPEG disguised with .pdf extension
    bad_magic = owner.post(
        f"/api/workspaces/{ws_id}/documents",
        files={"file": ("fake.pdf", b"MZ\x90\x00not-a-pdf", "application/pdf")},
    )
    assert bad_magic.status_code == 400
    assert bad_magic.json()["code"] == "UNSUPPORTED_FILE_TYPE"

    # Oversized image (>10 MB)
    oversized_png = b"\x89PNG\r\n\x1a\n" + (b"\x00" * (10 * 1024 * 1024 + 100))
    too_big = owner.post(
        f"/api/workspaces/{ws_id}/documents",
        files={"file": ("huge.png", oversized_png, "image/png")},
    )
    assert too_big.status_code == 413
    assert too_big.json()["code"] == "FILE_TOO_LARGE"

    # 50 PDF limit (distinct bytes per PDF), 51st rejected with 409
    for idx in range(50):
        pdf_variant = sample_pdf_bytes + f"\n% variant {idx}".encode("ascii")
        r = owner.post(
            f"/api/workspaces/{ws_id}/documents",
            files={"file": (f"doc_{idx}.pdf", pdf_variant, "application/pdf")},
        )
        assert r.status_code == 202

    pdf_51 = sample_pdf_bytes + b"\n% variant 50"
    r51 = owner.post(
        f"/api/workspaces/{ws_id}/documents",
        files={"file": ("doc_50.pdf", pdf_51, "application/pdf")},
    )
    assert r51.status_code == 409
    assert r51.json()["code"] == "WORKSPACE_FILE_LIMIT_EXCEEDED"


def test_image_workspace_limit_rejected(make_client, sample_png_bytes: bytes) -> None:
    owner = make_client()
    _, ws_id = _setup_owner_and_workspace(owner)

    for idx in range(50):
        image_variant = sample_png_bytes + f"\nvariant {idx}".encode("ascii")
        response = owner.post(
            f"/api/workspaces/{ws_id}/documents",
            files={"file": (f"scan_{idx}.png", image_variant, "image/png")},
        )
        assert response.status_code == 202

    image_51 = sample_png_bytes + b"\nvariant 50"
    response = owner.post(
        f"/api/workspaces/{ws_id}/documents",
        files={"file": ("scan_50.png", image_51, "image/png")},
    )
    assert response.status_code == 409
    assert response.json()["code"] == "WORKSPACE_FILE_LIMIT_EXCEEDED"


def test_upload_read_stops_at_configured_limit_plus_one(monkeypatch) -> None:
    monkeypatch.setenv("MAX_PDF_BYTES", "1024")
    payload = b"%PDF-" + (b"x" * 5000)
    upload = UploadFile(filename="oversize.pdf", file=io.BytesIO(payload))

    with pytest.raises(HTTPException) as exc:
        asyncio.run(read_upload_with_limit(upload))

    assert exc.value.status_code == 413
    assert exc.value.detail["code"] == "FILE_TOO_LARGE"
    assert upload.file.tell() == 1025


def test_oversized_image_stops_at_limit_plus_one_after_magic_detection(monkeypatch) -> None:
    monkeypatch.setenv("MAX_IMAGE_BYTES", "1024")
    payload = b"\x89PNG\r\n\x1a\n" + (b"x" * 5000)
    upload = UploadFile(filename="oversize.png", file=io.BytesIO(payload))

    with pytest.raises(HTTPException) as exc:
        asyncio.run(read_upload_with_limit(upload))

    assert exc.value.status_code == 413
    assert exc.value.detail["code"] == "FILE_TOO_LARGE"
    assert upload.file.tell() == 1025


def test_unsupported_magic_rejected_without_reading_body() -> None:
    payload = b"MZ" + (b"x" * 5000)
    upload = UploadFile(filename="not-a-document.bin", file=io.BytesIO(payload))
    prefix = asyncio.run(read_upload_with_limit(upload))

    assert prefix == b"MZxxxxxx"
    assert upload.file.tell() == 8
    with pytest.raises(HTTPException) as exc:
        intake_document(None, None, prefix, "not-a-document.bin")  # type: ignore[arg-type]
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "UNSUPPORTED_FILE_TYPE"


def test_storage_failure_cleans_partial_upload(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))

    def fail_replace(_source, _destination) -> None:
        raise OSError("simulated storage rename failure")

    monkeypatch.setattr("src.ingest.service.os.replace", fail_replace)

    class RollbackOnlySession:
        def rollback(self) -> None:
            pass

    context = WorkspaceContext(
        auth=AuthContext(
            user_id="user-id",
            firm_id="firm-id",
            role="owner",
            session_jti="session-id",
        ),
        workspace_id="workspace-id",
    )
    with pytest.raises(OSError, match="simulated storage rename failure"):
        intake_document(
            RollbackOnlySession(),  # type: ignore[arg-type]
            context,
            b"%PDF-1.7 test",
            "test.pdf",
        )

    assert list(tmp_path.rglob("*.tmp")) == []
    assert [path for path in tmp_path.rglob("*") if path.is_file()] == []


# Test 13
def test_same_bytes_same_workspace_deduped(make_client, sample_pdf_bytes: bytes) -> None:
    owner = make_client()
    firm_id, ws_id = _setup_owner_and_workspace(owner)

    first = owner.post(
        f"/api/workspaces/{ws_id}/documents",
        files={"file": ("first.pdf", sample_pdf_bytes, "application/pdf")},
    )
    second = owner.post(
        f"/api/workspaces/{ws_id}/documents",
        files={"file": ("renamed_copy.pdf", sample_pdf_bytes, "application/pdf")},
    )

    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json()["deduplicated"] is False
    assert second.json()["deduplicated"] is True
    assert first.json()["document_id"] == second.json()["document_id"]
    assert first.json()["job_id"] == second.json()["job_id"]

    # Verify only 1 stored file exists in workspace storage
    ws_storage = Path(os.environ["STORAGE_DIR"]) / firm_id / ws_id
    stored_files = [p for p in ws_storage.iterdir() if p.is_file()]
    assert len(stored_files) == 1


# Test 15
def test_same_filename_different_bytes_creates_new_doc(
    make_client, sample_pdf_bytes: bytes
) -> None:
    owner = make_client()
    _, ws_id = _setup_owner_and_workspace(owner)

    bytes_a = sample_pdf_bytes + b"\n% version A"
    bytes_b = sample_pdf_bytes + b"\n% version B"

    r1 = owner.post(
        f"/api/workspaces/{ws_id}/documents",
        files={"file": ("invoice.pdf", bytes_a, "application/pdf")},
    )
    r2 = owner.post(
        f"/api/workspaces/{ws_id}/documents",
        files={"file": ("invoice.pdf", bytes_b, "application/pdf")},
    )

    assert r1.status_code == 202
    assert r2.status_code == 202
    assert r1.json()["deduplicated"] is False
    assert r2.json()["deduplicated"] is False
    assert r1.json()["document_id"] != r2.json()["document_id"]


# Test 14 (PostgreSQL concurrent dedup)
def test_concurrent_identical_uploads_one_wins(
    make_client, live_server_url: str, pg_engine: Engine, sample_pdf_bytes: bytes
) -> None:
    for engine in (pg_engine, get_engine()):
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SHOW lock_timeout").scalar_one() == "5s"
            assert conn.exec_driver_sql("SHOW statement_timeout").scalar_one() == "30s"

    owner = make_client()
    _, ws_id = _setup_owner_and_workspace(owner)

    cookies = dict(owner.raw.cookies)

    def _upload_in_thread() -> tuple[int, dict]:
        client = PracticeClient(live_server_url)
        try:
            for k, v in cookies.items():
                client.raw.cookies.set(k, v)
            resp = client.post(
                f"/api/workspaces/{ws_id}/documents",
                files={"file": ("concurrent.pdf", sample_pdf_bytes, "application/pdf")},
            )
            return resp.status_code, resp.json()
        finally:
            client.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: _upload_in_thread(), range(4)))

    for status, body in results:
        assert status == 202, f"Expected 202 on concurrent upload, got {status}: {body}"

    doc_ids = {body["document_id"] for _, body in results}
    assert len(doc_ids) == 1
    dedup_flags = [body["deduplicated"] for _, body in results]
    assert dedup_flags.count(False) == 1
    assert dedup_flags.count(True) == 3

    with pg_engine.connect() as conn:
        count = conn.execute(
            text("SELECT COUNT(*) FROM documents WHERE client_workspace_id = :wid"),
            {"wid": ws_id},
        ).scalar_one()
        assert count == 1
