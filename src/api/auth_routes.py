"""Authentication, signup, logout, and firm membership approval routes."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.auth.dependencies import (
    CSRF_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    get_auth_context_csrf,
    require_firm_roles,
    verify_origin_only,
)
from src.auth.security import (
    compute_session_expiry,
    create_session_jwt,
    generate_csrf_token,
    hash_password,
    verify_password,
)
from src.config import get_settings
from src.db.models import Firm, FirmSlot, Membership, SessionToken, User
from src.db.repository import AuthContext, TenantRepository
from src.db.session import get_db

router = APIRouter(tags=["auth"])


class SignupRequest(BaseModel):
    email: str
    password: str
    firm_name: str | None = None
    join_firm_id: str | None = None


class LoginRequest(BaseModel):
    email: str
    password: str


class ApproveMemberRequest(BaseModel):
    role: Literal["admin", "accountant", "client_user"] = "accountant"


@router.post("/auth/signup", status_code=status.HTTP_201_CREATED)
def signup(
    payload: SignupRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    verify_origin_only(request)
    email = payload.email.strip().lower()
    if not email or len(payload.password) < 8:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Valid email and password required"
        )

    existing = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email already registered")

    user = User(email=email, password_hash=hash_password(payload.password))
    db.add(user)
    db.flush()

    if payload.join_firm_id:
        firm = db.execute(select(Firm).where(Firm.id == payload.join_firm_id)).scalar_one_or_none()
        if firm is None:
            db.rollback()
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Firm not found")
        membership = Membership(
            firm_id=firm.id,
            user_id=user.id,
            role="accountant",
            status="pending_approval",
        )
        db.add(membership)
    else:
        firm = Firm(name=(payload.firm_name or "Solo Practice").strip())
        db.add(firm)
        db.flush()
        db.add_all([FirmSlot(firm_id=firm.id, slot_no=1), FirmSlot(firm_id=firm.id, slot_no=2)])
        membership = Membership(
            firm_id=firm.id,
            user_id=user.id,
            role="owner",
            status="active",
        )
        db.add(membership)

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Account conflict"
        ) from exc

    return {
        "user_id": user.id,
        "firm_id": firm.id,
        "membership_id": membership.id,
        "role": membership.role,
        "membership_status": membership.status,
    }


@router.post("/auth/login")
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> dict:
    verify_origin_only(request)
    email = payload.email.strip().lower()
    user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if user is None or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")

    membership = db.execute(
        select(Membership).where(Membership.user_id == user.id)
    ).scalar_one_or_none()
    if membership is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="No membership")
    if membership.status != "active":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Membership pending approval"
        )

    jti = str(uuid.uuid4())
    expires_at = compute_session_expiry()
    db.add(
        SessionToken(
            firm_id=membership.firm_id,
            user_id=user.id,
            token_jti=jti,
            expires_at=expires_at,
        )
    )
    db.commit()

    token = create_session_jwt(user.id, jti, expires_at)
    csrf_token = generate_csrf_token()
    settings = get_settings()

    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        httponly=False,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )
    return {
        "user_id": user.id,
        "firm_id": membership.firm_id,
        "role": membership.role,
    }


@router.post("/auth/logout")
def logout(
    response: Response,
    auth: AuthContext = Depends(get_auth_context_csrf),
    db: Session = Depends(get_db),
) -> dict:
    sess = db.execute(
        select(SessionToken).where(SessionToken.token_jti == auth.session_jti)
    ).scalar_one_or_none()
    if sess is not None:
        sess.revoked_at = datetime.now(UTC)
        db.commit()
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    response.delete_cookie(CSRF_COOKIE_NAME, path="/")
    return {"status": "logged_out"}


@router.post("/api/firm/members/{membership_id}/approve")
def approve_member(
    membership_id: str,
    payload: ApproveMemberRequest,
    auth: AuthContext = Depends(require_firm_roles("owner")),
    db: Session = Depends(get_db),
) -> dict:
    repo = TenantRepository(db, auth)
    membership = repo.get_membership(membership_id)
    if membership is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Membership not found")
    membership.status = "active"
    membership.role = payload.role
    db.commit()
    return {
        "membership_id": membership.id,
        "user_id": membership.user_id,
        "firm_id": membership.firm_id,
        "role": membership.role,
        "status": membership.status,
    }
