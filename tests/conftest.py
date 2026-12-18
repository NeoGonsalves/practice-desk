"""Shared pytest fixtures for Practice Desk Phase 2 tests (PostgreSQL + httpx)."""

from __future__ import annotations

import importlib
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "data" / "fixtures"
DEFAULT_TEST_DB_URL = "postgresql+psycopg://postgres:postgres@localhost:5432/practice_desk_test"


def _get_test_db_url() -> str:
    url = os.getenv("TEST_DATABASE_URL", DEFAULT_TEST_DB_URL)
    if not url.startswith("postgresql"):
        raise RuntimeError(
            f"Phase 2 tests must run against PostgreSQL, got TEST_DATABASE_URL={url!r}"
        )
    return url


def _ensure_postgres_database(sa_url: str) -> None:
    """Verify PostgreSQL is reachable and ensure the target test database exists."""
    libpq_url = sa_url.replace("postgresql+psycopg://", "postgresql://", 1)
    base_url, _, db_name = libpq_url.rpartition("/")
    admin_url = f"{base_url}/postgres"
    with psycopg.connect(admin_url, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (db_name,))
        if cur.fetchone() is None:
            cur.execute(f'CREATE DATABASE "{db_name}"')


def _load_asgi_app() -> tuple[FastAPI, bool]:
    """Load src.api.main:app if implemented; otherwise return a 501 stub for TDD."""
    try:
        mod = importlib.import_module("src.api.main")
        return mod.app, True
    except ModuleNotFoundError as exc:
        if exc.name and exc.name.startswith("src"):
            stub = FastAPI(title="Practice Desk Unimplemented Test Harness")

            @stub.api_route(
                "/{full_path:path}",
                methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            )
            async def _not_implemented(request: Request, full_path: str) -> JSONResponse:
                return JSONResponse(
                    status_code=501,
                    content={
                        "detail": f"Feature not implemented yet: {request.method} /{full_path}"
                    },
                )

            return stub, False
        raise


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="session")
def pg_engine() -> Engine:
    """Session-scoped PostgreSQL engine; fails explicitly if Postgres is unreachable."""
    sa_url = _get_test_db_url()
    _ensure_postgres_database(sa_url)
    engine = create_engine(
        sa_url,
        pool_pre_ping=True,
        future=True,
        connect_args={"options": "-c lock_timeout=5000 -c statement_timeout=30000"},
    )
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def live_server_url(pg_engine: Engine) -> str:
    """Run the ASGI app on a real local uvicorn HTTP server for pure httpx.Client tests."""
    os.environ["DATABASE_URL"] = _get_test_db_url()
    os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-at-least-32-characters-long")
    previous_pgoptions = os.environ.get("PGOPTIONS")
    timeout_options = "-c lock_timeout=5000 -c statement_timeout=30000"
    os.environ["PGOPTIONS"] = (
        f"{previous_pgoptions} {timeout_options}" if previous_pgoptions else timeout_options
    )
    app, _ = _load_asgi_app()
    port = _find_free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.05)
    else:
        raise RuntimeError("Uvicorn test server failed to start within 10s")

    yield base_url

    server.should_exit = True
    thread.join(timeout=5.0)
    if previous_pgoptions is None:
        os.environ.pop("PGOPTIONS", None)
    else:
        os.environ["PGOPTIONS"] = previous_pgoptions


@pytest.fixture(autouse=True)
def reset_db(pg_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reset PostgreSQL tables (if schema exists) and isolate STORAGE_DIR per test."""
    monkeypatch.setenv("DATABASE_URL", _get_test_db_url())
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("JWT_SECRET_KEY", "test-secret-key-at-least-32-characters-long")
    with pg_engine.begin() as conn:
        rows = (
            conn.execute(
                text(
                    "SELECT tablename FROM pg_tables "
                    "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
                )
            )
            .scalars()
            .all()
        )
        if rows:
            joined = ", ".join(f'"{t}"' for t in rows)
            conn.execute(text(f"TRUNCATE TABLE {joined} RESTART IDENTITY CASCADE"))


class PracticeClient:
    """Wrapper around httpx.Client managing session cookies, Origin, and X-CSRF-Token."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self.raw = httpx.Client(base_url=base_url, follow_redirects=False, timeout=15.0)

    def _csrf_headers(
        self, extra: dict[str, str] | None = None, include_csrf: bool = True
    ) -> dict[str, str]:
        headers = {"Origin": self.base_url}
        if include_csrf:
            csrf = self.raw.cookies.get("pd_csrf")
            if csrf:
                headers["X-CSRF-Token"] = csrf
        if extra:
            headers.update(extra)
        return headers

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.raw.get(url, **kwargs)

    def post(
        self,
        url: str,
        *,
        include_csrf: bool = True,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        return self.raw.post(
            url, headers=self._csrf_headers(headers, include_csrf=include_csrf), **kwargs
        )

    def delete(
        self,
        url: str,
        *,
        include_csrf: bool = True,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        return self.raw.delete(
            url, headers=self._csrf_headers(headers, include_csrf=include_csrf), **kwargs
        )

    def signup(
        self,
        email: str,
        password: str,
        firm_name: str | None = None,
        join_firm_id: str | None = None,
    ) -> httpx.Response:
        payload: dict[str, Any] = {"email": email, "password": password}
        if firm_name is not None:
            payload["firm_name"] = firm_name
        if join_firm_id is not None:
            payload["join_firm_id"] = join_firm_id
        return self.post("/auth/signup", json=payload)

    def login(self, email: str, password: str) -> httpx.Response:
        return self.post("/auth/login", json={"email": email, "password": password})

    def logout(self) -> httpx.Response:
        return self.post("/auth/logout")

    def close(self) -> None:
        self.raw.close()


@pytest.fixture()
def make_client(live_server_url: str):
    """Factory returning an independent httpx.Client-backed PracticeClient."""
    clients: list[PracticeClient] = []

    def _factory() -> PracticeClient:
        c = PracticeClient(live_server_url)
        clients.append(c)
        return c

    yield _factory

    for c in clients:
        c.close()


@pytest.fixture(scope="session")
def sample_pdf_bytes() -> bytes:
    return (FIXTURES_DIR / "04_OCR_And_Recovery" / "01_text_invoice.pdf").read_bytes()


@pytest.fixture(scope="session")
def sample_png_bytes() -> bytes:
    return (FIXTURES_DIR / "04_OCR_And_Recovery" / "03_scanned_invoice.png").read_bytes()
