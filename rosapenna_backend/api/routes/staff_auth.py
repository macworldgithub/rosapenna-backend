"""N12 staff sign-in, session, and staff account management routes.

The website server calls these with X-API-Key. The browser never sees the session token:
the website keeps it in an HttpOnly, Secure, SameSite=Strict cookie and forwards it as X-Staff-Session.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from typing import Deque, Dict, Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from rosapenna_backend.api.security import rate_limit, verify_api_key
from rosapenna_backend.api.staff_security import (
    NO_STORE,
    StaffPrincipal,
    get_staff_account_service,
    require_staff_admin,
    session_principal,
)
from rosapenna_backend.core.logging import logger
from rosapenna_backend.services.staff_accounts import StaffAccountError, StaffAuthError

router = APIRouter(prefix="/staff/auth", tags=["staff auth"], dependencies=[Depends(rate_limit), Depends(verify_api_key)])

_LOGIN_WINDOW = 15 * 60
_LOGIN_MAX_PER_CLIENT = 20
_login_attempts: Dict[str, Deque[float]] = defaultdict(deque)
_login_lock = threading.Lock()


def _login_throttle(client_key: str) -> None:
    now = time.monotonic()
    with _login_lock:
        bucket = _login_attempts[client_key]
        while bucket and now - bucket[0] > _LOGIN_WINDOW:
            bucket.popleft()
        if len(bucket) >= _LOGIN_MAX_PER_CLIENT:
            raise HTTPException(status_code=429, detail="Too many sign-in attempts. Try again later.", headers=NO_STORE)
        bucket.append(now)


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=256)


class CreateStaffRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=12, max_length=256)
    role: Literal["admin", "staff"] = "staff"


class PasswordChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=12, max_length=256)


class PasswordResetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    new_password: str = Field(min_length=12, max_length=256)


class ActiveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    active: bool


def _principal(request: Request, token: Optional[str]) -> StaffPrincipal:
    principal = session_principal(request, token)
    if principal is None:
        raise HTTPException(status_code=401, detail="Sign in again", headers=NO_STORE)
    return principal


@router.post("/login")
def login(
    body: LoginRequest,
    request: Request,
    x_client_ip: Optional[str] = Header(default=None, alias="X-Client-IP"),
):
    # X-Client-IP is only trusted because this route already requires the website's X-API-Key.
    client = (x_client_ip or (request.client.host if request.client else "unknown"))[:64]
    _login_throttle(client)
    service = get_staff_account_service(request)
    try:
        token, session = service.login(body.email, body.password)
    except StaffAuthError as exc:
        logger.warning("Staff sign-in failed")
        raise HTTPException(status_code=401, detail=str(exc), headers=NO_STORE) from exc
    logger.info("Staff sign-in succeeded for role %s", session.role)
    return {"token": token, "email": session.email, "role": session.role, "expires_at": session.expires_at.isoformat()}


@router.post("/logout")
def logout(request: Request, x_staff_session: Optional[str] = Header(default=None, alias="X-Staff-Session")):
    get_staff_account_service(request).logout(x_staff_session)
    return {"signed_out": True}


@router.get("/me")
def me(request: Request, x_staff_session: Optional[str] = Header(default=None, alias="X-Staff-Session")):
    principal = _principal(request, x_staff_session)
    role = "admin" if "account:admin" in principal.roles else "staff"
    return {"email": principal.subject, "role": role}


@router.post("/password")
def change_password(
    body: PasswordChangeRequest,
    request: Request,
    x_staff_session: Optional[str] = Header(default=None, alias="X-Staff-Session"),
):
    principal = _principal(request, x_staff_session)
    try:
        get_staff_account_service(request).change_password(principal.subject, body.current_password, body.new_password)
    except (StaffAuthError, StaffAccountError) as exc:
        raise HTTPException(status_code=400, detail=str(exc), headers=NO_STORE) from exc
    return {"changed": True, "signed_out": True}


@router.get("/users")
def list_staff(request: Request, admin: StaffPrincipal = Depends(require_staff_admin())):
    return {"users": get_staff_account_service(request).list_users()}


@router.post("/users", status_code=201)
def create_staff(body: CreateStaffRequest, request: Request, admin: StaffPrincipal = Depends(require_staff_admin())):
    try:
        user = get_staff_account_service(request).create_user(body.email, body.password, body.role, created_by=admin.subject)
    except StaffAccountError as exc:
        raise HTTPException(status_code=400, detail=str(exc), headers=NO_STORE) from exc
    logger.info("Staff account created with role %s", body.role)
    return user


@router.post("/users/{email}/active")
def set_staff_active(email: str, body: ActiveRequest, request: Request, admin: StaffPrincipal = Depends(require_staff_admin())):
    try:
        return get_staff_account_service(request).set_active(email, body.active, actor=admin.subject)
    except StaffAccountError as exc:
        raise HTTPException(status_code=400, detail=str(exc), headers=NO_STORE) from exc


@router.post("/users/{email}/password")
def reset_staff_password(email: str, body: PasswordResetRequest, request: Request, admin: StaffPrincipal = Depends(require_staff_admin())):
    try:
        get_staff_account_service(request).reset_password(email, body.new_password)
    except StaffAccountError as exc:
        raise HTTPException(status_code=400, detail=str(exc), headers=NO_STORE) from exc
    return {"reset": True}
