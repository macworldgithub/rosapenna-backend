"""N10/N11 live rooming and caddy forms on a real linked booking (mongomock, mocked OPERA)."""

import datetime as dt
import unittest

from fastapi import HTTPException
from mongomock import MongoClient

from rosapenna_backend.api.schemas.pre_arrival_rooming import Submission
from rosapenna_backend.services.pre_arrival_caddy import CaddySubmission
from rosapenna_backend.services.pre_arrival_live import LiveCaddy, LiveRooming, build_projection

ARRIVAL = dt.date.today() + dt.timedelta(days=40)


def _linkage():
    return {
        "booking_reference": "RSP-20270112-LIVE01", "status": "linked", "revision": 1,
        "lead_guest": {"first_name": "Ann", "last_name": "Lead", "email": "ann@example.com"},
        "opera_stay": {"reservation_id": "R-1", "arrival_date": ARRIVAL.isoformat(),
                       "departure_date": (ARRIVAL + dt.timedelta(days=2)).isoformat(),
                       "room_category": "FAMY", "room_quantity": 1, "occupant_names": ["Ann Lead", "Bob Two"]},
        "brs_rounds": [{"round_id": "RND-1", "course_name": "Old Tom Morris", "date": ARRIVAL.isoformat(),
                        "players": 2, "status": "Reserved"}],
    }


class FakeOpera:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def amend_reservation(self, req):
        if self.fail:
            raise RuntimeError("down")
        self.calls.append(req)


class LiveRoomingTests(unittest.TestCase):
    def setUp(self):
        self.db = MongoClient(tz_aware=True)["rosapenna_prod_like"]
        self.db["mmb_booking_linkages"].insert_one(_linkage())
        self.opera = FakeOpera()
        self.rooming = LiveRooming(self.db, opera_client=self.opera)
        self.caddy = LiveCaddy(self.rooming)
        email, invite = self.rooming.issue_live_invite("RSP-20270112-LIVE01")
        self.assertEqual(email, "ann@example.com")
        self.session = self.rooming.exchange(invite)["token"]

    def _submit(self):
        form = self.rooming.form(self.session)
        start, end = form["start"], form["end"]
        return self.rooming.submit(self.session, Submission(
            version=form["version"], request_id="req-1", reviewed=True,
            occupants=[{"id": "guest-1", "group_id": "room-1", "first_name": "Ann", "last_name": "Lead", "start": start, "end": end},
                       {"id": "guest-2", "group_id": "room-1", "first_name": "Bob", "last_name": "Two", "start": start, "end": end}],
            sharing_requests=[],
        ))

    def test_projection_from_real_booking(self):
        fixture, rounds = build_projection(_linkage())
        self.assertEqual(len(fixture["slots"]), 2)
        self.assertEqual(fixture["groups"][0]["total_limit"], 4)  # Family Room
        self.assertEqual(rounds[0]["golfers"], ["guest-1", "guest-2"])

    def test_submit_saves_and_writes_rooming_list_to_opera(self):
        result = self._submit()
        self.assertEqual(result["hotel_update"], "confirmed")
        req = self.opera.calls[0]
        self.assertEqual(req.reservation_id, "R-1")
        self.assertEqual([o.first_name for o in req.occupants], ["Ann", "Bob"])
        self.assertTrue(req.occupants[0].is_primary)
        roster = self.db["mmb_occupant_rosters"].find_one({"booking_reference": "RSP-20270112-LIVE01"})
        self.assertEqual(roster["status"], "confirmed")

    def test_failed_hotel_write_is_visible_to_staff(self):
        self.rooming.opera_client = FakeOpera(fail=True)
        self.assertEqual(self._submit()["hotel_update"], "failed")
        roster = self.db["mmb_occupant_rosters"].find_one({"booking_reference": "RSP-20270112-LIVE01"})
        self.assertEqual(roster["status"], "failed")

    def test_caddy_request_marks_round_pending(self):
        read = self.caddy.read(self.session)
        self.assertIn("payable on the day", read["notice"])
        out = self.caddy.submit(self.session, "RND-1", CaddySubmission(
            version=0, request_id="c-1", golfers=["guest-1"], notes="Left-handed"))
        self.assertEqual(out["handoff_status"], "pending")
        rnd = self.db["mmb_booking_linkages"].find_one()["brs_rounds"][0]
        self.assertEqual(rnd["caddy_request_status"], "pending")
        self.assertEqual(rnd["caddy_request"]["count"], 1)

    def test_invalid_session_and_cancelled_booking_refused(self):
        with self.assertRaises(HTTPException):
            self.rooming.form("x" * 43)
        cancelled = _linkage()
        cancelled["status"] = "cancelled"
        with self.assertRaises(ValueError):
            build_projection(cancelled)

    def test_test_database_refused(self):
        with self.assertRaises(ValueError):
            LiveRooming(MongoClient()["rosapenna_n10_test_x"])


if __name__ == "__main__":
    unittest.main()
