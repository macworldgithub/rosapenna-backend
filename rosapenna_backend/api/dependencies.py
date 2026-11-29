"""FastAPI dependencies for runtime-owned services."""

import hashlib
import re
from typing import Optional

from fastapi import Depends, Header, HTTPException, Request

from rosapenna_backend.config import Settings
from rosapenna_backend.integrations.brs.booking_client import BrsBookingClient
from rosapenna_backend.integrations.opera.client import OperaClient
from rosapenna_backend.integrations.prommt import PrommtClient
from rosapenna_backend.services.booking_intents import BookingIntentStore
from rosapenna_backend.services.booking_linkage import BookingLinkageService
from rosapenna_backend.services.email_delivery import EmailDeliveryService
from rosapenna_backend.services.mmb_amendments import MmbAmendmentService
from rosapenna_backend.services.mmb_auth import (
    ForbiddenBookingScopeError,
    InvalidSessionError,
    MmbAuthService,
)
from rosapenna_backend.api.schemas.mmb_auth import GuestSessionPrincipal
from rosapenna_backend.services.mmb_gate import MmbGateService
from rosapenna_backend.services.package_pricing import PackagePricingService
from rosapenna_backend.services.staff_audit import StaffAuditLog
from rosapenna_backend.services.tee_sheets import TeesheetCache


_CHECKOUT_CAPABILITY_RE = re.compile(r"[A-Za-z0-9_-]{43}")


def get_checkout_owner_hash(x_checkout_capability: Optional[str] = Header(None)) -> Optional[str]:
    """Return sha256 hex of a well-formed checkout capability token, or None (never raises)."""
    if not x_checkout_capability or not _CHECKOUT_CAPABILITY_RE.fullmatch(x_checkout_capability):
        return None
    return hashlib.sha256(x_checkout_capability.encode("ascii")).hexdigest()


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_teesheet_cache(request: Request) -> TeesheetCache:
    cache = getattr(request.app.state, "teesheet_cache", None)
    if cache is None:
        raise HTTPException(503, "Tee-sheet service is starting")
    return cache


def get_booking_intent_store(request: Request) -> BookingIntentStore:
    store = getattr(request.app.state, "booking_intent_store", None)
    if store is None:
        raise HTTPException(503, "Booking-intent storage is starting")
    return store


def get_staff_audit_log(request: Request) -> StaffAuditLog:
    audit = getattr(request.app.state, "staff_audit_log", None)
    if audit is None:
        raise HTTPException(503, "Staff audit storage is unavailable")
    return audit


def get_opera_client(request: Request) -> OperaClient:
    client = getattr(request.app.state, "opera_client", None)
    if client is None:
        client = OperaClient()
        request.app.state.opera_client = client
    return client


def get_brs_booking_client(request: Request) -> BrsBookingClient:
    client = getattr(request.app.state, "brs_booking_client", None)
    if client is None:
        client = BrsBookingClient()
        request.app.state.brs_booking_client = client
    return client


def get_payment_simulator(request: Request):
    from rosapenna_backend.integrations.payments.simulation import PaymentSimulator
    simulator = getattr(request.app.state, "payment_simulator", None)
    if simulator is None:
        db = getattr(request.app.state, "mongo_database", None)
        settings = getattr(request.app.state, "settings", None)
        secret = getattr(settings, "simulation_signing_secret", None)
        simulator = PaymentSimulator(database=db, default_secret=secret)
        request.app.state.payment_simulator = simulator
    return simulator


def get_prommt_client(request: Request) -> PrommtClient:
    client = getattr(request.app.state, "prommt_client", None)
    if client is None:
        client = PrommtClient()
        request.app.state.prommt_client = client
    return client


