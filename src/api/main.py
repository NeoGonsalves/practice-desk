"""FastAPI application entrypoint for Practice Desk."""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from src.api.auth_routes import router as auth_router
from src.api.workspace_routes import router as workspace_router
from src.db.models import Base, GlobalSlot
from src.db.session import get_db, get_engine


def init_db() -> None:
    engine = get_engine()
    Base.metadata.create_all(bind=engine)
    with Session(engine) as db:
        dialect = engine.dialect.name
        if dialect == "postgresql":
            for slot_no in range(1, 5):
                db.execute(
                    pg_insert(GlobalSlot)
                    .values(slot_no=slot_no)
                    .on_conflict_do_nothing(index_elements=["slot_no"])
                )
        else:
            for slot_no in range(1, 5):
                if db.get(GlobalSlot, slot_no) is None:
                    db.add(GlobalSlot(slot_no=slot_no))
        db.commit()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(title="Practice Desk API", version="0.1.0", lifespan=lifespan)


@app.exception_handler(HTTPException)
async def _http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
    """Flatten structured {code, message} details while preserving standard detail strings."""
    if isinstance(exc.detail, dict) and "code" in exc.detail:
        return JSONResponse(status_code=exc.status_code, content=exc.detail, headers=exc.headers)
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=exc.headers,
    )


@app.get("/health")
def health(db: Session = Depends(get_db)) -> dict:
    db.execute(text("SELECT 1"))
    return {"status": "ok", "database": "ok"}


app.include_router(auth_router)
app.include_router(workspace_router)
