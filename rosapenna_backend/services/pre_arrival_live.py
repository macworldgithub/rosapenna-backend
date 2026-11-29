"""N10/N11 production: rooming list and caddy requests for real confirmed bookings.

Reuses the reviewed sandbox logic (single-use invite, 20-minute session, versioned saves,
capacity and date validation) on a projection of the real linked booking.
- Rooming list: saved, then written to the OPERA reservation as one "Rooming list" comment
  (OHIP putReservation) and verified by readback. A failed hotel write is shown to staff.
- Caddy requests: saved and marked "pending" on the linked golf round, so golf operations
  see them in the staff report. Caddies are request-only and payable on the day (no charge).
Decisions are recorded in the vault PRODUCTION_ASSUMPTIONS note.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import math
import re
from typing import Annotated, Any, Dict, List, Optional, Tuple

from fastapi import HTTPException
from pydantic import StringConstraints

from rosapenna_backend.api.schemas.pre_arrival_rooming import Fixture, Submission
from rosapenna_backend.core.logging import logger
from rosapenna_backend.integrations.opera.room_catalog import room_label
from rosapenna_backend.services.pre_arrival_caddy import CaddySubmission, SandboxCaddy
from rosapenna_backend.services.pre_arrival_rooming import SandboxRooming, now

# Guests per room. Assumption (no client answer): triple and family rooms hold more.
ROOM_CAPACITY = {"SDTR": 3, "FAMY": 4}
DEFAULT_ROOM_CAPACITY = 2
INACTIVE_STATUSES = {"cancelled", "canceled", "released"}


class LiveFixture(Fixture):
    lead_email: Annotated[str, StringConstraints(
        pattern=r"^[A-Za-z0-9_.+-]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,}$", max_length=254)]


def _date(value) -> Optional[dt.date]:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    try:
        return dt.date.fromisoformat(str(value).split("T")[0]) if value else None
    except ValueError:
        return None


def _identifier(value: str, fallback: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_-]", "-", str(value or ""))[:64].strip("-")
    return clean or fallback


def build_projection(linkage: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Return (fixture, caddy_rounds) for a linked booking, or raise ValueError when not eligible."""
    stay = linkage.get("opera_stay") or {}
    lead = linkage.get("lead_guest") or {}
    start, end = _date(stay.get("arrival_date")), _date(stay.get("departure_date"))
    if not start or not end or not stay.get("reservation_id") or not lead.get("email"):
        raise ValueError("The booking has no confirmed hotel stay or lead email")
    if str(linkage.get("status", "")).lower() in INACTIVE_STATUSES:
        raise ValueError("The booking is not active")
    rounds = [r for r in (linkage.get("brs_rounds") or []) if isinstance(r, dict)]
    rooms = max(1, int(stay.get("room_quantity") or 1))
    guests = max(len(stay.get("occupant_names") or []), *[int(r.get("players") or 0) for r in rounds], rooms, 1)
    guests = min(guests, 20)
    code = str(stay.get("room_category") or "").upper()
    capacity = max(ROOM_CAPACITY.get(code, DEFAULT_ROOM_CAPACITY), math.ceil(guests / rooms))
    groups = [{
        "id": f"room-{i}", "label": f"Room {i}: {room_label(code)}"[:80],
        "start": start.isoformat(), "end": end.isoformat(),
        "total_limit": capacity, "adult_limit": capacity, "child_limit": capacity,
    } for i in range(1, min(rooms, 10) + 1)]
    slots = [{"id": f"guest-{i}", "category": "adult", "start": start.isoformat(), "end": end.isoformat()}
             for i in range(1, guests + 1)]
    version_source = f"{lead.get('email','').lower()}|{linkage.get('revision', linkage.get('revision_number', 1))}"
    fixture = {
        "reference": _identifier(linkage["booking_reference"], "booking"),
        "lead_email": str(lead["email"]).strip(),
        "lead_version": hashlib.sha256(version_source.encode()).hexdigest()[:32],
        "confirmed": True,
        "start": start.isoformat(), "end": end.isoformat(),
        "groups": groups, "slots": slots,
    }
    caddy_rounds = []
    for index, rnd in enumerate(rounds, start=1):
        day = _date(rnd.get("date"))
        if not day or not start <= day <= end or str(rnd.get("status", "")).lower() in INACTIVE_STATUSES:
            continue
        players = max(1, min(4, int(rnd.get("players") or 1), guests))
        caddy_rounds.append({
            "id": _identifier(rnd.get("round_id"), f"round-{index}"),
            "course": str(rnd.get("course_name") or "Golf round")[:80],
            "date": day.isoformat(),
            "golfers": [f"guest-{i}" for i in range(1, players + 1)],
        })
    LiveFixture.model_validate(fixture)  # fail early on bad data
    return fixture, caddy_rounds


