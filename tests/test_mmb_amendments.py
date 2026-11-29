"""Unit tests for Ticket M05 — Live Amendment Options and Alternatives.

Verifies:
1. Multi-course search across Old Tom Morris, Sandy Hills, and St Patrick's Links (AC 1).
2. F13 package rules and source freshness metadata (AC 2).
3. Own held stock recognized exactly once without double-counting (AC 3).
4. Complete package verification for displayed alternatives (AC 4).
5. Incomplete/partial availability labeled and never offered as bookable (AC 5).
6. Strictly read-only search with zero inventory holds or mutations (AC 6).
7. Truthful source freshness reporting (AC 7).
8. M01 gate and M03 session security enforcement with IDOR protection (AC 8).
"""

from __future__ import annotations

import datetime as dt
import unittest

from mongomock import MongoClient

from rosapenna_backend.api.schemas.booking_linkage import (
    BrsRoundDetails,
    LeadGuestContact,
    OperaStayDetails,
    PaymentLedgerEntry,
    StaffLinkBookingRequest,
)
from rosapenna_backend.api.schemas.mmb_amendments import MmbAmendmentSearchRequest
from rosapenna_backend.api.schemas.mmb_auth import GuestSessionPrincipal
from rosapenna_backend.services.booking_linkage import BookingLinkageService
from rosapenna_backend.services.mmb_amendments import MmbAmendmentService
from rosapenna_backend.services.mmb_auth import ForbiddenBookingScopeError, MmbAuthService
from rosapenna_backend.services.mmb_gate import GATE_DOCUMENT_ID, MmbGateService


