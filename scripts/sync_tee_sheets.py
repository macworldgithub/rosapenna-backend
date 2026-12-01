"""Copy BRS tee sheets into MongoDB for the server to read (BOOKING_TEESHEET_SOURCE=database).

Run from a machine that BRS allows. BRS blocks the production server, so this runs on a local PC.
It only READS BRS. It writes only the tee_sheets and tee_sheet_refresh_runs collections.

    BOOKING_ENV_FILE=.env.production .venv/Scripts/python.exe scripts/sync_tee_sheets.py
    BOOKING_ENV_FILE=.env.production .venv/Scripts/python.exe scripts/sync_tee_sheets.py --days 7

Each day is replaced with the fresh copy. Days before today are deleted. If BRS fails for one
day, the previous copy of that day is kept and the run reports it.
"""

import argparse
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pymongo.errors import PyMongoError  # noqa: E402

from rosapenna_backend.database import connect_database  # noqa: E402
from rosapenna_backend.integrations.brs.tee_sheet import (  # noqa: E402
    COURSES,
    DUBLIN,
    BrsIntegrationError,
    BrsReader,
)
from rosapenna_backend.services.tee_sheets import TeesheetCache  # noqa: E402


def fetch_with_retry(reader, day, course_id, attempts=3):
    for attempt in range(1, attempts + 1):
        try:
            return reader.fetch(str(day), course_id)
        except (BrsIntegrationError, OSError):  # OSError: timeouts and dropped connections
            if attempt == attempts:
                raise
            time.sleep(5 * attempt)  # BRS may rate-limit a fast run


def save_with_retry(cache, day, course_id, data, attempts=4):
    """A slow link to MongoDB Atlas can time out one write; retry before giving up on that day."""
    for attempt in range(1, attempts + 1):
        try:
            return cache.save(str(day), course_id, data)
        except PyMongoError:
            if attempt == attempts:
                raise
            time.sleep(3 * attempt)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--days", type=int, default=180, help="days ahead to sync, from today (default 180)")
    parser.add_argument("--delay", type=float, default=0.4, help="seconds between BRS calls (default 0.4)")
    args = parser.parse_args()
    if not 1 <= args.days <= 365:
        parser.error("--days must be between 1 and 365")

    client, database = connect_database()
    cache = TeesheetCache(database, days=args.days)
    runs = database["tee_sheet_refresh_runs"]
    today = datetime.now(timezone.utc).astimezone(DUBLIN).date()
    started = datetime.now(timezone.utc)
    print(f"Syncing {args.days} days from {today} for {len(COURSES)} courses into database '{database.name}'")

    saved, failed = 0, []
    try:
        with BrsReader() as reader:
            for offset in range(args.days):
                day = today + timedelta(days=offset)
                for course_id in COURSES:
                    try:
                        save_with_retry(cache, day, course_id, fetch_with_retry(reader, day, course_id))
                        saved += 1
                    except BrsIntegrationError as exc:
                        failed.append(f"{day} course {course_id}: {exc.message}")
                    except (OSError, PyMongoError) as exc:
                        failed.append(f"{day} course {course_id}: {type(exc).__name__}")
                    time.sleep(args.delay)
                if offset % 10 == 9:
                    print(f"  ...{offset + 1}/{args.days} days, {saved} saved, {len(failed)} failed")

        removed = database["tee_sheets"].delete_many({"day": {"$lt": str(today)}}).deleted_count
        runs.insert_one({
            "source": "local_sync", "started_at": started, "finished_at": datetime.now(timezone.utc),
            "window_start": str(today), "days": args.days,
            "saved": saved, "failed": len(failed), "removed_past_days": removed,
        })
    finally:
        client.close()

    print(f"Done: {saved} saved, {len(failed)} failed, {removed} past days removed.")
    for line in failed[:20]:
        print("  FAILED", line)
    if failed and saved == 0:
        print("Nothing was saved. Is BRS blocking this network?")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
