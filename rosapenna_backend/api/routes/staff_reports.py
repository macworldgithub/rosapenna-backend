"""N12 staff report route: signed-in staff only."""

from __future__ import annotations

import datetime as dt
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from rosapenna_backend.api.security import rate_limit, verify_api_key
from rosapenna_backend.api.staff_security import NO_STORE, StaffPrincipal, require_staff_roles
from rosapenna_backend.services.staff_report import build_staff_report

router = APIRouter(prefix="/staff/reports", tags=["staff reports"], dependencies=[Depends(rate_limit), Depends(verify_api_key)])


@router.get("/pre-arrival")
def pre_arrival_report(
    request: Request,
    status: Optional[str] = Query(default=None, max_length=40, pattern=r"^[a-z_]+$"),
    kind: Optional[Literal["balance", "rooming", "caddy", "late_booking"]] = None,
    arrival_from: Optional[dt.date] = None,
    arrival_to: Optional[dt.date] = None,
    staff: StaffPrincipal = Depends(require_staff_roles("reservations_agent", "reservations", "golf_operations", "site_admin")),
):
    from rosapenna_backend.services.balance_payments import BalancePaymentService
    from rosapenna_backend.config import settings

    db = getattr(request.app.state, "mongo_database", None)
    if db is None:
        raise HTTPException(status_code=503, detail="Report storage is unavailable", headers=NO_STORE)
    balance = BalancePaymentService(database=db, environment=settings.environment.strip().lower())
    try:
        return build_staff_report(
            db, balance, dt.datetime.now(dt.timezone.utc),
            status=status, kind=kind, arrival_from=arrival_from, arrival_to=arrival_to,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc), headers=NO_STORE) from exc
