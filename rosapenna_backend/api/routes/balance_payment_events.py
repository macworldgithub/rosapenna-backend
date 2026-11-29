"""Event ingestion routes for Ticket N09 — Balance Payments.

Provides:
1. Future Prommt provider webhook ingress scaffold (disabled with 503 by default).
2. Dev / test simulation route for executing deterministic signed payment evidence.
"""

from __future__ import annotations

from typing import Any, Dict
from fastapi import APIRouter, Depends, HTTPException, Header, Request, Response, status

from rosapenna_backend.api.dependencies import get_balance_payment_service, get_settings
from rosapenna_backend.api.schemas.balance_payments import (
    DevSimulateBalancePaymentRequest,
)
from rosapenna_backend.api.staff_security import StaffPrincipal, require_staff_roles
from rosapenna_backend.config import Settings
from rosapenna_backend.integrations.payments.balance_gateway import LocalBalanceGateway
from rosapenna_backend.services.balance_payments import (
    BalanceEvidenceTamperedError,
    BalanceNotFoundError,
    BalancePaymentError,
    BalancePaymentService,
)

router = APIRouter(tags=["Balance Payment Events"])
SIMULATOR_ROLES = require_staff_roles("staff_operator", "developer", "admin", "reservations", "finance", "manager")


@router.post(
    "/payments/prommt/events",
    summary="Prommt webhook for live balance payments (signature checked, status re-read from Prommt)",
)
async def handle_prommt_provider_event(
    request: Request,
    response: Response,
    settings: Settings = Depends(get_settings),
    service: BalancePaymentService = Depends(get_balance_payment_service),
) -> Dict[str, Any]:
    """The webhook is only a trigger. Evidence comes from Prommt's API, never from the webhook body."""
    from starlette.concurrency import run_in_threadpool
    from rosapenna_backend.integrations.payments.balance_gateway import (
        BalanceGatewayError,
        BalanceGatewaySignatureError,
        PrommtBalanceGateway,
    )

    response.headers["Cache-Control"] = "no-store"
    if (
        not settings.balance_provider_ingress_enabled
        or settings.balance_payment_mode.strip().lower() != "live"
        or not isinstance(service.gateway, PrommtBalanceGateway)
    ):
        raise HTTPException(status_code=503, detail="Prommt balance webhook is disabled", headers={"Cache-Control": "no-store"})

    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 16384:
            raise HTTPException(status_code=413, detail="Webhook body is too large")
        raw.extend(chunk)
    try:
        evidence = await run_in_threadpool(service.gateway.verify_event, bytes(raw), request.headers.get("X-Signature", ""))
    except BalanceGatewaySignatureError:
        raise HTTPException(status_code=401, detail="Invalid Prommt event") from None
    except BalanceGatewayError:
        raise HTTPException(status_code=502, detail="Prommt status could not be re-read; Prommt will retry") from None
    if evidence.status == "pending":
        return {"status": "ignored"}
    try:
        receipt, booking = await run_in_threadpool(service.ingest_verified_evidence, evidence=evidence, actor="prommt_webhook")
    except BalanceEvidenceTamperedError:
        raise HTTPException(status_code=409, detail="Payment evidence does not match the balance request") from None
    except (BalanceNotFoundError, BalancePaymentError):
        raise HTTPException(status_code=409, detail="Payment does not match a saved balance request") from None
    return {"status": "applied", "receipt_id": receipt.receipt_id, "ledger_version": booking.ledger_version}


@router.post(
    "/dev/balance-payments/{payment_id}/simulate",
    summary="Simulate a signed balance payment event in development or test",
)
def simulate_balance_payment_event(
    payment_id: str,
    payload: DevSimulateBalancePaymentRequest,
    response: Response,
    principal: StaffPrincipal = Depends(SIMULATOR_ROLES),
    settings: Settings = Depends(get_settings),
    service: BalancePaymentService = Depends(get_balance_payment_service),
) -> Dict[str, Any]:
    """Offline test and development payment simulator execution."""
    response.headers["Cache-Control"] = "no-store"
    env = settings.environment.strip().lower()
    if env not in ("development", "test") or settings.balance_payment_mode.strip().lower() != "simulation":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Simulated payment execution is permitted only in test or development environments with simulation mode",
            headers={"Cache-Control": "no-store"},
        )

    if not isinstance(service.gateway, LocalBalanceGateway):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Balance gateway is not configured for local simulation",
        )

    clean_id = payment_id.strip()
    if service.requests_col is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Storage not configured")

    req_doc = service.requests_col.find_one({"payment_id": clean_id})
    if not req_doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Payment request '{clean_id}' not found")

    from rosapenna_backend.api.schemas.balance_payments import BalancePaymentRequestDoc
    req_doc.pop("_id", None)
    req_obj = BalancePaymentRequestDoc(**req_doc)

    server_run_id = settings.balance_payment_test_run_id
    if (not payload.test_run_id or payload.test_run_id != server_run_id or payload.test_run_id != req_obj.test_run_id
            or not req_obj.is_test or req_obj.environment != env
            or req_obj.property_id != settings.balance_payment_property_id
            or f"booking:{req_obj.booking_reference}:simulate" not in principal.scopes
            or f"run:{server_run_id}:balance" not in principal.scopes):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Test run ID mismatch or unauthorized cross-run simulator execution",
            headers={"Cache-Control": "no-store"},
        )

    raw_bytes, sig, evidence = service.gateway.generate_simulated_event(
        payment_request=req_obj,
        scenario=payload.scenario,
    )

    try:
        receipt, booking_resp = service.ingest_verified_evidence(
            evidence=evidence,
            actor="dev_simulation_api",
        )
    except BalanceEvidenceTamperedError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return {
        "status": "applied",
        "receipt_id": receipt.receipt_id,
        "payment_id": clean_id,
        "event_status": evidence.status,
        "booking_reference": evidence.booking_reference,
        "ledger_version": booking_resp.ledger_version,
        "balance_due": booking_resp.financials.get("balance_due"),
        "payment_status": booking_resp.financials.get("payment_status"),
    }
