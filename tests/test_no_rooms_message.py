"""Guest message when no Stay & Play room can be offered (rates not open vs no rooms)."""

import datetime as dt
import unittest
from unittest.mock import MagicMock

from rosapenna_backend.api.schemas.packages import PackageSearchRequest
from rosapenna_backend.integrations.opera.schemas import RoomAvailabilityResponse
from rosapenna_backend.services.package_pricing import PackagePricingService

A = dt.date(2027, 1, 12)


def _svc(all_plans):
    opera = MagicMock()
    opera.get_room_availability.return_value = all_plans
    svc = PackagePricingService.__new__(PackagePricingService)
    svc.opera_client = opera
    return svc, opera


def _resp(unpriced):
    return RoomAvailabilityResponse(hotel_id="ROSA", arrival_date=A, departure_date=A + dt.timedelta(days=2),
                                    adults=2, categories=[], unpriced_room_types=unpriced)


class NoRoomsMessageTests(unittest.TestCase):
    req = PackageSearchRequest(arrival_date=A, departure_date=A + dt.timedelta(days=2), party_size=2, room_count=1)

    def test_rates_not_open_when_only_zero_price_plans(self):
        svc, opera = _svc(_resp(unpriced=10))
        msg = svc._explain_no_rooms(self.req)
        self.assertIn("not open for these dates yet", msg)
        self.assertTrue(opera.get_room_availability.call_args.kwargs["all_rate_plans"])

    def test_no_rooms_when_nothing_returned(self):
        svc, _ = _svc(_resp(unpriced=0))
        self.assertIn("no bed and breakfast rooms are available", svc._explain_no_rooms(self.req))

    def test_lookup_failure_never_claims_closed_season(self):
        svc, opera = _svc(None)
        opera.get_room_availability.side_effect = RuntimeError("down")
        self.assertIn("no bed and breakfast rooms are available", svc._explain_no_rooms(self.req))

    def test_message_matches_website_filter(self):
        svc, _ = _svc(_resp(unpriced=3))
        self.assertRegex(svc._explain_no_rooms(self.req), r"(?i)room availability")


if __name__ == "__main__":
    unittest.main()
