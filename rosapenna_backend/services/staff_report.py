"""N12 production staff report: unpaid/overdue balances, missing rooming lists, caddy requests.

Reads real linked bookings (mmb_booking_linkages), the verified balance ledger (BalancePaymentService),
occupant rosters (mmb_occupant_rosters) and per-round caddy status. Returns no guest names,
emails or phone numbers: only booking reference, dates, amounts, states and next actions.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Dict, List, Optional

from pymongo.database import Database

from rosapenna_backend.services.balance_schedule import BALANCE_DUE_LEAD_DAYS

MAX_BOOKINGS = 500
ROOMING_DUE_LEAD_DAYS = BALANCE_DUE_LEAD_DAYS

CADDY_ACTIONS = {
    "pending": "Check delivery with golf operations",
    "requested": "Check delivery with golf operations",
    "accepted": "No follow-up needed",
    "confirmed": "No follow-up needed",
    "failed": "Review the delivery failure before retrying",
    "unknown": "Verify the delivery result before retrying",
}


def _as_date(value) -> Optional[dt.date]:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    try:
        return dt.date.fromisoformat(str(value).split("T")[0]) if value else None
    except ValueError:
        return None


def build_staff_report(
    database: Database,
    balance_service,
    now: dt.datetime,
    *,
    status: Optional[str] = None,
    kind: Optional[str] = None,
    arrival_from: Optional[dt.date] = None,
    arrival_to: Optional[dt.date] = None,
) -> Dict[str, Any]:
    today = now.date()
    start = arrival_from or today
    if arrival_to and arrival_to < start:
        raise ValueError("The end date must be on or after the start date")
    arrival_q: Dict[str, Any] = {"$gte": start.isoformat()}
    if arrival_to:
        arrival_q["$lte"] = arrival_to.isoformat()

    linkages = database["mmb_booking_linkages"]
    rosters = database["mmb_occupant_rosters"]
    cursor = linkages.find(
        {"opera_stay.arrival_date": arrival_q},
        {"booking_reference": 1, "opera_stay.arrival_date": 1, "created_at": 1, "brs_rounds": 1,
         "golf_rounds": 1, "status": 1, "updated_at": 1},
    ).sort("opera_stay.arrival_date", 1).limit(MAX_BOOKINGS + 1)

    cases: List[Dict[str, Any]] = []
    for index, doc in enumerate(cursor):
        if index == MAX_BOOKINGS:
            raise ValueError("Narrow the arrival dates to report on 500 bookings or fewer")
        ref = doc.get("booking_reference")
        arrival = _as_date((doc.get("opera_stay") or {}).get("arrival_date"))
        if not ref or not arrival:
            continue
        updated = doc.get("updated_at") or doc.get("created_at")

        def add(case_kind: str, state: str, owner: str, action: str, **details):
            if (status and status != state) or (kind and kind != case_kind):
                return
            cases.append({
                "booking_reference": ref, "arrival": arrival.isoformat(), "kind": case_kind,
                "status": state, "owner": owner, "next_action": action,
                "source_updated_at": updated.isoformat() if isinstance(updated, dt.datetime) else updated,
                **details,
            })

        # Balance (verified ledger only)
        try:
            summary = balance_service.get_balance_summary(ref, now=now)
        except Exception:  # missing or invalid ledger must be visible, never hidden
            add("balance", "unknown", "Reservations", "Check the verified balance record")
        else:
            st = summary.collection_status
            if st != "paid":
                state = {"overdue": "overdue", "due": "unpaid", "blocked_dependency": "blocked",
                         "reconciliation_required": "reconciliation_required"}.get(st, "not_due")
                add("balance", state, "Reservations",
                    {"overdue": "Contact the guest about the overdue balance",
                     "unpaid": "Balance request is due; check it was sent",
                     "blocked": f"Fix the blocker: {summary.blocked_reason or 'unknown'}",
                     "reconciliation_required": "Reconcile the payment with Prommt",
                     "not_due": "No action yet"}[state],
                    due=summary.balance_due_date.isoformat() if summary.balance_due_date else None,
                    balance_due=summary.balance_due, currency=summary.currency)

        # Late booking (made inside the balance due period)
        booked = _as_date(doc.get("created_at"))
        if booked and booked > arrival - dt.timedelta(days=BALANCE_DUE_LEAD_DAYS):
            add("late_booking", "late_booking", "Reservations", "Check full payment and send rooming/caddy request now")

        # Rooming list
        roster = rosters.find_one({"booking_reference": ref}, {"status": 1, "updated_at": 1})
        rooming_due = arrival - dt.timedelta(days=ROOMING_DUE_LEAD_DAYS)
        if roster is None:
            if today >= rooming_due:
                add("rooming", "missing", "Reservations", "Follow up for the rooming list", due=rooming_due.isoformat())
        elif roster.get("status") == "pending_staff_review":
            add("rooming", "pending_review", "Reservations", "Review the submitted rooming list", due=rooming_due.isoformat())
        elif roster.get("status") in ("failed", "unknown", "write_failed", "reconciliation_required"):
            add("rooming", "failed", "Reservations", "Check the OPERA occupant update", due=rooming_due.isoformat())

        # Caddy requests per golf round
        for rnd in (doc.get("brs_rounds") or doc.get("golf_rounds") or []):
            if not isinstance(rnd, dict):
                continue
            raw = rnd.get("caddy_request_status")
            if not raw or raw in ("none", "not_requested"):
                continue
            state = raw if raw in CADDY_ACTIONS else "unknown"
            add("caddy", state, "Golf operations", CADDY_ACTIONS[state],
                round_date=str(rnd.get("date") or rnd.get("round_date") or ""))

    return {"source": "live_database", "generated_at": now.isoformat(), "count": len(cases), "cases": cases}
