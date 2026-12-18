"""FastAPI dependencies for session auth, CSRF protection, and tenant/workspace RBAC."""

from __future__ import annotations

import hmac
from datetime import UTC, datetime
from urllib.parse import urlparse

import jwt
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.auth.security import decode_session_jwt
from src.db.models import ClientWorkspace, Membership, SessionToken, WorkspaceAssignment
from src.db.repository import AuthContext, WorkspaceContext
from src.db.session import get_db

SESSION_COOKIE_NAME = "pd_session"
CSRF_COOKIE_NAME = "pd_csrf"
CSRF_HEADER_NAME = "X-CSRF-Token"


def _origin_matches_request(origin_or_referer: str, request: Request) -> bool:
    parsed = urlparse(origin_or_referer)
    if not parsed.scheme or not parsed.netloc:
        return False
    req_url = request.base_url
    return parsed.scheme == req_url.scheme and parsed.netloc == req_url.netloc


def verify_origin_only(request: Request) -> None:
    """Validate Origin/Referer when supplied on state-changing requests."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    origin = request.headers.get("Origin")
    if origin is not None:
        if not _origin_matches_request(origin, request):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid Origin")
        return
    referer = request.headers.get("Referer")
    if referer is not None and not _origin_matches_request(referer, request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid Referer")


def verify_csrf_and_origin(request: Request) -> None:
    """Enforce Origin check and double-submit CSRF cookie/header match."""
    verify_origin_only(request)
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    cookie_csrf = request.cookies.get(CSRF_COOKIE_NAME)
    header_csrf = request.headers.get(CSRF_HEADER_NAME)
    if not cookie_csrf or not header_csrf or not hmac.compare_digest(cookie_csrf, header_csrf):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="CSRF token missing or invalid"
        )


def get_auth_context(request: Request, db: Session = Depends(get_db)) -> AuthContext:
    """Authenticate session cookie and load current firm membership from DB."""
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    try:
        user_id, jti = decode_session_jwt(token)
    except jwt.PyJWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired session"
        ) from exc

    now = datetime.now(UTC)
    sess = db.execute(
        select(SessionToken).where(
            SessionToken.token_jti == jti,
            SessionToken.user_id == user_id,
            SessionToken.revoked_at.is_(None),
            SessionToken.expires_at > now,
        )
    ).scalar_one_or_none()
    if sess is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Session revoked or expired"
        )

    membership = db.execute(
        select(Membership).where(
            Membership.firm_id == sess.firm_id,
            Membership.user_id == sess.user_id,
            Membership.status == "active",
        )
    ).scalar_one_or_none()
    if membership is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Membership inactive")

    return AuthContext(
        user_id=membership.user_id,
        firm_id=membership.firm_id,
        role=membership.role,
        session_jti=sess.token_jti,
    )


def get_auth_context_csrf(
    request: Request,
    auth: AuthContext = Depends(get_auth_context),
) -> AuthContext:
    """Authenticate first (401), then verify CSRF/Origin on state-changing routes (403)."""
    verify_csrf_and_origin(request)
    return auth


def get_workspace_context(
    workspace_id: str,
    auth: AuthContext = Depends(get_auth_context_csrf),
    db: Session = Depends(get_db),
) -> WorkspaceContext:
    """Enforce firm boundary + workspace assignment; return 404 on any unauthorized target."""
    ws = db.execute(
        select(ClientWorkspace).where(
            ClientWorkspace.id == workspace_id,
            ClientWorkspace.firm_id == auth.firm_id,
        )
    ).scalar_one_or_none()
    if ws is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found")

    if auth.role not in ("owner", "admin"):
        assigned = db.execute(
            select(WorkspaceAssignment).where(
                WorkspaceAssignment.firm_id == auth.firm_id,
                WorkspaceAssignment.client_workspace_id == workspace_id,
                WorkspaceAssignment.user_id == auth.user_id,
            )
        ).scalar_one_or_none()
        if assigned is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found")

    return WorkspaceContext(auth=auth, workspace_id=workspace_id)


def require_firm_roles(*allowed_roles: str):
    """Dependency factory enforcing firm-level role permissions (403 on insufficient role)."""

    def _checker(auth: AuthContext = Depends(get_auth_context_csrf)) -> AuthContext:
        if auth.role not in allowed_roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
        return auth

    return _checker


def require_workspace_roles(*allowed_roles: str):
    """Dependency factory enforcing workspace access (404) before role check (403)."""

    def _checker(ctx: WorkspaceContext = Depends(get_workspace_context)) -> WorkspaceContext:
        if ctx.role not in allowed_roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
        return ctx

    return _checker
