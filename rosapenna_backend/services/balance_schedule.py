"""Single source for the Stay & Play balance timing rule.

Decided by the project owner on 2026-11-29 (client question 1 closed):
- Balance is due 6 weeks (42 days) before arrival.
- The first balance request goes out 8 weeks (56 days) before arrival.
- Booked between 8 and 6 weeks before arrival: the request goes out at once and
  the balance is due 6 weeks before arrival or 7 days after booking, whichever is later.
- Booked inside 6 weeks: the guest pays 100% at booking.
"""

import datetime as dt
from typing import Optional

BALANCE_REQUEST_LEAD_DAYS = 56
BALANCE_DUE_LEAD_DAYS = 42
LATE_BOOKING_MIN_PAY_DAYS = 7


def _as_date(value) -> Optional[dt.date]:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    try:
        return dt.date.fromisoformat(str(value).split("T")[0])
    except ValueError:
        return None


def balance_due_date(
    arrival: dt.date,
    booked_on=None,
    due_lead_days: int = BALANCE_DUE_LEAD_DAYS,
    min_pay_days: int = LATE_BOOKING_MIN_PAY_DAYS,
) -> dt.date:
    """Return the balance due date. Without a booking date, return arrival minus the due lead."""
    standard = arrival - dt.timedelta(days=due_lead_days)
    booked = _as_date(booked_on)
    if booked is None or booked >= standard:
        # Unknown booking date, or booked inside 6 weeks (paid in full at booking).
        return standard
    return max(standard, booked + dt.timedelta(days=min_pay_days))