def get_package_pricing_service(request: Request) -> PackagePricingService:
    service = getattr(request.app.state, "package_pricing_service", None)
    if service is None:
        opera_client = get_opera_client(request)
        teesheet_cache = get_teesheet_cache(request)
        booking_store = get_booking_intent_store(request)
        db = getattr(request.app.state, "mongo_database", None)
        prommt_client = get_prommt_client(request)
        linkage_service = get_booking_linkage_service(request)
        payment_simulator = get_payment_simulator(request)
        settings = getattr(request.app.state, "settings", None)
        service = PackagePricingService(
            opera_client=opera_client,
            teesheet_cache=teesheet_cache,
            booking_store=booking_store,
            database=db,
            prommt_client=prommt_client,
            linkage_service=linkage_service,
            payment_simulator=payment_simulator,
            settings=settings,
        )
        request.app.state.package_pricing_service = service
    return service


def get_email_delivery_service(request: Request) -> EmailDeliveryService:
    service = getattr(request.app.state, "email_delivery_service", None)
    if service is None:
        service = EmailDeliveryService(mmb_gate=get_mmb_gate_service(request))
        request.app.state.email_delivery_service = service
    return service


def get_mmb_gate_service(request: Request) -> MmbGateService:
    service = getattr(request.app.state, "mmb_gate_service", None)
    if service is None:
        db = getattr(request.app.state, "mongo_database", None)
        settings = getattr(request.app.state, "settings", None)
        service = MmbGateService(database=db, settings=settings)
        request.app.state.mmb_gate_service = service
    return service


def get_booking_linkage_service(request: Request) -> BookingLinkageService:
    service = getattr(request.app.state, "booking_linkage_service", None)
    if service is None:
        db = getattr(request.app.state, "mongo_database", None)
        opera_client = get_opera_client(request)
        service = BookingLinkageService(database=db, opera_client=opera_client)
        request.app.state.booking_linkage_service = service
    return service


def require_mmb_enabled(
    request: Request,
) -> None:
    """Enforce that Manage My Booking is explicitly enabled before permitting guest amendment operations."""
    service = get_mmb_gate_service(request)
    if not service.is_enabled():
        raise HTTPException(
            status_code=503,
            detail="Manage My Booking is currently unavailable.",
            headers={"Retry-After": "300"},
        )


def get_mmb_auth_service(request: Request) -> MmbAuthService:
    service = getattr(request.app.state, "mmb_auth_service", None)
    if service is None:
        db = getattr(request.app.state, "mongo_database", None)
        email_svc = get_email_delivery_service(request)
        service = MmbAuthService(database=db, email_service=email_svc)
        request.app.state.mmb_auth_service = service
    return service


