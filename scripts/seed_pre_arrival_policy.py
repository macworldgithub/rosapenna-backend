"""Store the owner-approved pre-arrival policy (balance timing decided 2026-11-29).

Usage:
  python scripts/seed_pre_arrival_policy.py            # dry run, prints the policy
  python scripts/seed_pre_arrival_policy.py --apply    # writes it to MongoDB

Approved policy versions are immutable. To change timing, raise --version.
Sender address and name come from EMAIL_FROM / EMAIL_FROM_NAME, never from source code.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

backend_root = Path(__file__).resolve().parents[1]
if str(backend_root) not in sys.path:
    sys.path.insert(0, str(backend_root))

from rosapenna_backend.api.schemas.pre_arrival import PreArrivalPolicyDoc  # noqa: E402
from rosapenna_backend.config import settings  # noqa: E402
from rosapenna_backend.services.balance_schedule import (  # noqa: E402
    BALANCE_DUE_LEAD_DAYS,
    BALANCE_REQUEST_LEAD_DAYS,
)
from rosapenna_backend.services.email_delivery import SmtpSettings  # noqa: E402

POLICY_ID = "rosapenna-stay-play"


def build_policy(environment: str, version: int) -> PreArrivalPolicyDoc:
    smtp = SmtpSettings()
    return PreArrivalPolicyDoc(
        policy_id=POLICY_ID,
        version=version,
        environment=environment,
        approval_status="approved",
        approved_by="project owner",
        approved_at=dt.datetime(2026, 11, 29, tzinfo=dt.timezone.utc),
        source="Owner decision 2026-11-29 (client question 1 closed); Scope v1.1 decisions row 2",
        timezone="Europe/Dublin",
        local_send_time="09:00",
        balance_request_lead_days=BALANCE_REQUEST_LEAD_DAYS,
        balance_due_lead_days=BALANCE_DUE_LEAD_DAYS,
        rooming_caddy_lead_days=BALANCE_DUE_LEAD_DAYS,
        late_booking_action="immediate",
        sender_email=smtp.from_email,
        sender_name=smtp.from_name,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed the approved N08 pre-arrival policy")
    parser.add_argument("--apply", action="store_true", help="Write the policy to MongoDB")
    parser.add_argument("--version", type=int, default=1)
    args = parser.parse_args()

    policy = build_policy(settings.environment.strip().lower(), args.version)
    print(policy.model_dump_json(indent=2, exclude={"sender_email"}))
    if not args.apply:
        print("Dry run. Nothing written. Use --apply to store it.")
        return 0

    from rosapenna_backend.database import connect_database
    from rosapenna_backend.services.pre_arrival import PreArrivalService

    client, db = connect_database()
    try:
        PreArrivalService(database=db, environment=policy.environment).save_policy(policy)
    finally:
        client.close()
    print(f"Stored {POLICY_ID} v{args.version}. Set BOOKING_PRE_ARRIVAL_POLICY_ID={POLICY_ID} "
          f"and BOOKING_PRE_ARRIVAL_POLICY_VERSION={args.version}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