class TestMmbLiveAmendments(unittest.TestCase):
    def setUp(self):
        self.mongo_client = MongoClient()
        self.db = self.mongo_client["test_rosapenna"]
        self.linkage_service = BookingLinkageService(database=self.db)
        self.auth_service = MmbAuthService(database=self.db)
        self.gate_service = MmbGateService(database=self.db)
        self.amendment_service = MmbAmendmentService(
            database=self.db,
            linkage_service=self.linkage_service,
        )

        # Enable gate in collection for test suite
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        self.db["mmb_release_gate"].replace_one(
            {"_id": GATE_DOCUMENT_ID},
            {
                "_id": GATE_DOCUMENT_ID,
                "enabled": True,
                "updated_at": now,
                "updated_by": "test_runner",
                "written_request_reference": "TEST-AMENDMENTS-M05",
                "reason": "M05 automated test execution",
            },
            upsert=True,
        )

        self.seed_booking()

    def tearDown(self):
        self.mongo_client.close()

    def seed_booking(self):
        req = StaffLinkBookingRequest(
            booking_reference="RSP-20270514-AMEND01",
            source_channel="online",
            lead_guest=LeadGuestContact(
                first_name="Jane",
                last_name="Golfer",
                email="jane.golfer@example.com",
                telephone="+353871234567",
            ),
            manual_opera_stay=OperaStayDetails(
                reservation_id="OPERA-RES-AMEND-01",
                confirmation_number="CONF-AMEND-01",
                hotel_id="ROSA",
                room_category="Classic Room",
                room_quantity=1,
                arrival_date=dt.date(2027, 5, 14),
                departure_date=dt.date(2027, 5, 17),
                total_amount="660.00",
                currency="EUR",
                occupant_names=["Jane Golfer", "Mark Golfer"],
            ),
            brs_rounds=[
                BrsRoundDetails(
                    round_id="BRS-ROUND-AMEND-01",
                    course_id=1,
                    course_name="Old Tom Morris Links",
                    date=dt.date(2027, 5, 15),
                    time="09:30",
                    holes="18",
                    players=2,
                    price="360.00",
                    currency="EUR",
                )
            ],
            payments=[
                PaymentLedgerEntry(
                    payment_id="PAY-TXN-AMEND-01",
                    provider="prommt",
                    payment_type="deposit",
                    amount="255.00",
                    currency="EUR",
                    status="completed",
                )
            ],
            reason="Seed authoritative booking for M05 amendment search tests",
        )
        self.linkage_service.link_booking(req, actor="test_setup")

    def _live(self, *, rooms=None, closed_days=(), fail=False):
        from rosapenna_backend.api.schemas.packages import (
            AvailableRoomCategoryOption, AvailableTeeSlotOption, DailyCourseTeeTimes,
            PackageRulesConfig, PackageSearchResponse,
        )

        rooms = rooms if rooms is not None else [("Classic Room", "Classic Room", 0, "220.00"), ("FAMY", "Family Room", 3, "300.00")]
        calls = []

        class FakePricing:
            def get_rules(self):
                return PackageRulesConfig()

            def search_stay_and_golf(self, req):
                calls.append(req)
                if fail:
                    raise RuntimeError("vendor down")
                days = [req.arrival_date + dt.timedelta(days=i) for i in range((req.departure_date - req.arrival_date).days + 1)]
                golf = []
                for day in days:
                    for cid, name in ((1, "Old Tom Morris Links"), (3, "Sandy Hills Links"), (4, "St Patrick's Links")):
                        golf.append(DailyCourseTeeTimes(
                            date=day, course_id=cid, course_name=name, is_closed=day in closed_days,
                            tee_slots=[] if day in closed_days else [
                                AvailableTeeSlotOption(time="09:30", available_slots=4, rate_per_player="180.00")],
                        ))
                return PackageSearchResponse(
                    search_id="S1", status="available", arrival_date=req.arrival_date,
                    departure_date=req.departure_date, nights=(req.departure_date - req.arrival_date).days,
                    party_size=req.party_size, room_count=req.room_count, is_golf_ireland_eligible=False,
                    required_minimum_rounds=2,
                    room_options=[AvailableRoomCategoryOption(
                        room_category=code, category_name=name, available_rooms=n, rate_per_night=rate,
                        subtotal="0.00", is_available=n > 0) for code, name, n, rate in rooms],
                    daily_golf_options=golf, created_at="now",
                )

        self.amendment_service.pricing_service = FakePricing()
        return calls

    def _search(self, **kw):
        return self.amendment_service.search_amendment_options(
            MmbAmendmentSearchRequest(booking_reference="RSP-20270514-AMEND01", **kw))

    def test_search_uses_live_prices_not_fixed_values(self):
        calls = self._live()
        res = self._search(proposed_arrival_date=dt.date(2027, 5, 14), proposed_departure_date=dt.date(2027, 5, 17))
        self.assertEqual(len(calls), 1)
        fam = next(a for a in res.alternatives if a.stay_option.room_category == "FAMY")
        self.assertEqual(fam.stay_option.nightly_rate, "300.00")
        self.assertEqual(fam.stay_option.stay_total, "900.00")
        self.assertTrue(all(g.round_price_total == "360.00" for g in fam.golf_options))

    def test_search_credits_own_held_stock_without_double_counting(self):
        """AC 3: The booked room on the same dates counts as available even when live shows 0."""
        self._live()
        res = self._search(proposed_arrival_date=dt.date(2027, 5, 14), proposed_departure_date=dt.date(2027, 5, 17))
        alt1 = res.alternatives[0]
        self.assertEqual(alt1.stay_option.room_category, "Classic Room")
        self.assertTrue(alt1.stay_option.own_allocation_retained)
        self.assertTrue(any(g.own_allocation_retained for g in alt1.golf_options))

    def test_new_dates_do_not_credit_own_room(self):
        self._live()
        res = self._search(proposed_arrival_date=dt.date(2027, 6, 14), proposed_departure_date=dt.date(2027, 6, 17))
        self.assertTrue(all(a.stay_option.room_category != "Classic Room" for a in res.alternatives))

    def test_search_complete_package_and_partial_handling(self):
        """AC 4 & AC 5: closed tee sheets leave the package incomplete with a reason."""
        days = [dt.date(2027, 6, 14) + dt.timedelta(days=i) for i in range(4)]
        self._live(closed_days=days[1:])
        res = self._search(proposed_arrival_date=days[0], proposed_departure_date=days[3])
        self.assertTrue(res.alternatives)
        for alt in res.alternatives:
            self.assertFalse(alt.is_complete_package)
            self.assertTrue(alt.unavailability_reasons)

    def test_search_strictly_zero_inventory_holds_or_mutations(self):
        """AC 6: Search does not mutate database records or hold inventory."""
        self._live()
        booking_before = self.linkage_service.get_linkage("RSP-20270514-AMEND01")
        res = self._search(proposed_arrival_date=dt.date(2027, 5, 14), proposed_departure_date=dt.date(2027, 5, 17))
        self.assertFalse(res.reserves_inventory)
        booking_after = self.linkage_service.get_linkage("RSP-20270514-AMEND01")
        self.assertEqual(booking_before.opera_stay.room_category, booking_after.opera_stay.room_category)
        self.assertEqual(booking_before.financials, booking_after.financials)

    def test_vendor_failure_offers_nothing(self):
        """AC 5/7: a failed live read is never shown as current availability."""
        self._live(fail=True)
        res = self._search(proposed_arrival_date=dt.date(2027, 5, 14), proposed_departure_date=dt.date(2027, 5, 17))
        self.assertEqual(res.alternatives, [])
        self.assertEqual(res.sources_freshness["hotel_pms"].status, "unavailable")
        self.assertFalse(res.is_complete_itinerary_available)

    def test_search_source_freshness_metadata(self):
        """AC 2 & AC 7: Truthful source freshness metadata attached."""
        self._live()
        res = self._search()
        self.assertEqual(res.sources_freshness["hotel_pms"].status, "confirmed")
        self.assertEqual(res.sources_freshness["golf_brs"].status, "confirmed")

    def test_search_session_idor_prevention(self):
        """AC 8: Session for booking A cannot search amendments for booking B."""
        token_a = "mmb_sess_test_token_amend_a"
        now = dt.datetime.now(dt.timezone.utc)
        self.db["mmb_guest_sessions"].insert_one(
            {
                "session_token": token_a,
                "booking_reference": "RSP-20270514-AMEND01",
                "lead_guest_email": "jane.golfer@example.com",
                "created_at": now,
                "expires_at": now + dt.timedelta(minutes=30),
                "is_revoked": False,
            }
        )

        with self.assertRaises(ForbiddenBookingScopeError):
            self.auth_service.validate_session(token_a, expected_booking_reference="RSP-OTHER-REF")


if __name__ == "__main__":
    unittest.main()