def get_current_guest_session(
    request: Request,
    auth_service: MmbAuthService = Depends(get_mmb_auth_service),
) -> GuestSessionPrincipal:
    """Enforce active guest session, checking MMB release gate and session validity."""
    # 1. Gate check: disabling MMB immediately invalidates access
    require_mmb_enabled(request)

    # 2. Extract token from header: X-MMB-Session or Authorization: Bearer <token>
    token = request.headers.get("X-MMB-Session")
    if not token:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()

    if not token:
        raise HTTPException(
            status_code=401,
            detail="Guest session token is missing. Please sign in via verification code.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        return auth_service.validate_session(token)
    except InvalidSessionError as exc:
        raise HTTPException(
            status_code=401,
            detail=exc.message,
            headers={"WWW-Authenticate": "Bearer"},
        )


def require_guest_booking_scope(
    booking_reference: str,
    session: GuestSessionPrincipal = Depends(get_current_guest_session),
) -> GuestSessionPrincipal:
    """IDOR Prevention: enforce that the session is strictly authorized for the requested booking."""
    if session.booking_reference != booking_reference.strip().upper():
        raise HTTPException(
            status_code=403,
            detail="Access denied. Session is not authorized for this booking.",
        )
    return session


def get_mmb_amendment_service(request: Request) -> MmbAmendmentService:
    service = getattr(request.app.state, "mmb_amendment_service", None)
    if service is None:
        db = getattr(request.app.state, "mongo_database", None)
        linkage_svc = get_booking_linkage_service(request)
        pricing_svc = get_package_pricing_service(request)
        gate_svc = get_mmb_gate_service(request)
        service = MmbAmendmentService(database=db, linkage_service=linkage_svc, pricing_service=pricing_svc, gate_service=gate_svc)
        request.app.state.mmb_amendment_service = service
    return service


def get_mmb_occupants_service(request: Request):
    from rosapenna_backend.services.mmb_occupants import MmbOccupantsService
    service = getattr(request.app.state, "mmb_occupants_service", None)
    if service is None:
        db = getattr(request.app.state, "mongo_database", None)
        linkage_svc = get_booking_linkage_service(request)
        opera_client = get_opera_client(request)
        gate_svc = get_mmb_gate_service(request)
        amendment_svc = get_mmb_amendment_service(request)
        service = MmbOccupantsService(
            database=db,
            linkage_service=linkage_svc,
            opera_client=opera_client,
            gate_service=gate_svc,
            amendment_service=amendment_svc,
        )
        request.app.state.mmb_occupants_service = service
    return service


def get_booking_operation_engine(request: Request):
    from rosapenna_backend.services.booking_operations import BookingOperationEngine
    engine = getattr(request.app.state, "booking_operation_engine", None)
    if engine is None:
        db = getattr(request.app.state, "mongo_database", None)
        pricing_svc = get_package_pricing_service(request)
        linkage_svc = get_booking_linkage_service(request)
        opera_client = get_opera_client(request)
        brs_client = get_brs_booking_client(request)
        email_svc = get_email_delivery_service(request)
        amendment_svc = get_mmb_amendment_service(request)
        occupants_svc = get_mmb_occupants_service(request)
        engine = BookingOperationEngine(
            database=db,
            pricing_service=pricing_svc,
            linkage_service=linkage_svc,
            opera_client=opera_client,
            brs_client=brs_client,
            email_service=email_svc,
            amendment_service=amendment_svc,
            occupants_service=occupants_svc,
        )
        request.app.state.booking_operation_engine = engine
    return engine


def get_mmb_contact_service(request: Request):
    from rosapenna_backend.services.mmb_contact import MmbContactService
    service = getattr(request.app.state, "mmb_contact_service", None)
    if service is None:
        db = getattr(request.app.state, "mongo_database", None)
        linkage_svc = get_booking_linkage_service(request)
        opera_client = get_opera_client(request)
        service = MmbContactService(
            database=db,
            linkage_service=linkage_svc,
            opera_client=opera_client,
        )
        request.app.state.mmb_contact_service = service
    return service


def get_mmb_caddy_service(request: Request):
    from rosapenna_backend.services.mmb_caddy import MmbCaddyService
    service = getattr(request.app.state, "mmb_caddy_service", None)
    if service is None:
        db = getattr(request.app.state, "mongo_database", None)
        linkage_svc = get_booking_linkage_service(request)
        brs_client = get_brs_booking_client(request)
        service = MmbCaddyService(
            database=db,
            linkage_service=linkage_svc,
            brs_client=brs_client,
        )
        request.app.state.mmb_caddy_service = service
    return service


def get_mmb_request_service(request: Request):
    from rosapenna_backend.services.mmb_requests import MmbRequestService
    service = getattr(request.app.state, "mmb_request_service", None)
    if service is None:
        db = getattr(request.app.state, "mongo_database", None)
        linkage_svc = get_booking_linkage_service(request)
        email_svc = get_email_delivery_service(request)
        service = MmbRequestService(
            database=db,
            linkage_service=linkage_svc,
            email_service=email_svc,
        )
        request.app.state.mmb_request_service = service
    return service


def get_staff_request_service(request: Request):
    from rosapenna_backend.services.staff_requests import StaffRequestService
    service = getattr(request.app.state, "staff_request_service", None)
    if service is None:
        db = getattr(request.app.state, "mongo_database", None)
        linkage_svc = get_booking_linkage_service(request)
        email_svc = get_email_delivery_service(request)
        operation_engine = get_booking_operation_engine(request)
        staff_audit = getattr(request.app.state, "staff_audit_log", None)
        service = StaffRequestService(
            database=db,
            linkage_service=linkage_svc,
            email_service=email_svc,
            operation_engine=operation_engine,
            staff_audit_log=staff_audit,
        )
        request.app.state.staff_request_service = service
    return service


def get_revised_confirmation_service(request: Request):
    from rosapenna_backend.services.revised_confirmations import RevisedConfirmationService
    service = getattr(request.app.state, "revised_confirmation_service", None)
    if service is None:
        db = getattr(request.app.state, "mongo_database", None)
        linkage_svc = get_booking_linkage_service(request)
        email_svc = get_email_delivery_service(request)
        service = RevisedConfirmationService(
            database=db,
            linkage_service=linkage_svc,
            email_service=email_svc,
        )
        request.app.state.revised_confirmation_service = service
    return service


def get_mmb_history_service(request: Request):
    from rosapenna_backend.services.mmb_history import MmbHistoryService
    service = getattr(request.app.state, "mmb_history_service", None)
    if service is None:
        db = getattr(request.app.state, "mongo_database", None)
        linkage_svc = get_booking_linkage_service(request)
        operation_engine = get_booking_operation_engine(request)
        staff_audit = getattr(request.app.state, "staff_audit_log", None)
        service = MmbHistoryService(
            database=db,
            linkage_service=linkage_svc,
            operation_engine=operation_engine,
            staff_audit_log=staff_audit,
        )
        request.app.state.mmb_history_service = service
    return service


def get_confirmation_coordinator(request: Request):
    """Factory dependency for Ticket N07 BookingConfirmationCoordinator."""
    from rosapenna_backend.services.booking_confirmations import BookingConfirmationCoordinator
    from rosapenna_backend.services.email_delivery import (
        DisabledConfirmationTransport,
        RecordingConfirmationTransport,
        build_confirmation_transport,
    )
    from rosapenna_backend.services.booking_confirmations import ConfirmationRuntimeContext
    from rosapenna_backend.config import settings as default_settings
    coordinator = getattr(request.app.state, "confirmation_coordinator", None)
    if coordinator is None:
        db = getattr(request.app.state, "mongo_database", None)
        app_settings = getattr(request.app.state, "settings", None) or default_settings
        mode = getattr(app_settings, "confirmations_mode", "disabled").strip().lower()
        if mode == "recording":
            recording_dir = getattr(app_settings, "confirmations_recording_dir", None)
            run_id = getattr(app_settings, "confirmations_test_run_id", None)
            if db is None or not recording_dir or not run_id:
                raise RuntimeError("N07 recording needs durable storage, a test run ID, and an explicit recording directory")
            transport = RecordingConfirmationTransport(recording_dir=recording_dir)
        else:
            transport = build_confirmation_transport(mode)
        coordinator = BookingConfirmationCoordinator(
            database=db,
            transport=transport,
            runtime_context=ConfirmationRuntimeContext(
                mode=mode,
                environment=getattr(app_settings, "environment", "development").strip().lower(),
                run_id=getattr(app_settings, "confirmations_test_run_id", None),
                recording_dir=getattr(app_settings, "confirmations_recording_dir", None),
            ),
        )
        request.app.state.confirmation_coordinator = coordinator
    return coordinator


def get_pre_arrival_service(request: Request):
    """Factory dependency for Ticket N08 PreArrivalService."""
    from rosapenna_backend.services.pre_arrival import PreArrivalService
    from rosapenna_backend.services.email_delivery import (
        DisabledConfirmationTransport,
        RecordingConfirmationTransport,
        build_confirmation_transport,
    )
    from rosapenna_backend.config import settings as default_settings
    service = getattr(request.app.state, "pre_arrival_service", None)
    if service is None:
        db = getattr(request.app.state, "mongo_database", None)
        app_settings = getattr(request.app.state, "settings", None) or default_settings
        mode = getattr(app_settings, "pre_arrival_mode", "disabled").strip().lower()
        if mode == "recording":
            recording_dir = getattr(app_settings, "pre_arrival_recording_dir", None)
            run_id = getattr(app_settings, "pre_arrival_test_run_id", None)
            if db is None or not recording_dir or not run_id:
                raise RuntimeError("N08 recording needs durable storage, a test run ID, and an explicit recording directory")
            transport = RecordingConfirmationTransport(recording_dir=recording_dir)
        else:
            transport = build_confirmation_transport(mode)
        service = PreArrivalService(
            database=db,
            transport=transport,
            environment=getattr(app_settings, "environment", "test").strip().lower(),
            test_run_id=getattr(app_settings, "pre_arrival_test_run_id", None),
            mmb_gate=get_mmb_gate_service(request),
        )
        if mode == "live" and db is not None:
            from rosapenna_backend.services.pre_arrival_live import get_live_services

            service.rooming_service = get_live_services(request)[0]
        bal_svc = getattr(request.app.state, "balance_payment_service", None)
        if bal_svc is not None:
            service.balance_service = bal_svc
            bal_svc.pre_arrival_service = service
        request.app.state.pre_arrival_service = service
    return service


def get_balance_payment_service(request: Request):
    """Factory dependency for Ticket N09 BalancePaymentService."""
    from rosapenna_backend.services.balance_payments import BalancePaymentService
    from rosapenna_backend.integrations.payments.balance_gateway import (
        DisabledBalanceGateway,
        LocalBalanceGateway,
    )
    from rosapenna_backend.config import settings as default_settings

    service = getattr(request.app.state, "balance_payment_service", None)
    if service is None:
        db = getattr(request.app.state, "mongo_database", None)
        app_settings = getattr(request.app.state, "settings", None) or default_settings
        mode = getattr(app_settings, "balance_payment_mode", "disabled").strip().lower()

        if mode == "simulation":
            secret = getattr(app_settings, "balance_payment_signing_secret", None)
            if not secret or not getattr(app_settings, "balance_payment_test_run_id", None):
                raise RuntimeError("Balance simulation requires an explicit signing secret and test run")
            gateway = LocalBalanceGateway(
                signing_secret=secret,
                environment=getattr(app_settings, "environment", "test").strip().lower(),
                property_id=getattr(app_settings, "balance_payment_property_id", "ROSA"),
                test_run_id=getattr(app_settings, "balance_payment_test_run_id", None),
            )
        elif mode == "live":
            from rosapenna_backend.integrations.payments.balance_gateway import PrommtBalanceGateway

            gateway = PrommtBalanceGateway(
                environment=getattr(app_settings, "environment", "production").strip().lower(),
                property_id=getattr(app_settings, "balance_payment_property_id", "ROSA"),
            )
        else:
            gateway = DisabledBalanceGateway()

        linkage_service = get_booking_linkage_service(request)
        pre_arrival = getattr(request.app.state, "pre_arrival_service", None)

        service = BalancePaymentService(
            database=db,
            linkage_service=linkage_service,
            gateway=gateway,
            pre_arrival_service=pre_arrival,
            environment=getattr(app_settings, "environment", "test").strip().lower(),
            property_id=getattr(app_settings, "balance_payment_property_id", "ROSA"),
            test_run_id=getattr(app_settings, "balance_payment_test_run_id", None),
        )
        if pre_arrival is not None:
            pre_arrival.balance_service = service
            service.pre_arrival_service = pre_arrival
        request.app.state.balance_payment_service = service
    return service

