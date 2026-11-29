"""Role-protected staff operations.

Two ways in:
1. X-Staff-Session: a signed-in staff session (N12 staff accounts). Roles come from the account.
2. X-Staff-Token: the server-to-server STAFF_API_KEY (machine use only; grants the named roles).
Development may bypass checks only when SECURITY_BYPASS_IN_DEV=true and the environment is not production.
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from typing import Optional

from fastapi import Header, HTTPException, Request

from rosapenna_backend.config import settings

NO_STORE = {"Cache-Control": "no-store"}


@dataclass(frozen=True)
class StaffPrincipal:
    """An authenticated staff identity and its application roles."""

    issuer: str
    subject: str
    roles: frozenset[str]
    scopes: frozenset[str] = frozenset()


def get_staff_account_service(request: Request):
    from rosapenna_backend.services.staff_accounts import StaffAccountService

    service = getattr(request.app.state, "staff_account_service", None)
    if service is None:
        db = getattr(request.app.state, "mongo_database", None)
        if db is None:
            raise HTTPException(status_code=503, detail="Staff sign-in is unavailable", headers=NO_STORE)
        service = StaffAccountService(db)
        request.app.state.staff_account_service = service
    return service


def session_principal(request: Request, token: Optional[str]) -> Optional[StaffPrincipal]:
    from rosapenna_backend.services.staff_accounts import ROLE_GRANTS

    if not token:
        return None
    session = get_staff_account_service(request).validate(token)
    if session is None:
        return None
    return StaffPrincipal(
        issuer="rosapenna_staff_accounts",
        subject=session.email,
        roles=ROLE_GRANTS.get(session.role, frozenset()) | {f"account:{session.role}"},
    )


def require_staff_roles(*required_roles: str):
    """Allow the request when the caller holds at least one of the required roles."""
    if not required_roles:
        raise ValueError("A staff dependency must name one or more required roles")

    def dependency(
        request: Request = None,  # type: ignore[assignment]  # optional for direct calls in tests
        x_staff_token: Optional[str] = Header(default=None, alias="X-Staff-Token"),
        x_staff_scope: Optional[str] = Header(default=None, alias="X-Staff-Scope"),
        x_staff_session: Optional[str] = Header(default=None, alias="X-Staff-Session"),
    ) -> StaffPrincipal:
        if isinstance(x_staff_session, str) and x_staff_session:
            principal = session_principal(request, x_staff_session)
            if principal is None:
                raise HTTPException(status_code=401, detail="Sign in again", headers=NO_STORE)
            if not principal.roles.intersection(required_roles):
                raise HTTPException(status_code=403, detail="Your account cannot use this action", headers=NO_STORE)
            return principal

        if settings.environment.strip().lower() != "production" and settings.security_bypass_in_dev:
            if x_staff_token and settings.staff_api_key and not hmac.compare_digest(x_staff_token, settings.staff_api_key):
                raise HTTPException(status_code=401, detail="Missing or invalid X-Staff-Token header")
            return StaffPrincipal(issuer="local_dev", subject="developer", roles=frozenset(required_roles))

        if not settings.staff_api_key:
            raise HTTPException(status_code=503, detail="Staff authentication is not configured", headers=NO_STORE)

        if not x_staff_token or not hmac.compare_digest(x_staff_token, settings.staff_api_key):
            raise HTTPException(status_code=401, detail="Missing or invalid X-Staff-Token header", headers=NO_STORE)

        return StaffPrincipal(issuer="rosapenna_staff_auth", subject="staff_operator", roles=frozenset(required_roles))

    return dependency


def require_staff_admin():
    """Only a signed-in admin account (not the machine key) may manage staff accounts."""

    def dependency(
        request: Request,
        x_staff_session: Optional[str] = Header(default=None, alias="X-Staff-Session"),
    ) -> StaffPrincipal:
        principal = session_principal(request, x_staff_session)
        if principal is None:
            raise HTTPException(status_code=401, detail="Sign in again", headers=NO_STORE)
        if "account:admin" not in principal.roles:
            raise HTTPException(status_code=403, detail="Only an admin can manage staff", headers=NO_STORE)
        return principal

    return dependency