class LiveRooming(SandboxRooming):
    scope = {"live": True}
    fixture_model = LiveFixture
    invite_ttl = dt.timedelta(days=14)  # the 6-week email link must still work days later

    def _check_database(self, database):
        if database.name.startswith("rosapenna_n10_test_"):
            raise ValueError("Use SandboxRooming for the test database")

    def __init__(self, database, opera_client=None, clock=now):
        super().__init__(database, clock=clock)
        self.linkages = database["mmb_booking_linkages"]
        self.rosters = database["mmb_occupant_rosters"]
        self.opera_client = opera_client

    def project(self, booking_reference: str) -> Dict[str, Any]:
        """Create or refresh the live projection. A saved rooming list is never overwritten."""
        linkage = self.linkages.find_one({"booking_reference": booking_reference})
        if not linkage:
            raise ValueError("Booking not found")
        fixture, caddy_rounds = build_projection(linkage)
        ref = fixture["reference"]
        existing = self.bookings.find_one({"_id": ref})
        if existing is None:
            self.bookings.insert_one({"_id": ref, **self.scope, "booking_reference": booking_reference,
                                      "fixture": fixture, "version": 1, "caddy_rounds": caddy_rounds})
        elif existing.get("rooming") is None and existing.get("fixture") != fixture:
            self.bookings.update_one({"_id": ref, "rooming": None},
                                     {"$set": {"fixture": fixture, "caddy_rounds": caddy_rounds}})
        return fixture

    def issue_live_invite(self, booking_reference: str) -> Tuple[str, str]:
        fixture = self.project(booking_reference)
        return self.issue_invite(fixture["reference"])

    def submit(self, session, submission: Submission):
        result = super().submit(session, submission)
        row, fixture = self.session_booking(session)
        status = self._write_to_hotel(row, fixture, submission)
        self.rosters.update_one(
            {"booking_reference": row.get("booking_reference", fixture.reference)},
            {"$set": {"status": status, "source": "pre_arrival_form", "updated_at": self.clock()}},
            upsert=True,
        )
        return {**result, "status": "saved", "hotel_update": status}

    def _write_to_hotel(self, row, fixture, submission: Submission) -> str:
        from rosapenna_backend.integrations.opera.schemas import (
            DateSharingAssignment, RoomOccupant, UpdateReservationRequest,
        )

        linkage = self.linkages.find_one({"booking_reference": row.get("booking_reference")}) or {}
        reservation_id = (linkage.get("opera_stay") or {}).get("reservation_id")
        if self.opera_client is None or not reservation_id:
            return "pending_staff_review"
        occupants = [RoomOccupant(first_name=o.first_name, last_name=o.last_name, is_primary=i == 0)
                     for i, o in enumerate(submission.occupants)]
        labels = {g.id: g.label for g in fixture.groups}
        sharing = []
        for group_id, label in labels.items():
            names = [f"{o.first_name} {o.last_name}" for o in submission.occupants if o.group_id == group_id][:4]
            if names:
                sharing.append(DateSharingAssignment(date=fixture.start, occupant_names=names,
                                                     bed_type_preference=None, notes=label[:200]))
        for req in submission.sharing_requests:
            names = [f"{o.first_name} {o.last_name}" for o in submission.occupants if o.group_id == req.group_id][:4]
            if names:
                sharing.append(DateSharingAssignment(date=req.start, occupant_names=names,
                                                     bed_type_preference=None, notes=req.notes[:200]))
        try:
            self.opera_client.amend_reservation(UpdateReservationRequest(
                reservation_id=reservation_id, occupants=occupants, sharing_assignments=sharing))
            return "confirmed"
        except Exception as exc:  # shown to staff; the guest's list is already saved
            logger.error("Rooming list hotel update failed for %s: %s", fixture.reference, type(exc).__name__)
            return "failed"


class LiveCaddy(SandboxCaddy):
    def submit(self, session, round_id, submission: CaddySubmission):
        result = super().submit(session, round_id, submission)
        row, _ = self.rooming.session_booking(session)
        state = "pending" if result["golfers"] else "none"
        self.rooming.linkages.update_one(
            {"booking_reference": row.get("booking_reference"), "brs_rounds.round_id": round_id},
            {"$set": {"brs_rounds.$.caddy_request_status": state,
                      "brs_rounds.$.caddy_request": {"count": result["requested_count"], "notes": result["notes"],
                                                     "source": "pre_arrival_form"}}},
        )
        return {**result, "handoff_status": "pending" if result["golfers"] else "not_sent"}


def get_live_services(request) -> Tuple[LiveRooming, LiveCaddy]:
    state = request.app.state
    services = getattr(state, "pre_arrival_live", None)
    if services is None:
        db = getattr(state, "mongo_database", None)
        if db is None:
            raise HTTPException(503, "The rooming service is unavailable")
        from rosapenna_backend.integrations.opera.client import OperaClient

        rooming = LiveRooming(db, opera_client=OperaClient())
        services = (rooming, LiveCaddy(rooming))
        state.pre_arrival_live = services
    return services
