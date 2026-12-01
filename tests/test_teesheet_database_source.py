"""Database tee-sheet source: the server reads synced sheets and never calls BRS."""

import unittest
from datetime import datetime, timedelta, timezone

from mongomock import MongoClient

from rosapenna_backend.integrations.brs.tee_sheet import BrsIntegrationError
from rosapenna_backend.services.tee_sheets import TeesheetCache

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
SHEET = {
    "currency_code": "EUR",
    "tee_times": [{
        "id": 7, "time": "09:00", "holes": 18,
        "slots": {str(i): {"status": "Available"} for i in range(1, 5)},
        "green_fees": [{"id": 1, "green_fee1_ball": "50.00", "green_fee2_ball": "100.00"}],
    }],
}


class _NoBrs:
    def __enter__(self):
        raise AssertionError("BRS must not be called in database mode")

    def __exit__(self, *_):
        return False


class TeesheetDatabaseSourceTests(unittest.TestCase):
    def setUp(self):
        self.db = MongoClient(tz_aware=True)["sheets"]
        self.cache = TeesheetCache(self.db, days=180, reader_factory=_NoBrs, now=lambda: NOW, source="database")

    def test_synced_sheet_is_served_without_brs(self):
        TeesheetCache(self.db, days=180, now=lambda: NOW).save("2027-01-12", 1, SHEET)
        result = self.cache.get("2027-01-12", 1, force_refresh=True)
        self.assertEqual(result["data"]["tee_times"][0]["time"], "09:00")
        self.assertEqual(result["cache"]["storage"], "database")
        self.assertFalse(result["cache"]["live"])

    def test_availability_is_built_from_synced_sheet(self):
        TeesheetCache(self.db, days=180, now=lambda: NOW).save("2027-01-12", 1, SHEET)
        day = (NOW + timedelta(days=42)).date()
        availability = self.cache.get_course_availability(day=day, course_id=1, players=2)
        self.assertEqual(availability.available_slots_count, 1)
        self.assertEqual(availability.source, "cached_snapshot")

    def test_missing_day_reports_not_synced(self):
        with self.assertRaises(BrsIntegrationError) as ctx:
            self.cache.get("2027-02-01", 3)
        self.assertEqual(ctx.exception.detail_code, "teesheet_not_synced")

    def test_database_source_needs_a_database(self):
        with self.assertRaises(ValueError):
            TeesheetCache(None, source="database")


if __name__ == "__main__":
    unittest.main()
