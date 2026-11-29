"""Offline tests for live OPERA room availability (current response shape, RBBR rate plan).

No test calls the real OPERA, BRS, Prommt or email services. urlopen and the token call are mocked.
"""

import datetime as dt
import json
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch

from mongomock import MongoClient
from pydantic import SecretStr

from rosapenna_backend.api.schemas.packages import (
    GolfRoundQuoteRequest,
    PackageQuoteRequest,
    PackageSearchRequest,
    RoomSelectionQuoteRequest,
)
from rosapenna_backend.integrations.opera.client import OperaClient, OperaIntegrationError, OperaSettings
from rosapenna_backend.integrations.opera.room_catalog import rate_plan_name, room_label
from rosapenna_backend.integrations.opera.schemas import (
    RoomAvailabilityResponse,
    RoomCategoryAvailability,
    RoomRatePlan,
)
from rosapenna_backend.services.booking_intents import BookingIntentStore
from rosapenna_backend.services.package_pricing import PackagePricingService
from rosapenna_backend.services.tee_sheets import TeesheetCache
from tests.test_packages import make_mock_brs_avail

ARRIVAL = dt.date(2027, 6, 10)
DEPARTURE = dt.date(2027, 6, 12)  # 2 nights


def live_settings(**overrides) -> OperaSettings:
    values = dict(
        hostname="https://ocim-gateway-eu1.oraclehospitality.com",
        client_id="test-client-id",
        client_secret=SecretStr("test-secret"),
        app_key=SecretStr("test-app-key"),
        enterprise_id="test-enterprise",
        hotel_id="ROSAPENNA",
        token=SecretStr(""),
        enable_mock_fallback=False,
        allow_live_writes=False,
    )
    values.update(overrides)
    return OperaSettings(**values)


def room_rate(room_type, plan, amount, packages=None, currency="EUR"):
    rate = {
        "roomType": room_type,
        "ratePlanCode": plan,
        "total": {"amountBeforeTax": amount, "currencyCode": currency},
        "rates": {"rate": []},
        "packages": packages or [],
        "numberOfUnits": 1,
    }
    return rate


def new_shape_payload():
    breakfast = [{"packageCode": "BF", "description": ["RATE_HEADER", "Breakfast"]}]
    return {
        "hotelAvailability": [{
            "ratePlanSet": [],
            "hotelId": "ROSAPENNA",
            "closed": False,
            "redemption": False,
            "hasMore": False,
            "roomStays": [{
                "roomRates": [
                    room_rate("FAMY", "RBBR", 600, breakfast),
                    room_rate("FAMY", "BGO", 900, []),
                    room_rate("PHKN", "RBBR", 0, breakfast),  # zero total: dropped
                    room_rate("XXXX", "RBBR", 300, []),  # unknown room code, no breakfast package
                    room_rate("JSKN", "", 300, breakfast),  # no plan code: dropped
                ],
            }],
        }],
    }


def make_client_with_response(payload, settings=None):
    client = OperaClient(settings or live_settings())
    client._get_oauth_token = MagicMock(return_value="test-token")
    response = MagicMock()
    response.read.return_value = json.dumps(payload).encode("utf-8")
    cm = MagicMock()
    cm.__enter__.return_value = response
    cm.__exit__.return_value = False
    return client, cm


class LiveAvailabilityRequestTests(unittest.TestCase):
    def test_request_query_has_quantity_plan_and_limit(self):
        client, cm = make_client_with_response(new_shape_payload())
        with patch("urllib.request.urlopen", return_value=cm) as urlopen:
            client.get_room_availability(ARRIVAL, DEPARTURE, adults=2, children=0, rooms=3)

        request = urlopen.call_args[0][0]
        query = request.full_url.split("?", 1)[1]
        params = dict(item.split("=", 1) for item in query.split("&"))
        self.assertEqual(params["roomStayQuantity"], "3")
        self.assertEqual(params["ratePlanCode"], "RBBR")
        self.assertEqual(params["limit"], "100")
        self.assertEqual(params["roomStayStartDate"], "2027-06-10")
        self.assertEqual(params["roomStayEndDate"], "2027-06-12")

    def test_rate_plan_comes_from_settings(self):
        client, cm = make_client_with_response(new_shape_payload())
        client.settings.stay_play_rate_plan = "RBBR2"
        with patch("urllib.request.urlopen", return_value=cm) as urlopen:
            client.get_room_availability(ARRIVAL, DEPARTURE)
        self.assertIn("ratePlanCode=RBBR2", urlopen.call_args[0][0].full_url)

    def test_default_rooms_is_one(self):
        client, cm = make_client_with_response(new_shape_payload())
        with patch("urllib.request.urlopen", return_value=cm) as urlopen:
            client.get_room_availability(ARRIVAL, DEPARTURE)
        self.assertIn("roomStayQuantity=1", urlopen.call_args[0][0].full_url)


class LiveAvailabilityParseTests(unittest.TestCase):
    def setUp(self):
        self.client = OperaClient(live_settings())

    def test_groups_by_room_type_and_drops_unusable_rates(self):
        result = self.client._parse_availability_response(
            new_shape_payload(), ARRIVAL, DEPARTURE, 2, 0, rooms=2,
        )
        by_code = {c.room_category: c for c in result.categories}

        self.assertEqual(set(by_code), {"FAMY", "XXXX"})  # PHKN (zero) and JSKN (no plan) dropped
        self.assertEqual(result.source, "opera_cloud")

        famy = by_code["FAMY"]
        self.assertEqual(famy.available_rooms, 2)
        self.assertEqual(famy.category_name, "Family Room")
        plans = {r.rate_plan_code: r for r in famy.rates}
        self.assertEqual(set(plans), {"RBBR", "BGO"})
        self.assertEqual(plans["RBBR"].total_amount, 600.0)
        self.assertEqual(plans["RBBR"].currency, "EUR")
        self.assertEqual(plans["RBBR"].rate_plan_name, "Bed & Breakfast")
        self.assertTrue(plans["RBBR"].breakfast_included)
        self.assertFalse(plans["BGO"].breakfast_included)

    def test_unknown_code_gets_fallback_label(self):
        result = self.client._parse_availability_response(
            new_shape_payload(), ARRIVAL, DEPARTURE, 2, 0, rooms=1,
        )
        xxxx = next(c for c in result.categories if c.room_category == "XXXX")
        self.assertEqual(xxxx.category_name, "Room type XXXX")
        self.assertFalse(xxxx.rates[0].breakfast_included)

    def test_old_shape_still_parses(self):
        payload = {"hotelAvailability": [{
            "roomType": "classic",
            "roomTypeDescription": "Classic Room",
            "availableRooms": 4,
            "ratePlans": [{"ratePlanCode": "BB_STANDARD", "totalAmount": 440, "currencyCode": "EUR"}],
        }]}
        result = self.client._parse_availability_response(payload, ARRIVAL, DEPARTURE, 2, 0)
        self.assertEqual(len(result.categories), 1)
        classic = result.categories[0]
        self.assertEqual(classic.room_category, "CLASSIC")
        self.assertEqual(classic.available_rooms, 4)
        self.assertEqual(classic.rates[0].rate_plan_code, "BB_STANDARD")
        self.assertEqual(classic.rates[0].total_amount, 440.0)


class RoomCatalogTests(unittest.TestCase):
    def test_known_and_unknown_room_labels(self):
        self.assertEqual(room_label("PHKN"), "Penthouse Suite (King)")
        self.assertEqual(room_label("famy"), "Family Room")
        self.assertEqual(room_label("ZZZZ"), "Room type ZZZZ")
        self.assertEqual(room_label(""), "Room type ")

    def test_rate_plan_names(self):
        self.assertEqual(rate_plan_name("RBBR"), "Bed & Breakfast")
        self.assertEqual(rate_plan_name("BGO"), "BGO")


def live_avail_for_search() -> RoomAvailabilityResponse:
    """Live-shaped categories: PHKN has an RBBR rate, SSKN only has a non-RBBR rate."""
    return RoomAvailabilityResponse(
        hotel_id="ROSAPENNA",
        arrival_date=ARRIVAL,
        departure_date=DEPARTURE,
        adults=2,
        children=0,
        source="opera_cloud",
        categories=[
            RoomCategoryAvailability(
                room_category="PHKN",
                category_name="Penthouse Suite (King)",
                available_rooms=3,
                rates=[
                    RoomRatePlan(rate_plan_code="BGO", rate_plan_name="BGO", total_amount=1500.0, breakfast_included=False),
                    RoomRatePlan(rate_plan_code="RBBR", rate_plan_name="Bed & Breakfast", total_amount=1000.0, breakfast_included=True),
                ],
            ),
            RoomCategoryAvailability(
                room_category="SSKN",
                category_name="Superior Suite (King)",
                available_rooms=4,
                rates=[
                    RoomRatePlan(rate_plan_code="BGO", rate_plan_name="BGO", total_amount=800.0, breakfast_included=False),
                ],
            ),
        ],
    )


class LiveSearchTests(unittest.TestCase):
    def setUp(self):
        self.mongo = MongoClient(tz_aware=True)
        self.db = self.mongo["live_availability_test_db"]
        self.store = BookingIntentStore(self.db.booking_intents)
        self.mock_opera = MagicMock(spec=OperaClient)
        self.mock_opera.get_room_availability.return_value = live_avail_for_search()
        self.mock_cache = MagicMock(spec=TeesheetCache)
        self.mock_cache.get_course_availability.side_effect = lambda day, course_id, players: make_mock_brs_avail(
            course_id, day, "Course " + str(course_id)
        )
        self.service = PackagePricingService(
            opera_client=self.mock_opera,
            teesheet_cache=self.mock_cache,
            booking_store=self.store,
            database=self.db,
        )

    def tearDown(self):
        self.mongo.close()

    def search(self, room_count=1):
        return self.service.search_stay_and_golf(PackageSearchRequest(
            arrival_date=ARRIVAL,
            departure_date=DEPARTURE,
            party_size=2,
            room_count=room_count,
        ))

    def test_search_uses_live_categories_and_rbbr_rate(self):
        res = self.search()
        self.assertEqual([r.room_category for r in res.room_options], ["PHKN"])
        option = res.room_options[0]
        self.assertEqual(option.category_name, "Penthouse Suite (King)")
        self.assertEqual(option.rate_per_night, "500.00")  # 1000 total / 2 nights
        self.assertEqual(option.subtotal, "1000.00")
        self.assertEqual(option.rate_plan_code, "RBBR")
        self.assertTrue(option.breakfast_included)
        self.assertTrue(option.is_available)

        kwargs = self.mock_opera.get_room_availability.call_args.kwargs
        self.assertEqual(kwargs["rooms"], 1)

    def test_subtotal_uses_total_times_rooms(self):
        res = self.search(room_count=2)
        option = res.room_options[0]
        self.assertEqual(option.subtotal, "2000.00")
        self.assertEqual(option.rate_per_night, "500.00")
        self.assertEqual(self.mock_opera.get_room_availability.call_args.kwargs["rooms"], 2)
        self.assertEqual(res.room_count, 2)

    def test_no_static_fallback_rooms(self):
        res = self.search()
        codes = {r.room_category for r in res.room_options}
        self.assertFalse(codes & {"CLASSIC", "DELUXE", "BAYVIEW", "PENTHOUSE"})

    def test_opera_failure_gives_empty_options_and_warning(self):
        self.mock_opera.get_room_availability.side_effect = OperaIntegrationError("gateway timeout")
        res = self.search()
        self.assertEqual(res.room_options, [])
        self.assertIn(
            "Live room availability could not be read. Please try again or contact Reservations.",
            res.warnings,
        )
        self.assertNotIn("gateway timeout", " ".join(res.warnings))
        self.assertEqual(res.recommended_packages, [])

    def test_unexpected_exception_also_gives_empty_options(self):
        self.mock_opera.get_room_availability.side_effect = RuntimeError("boom")
        res = self.search()
        self.assertEqual(res.room_options, [])
        self.assertIn(
            "Live room availability could not be read. Please try again or contact Reservations.",
            res.warnings,
        )


class LiveQuoteTests(unittest.TestCase):
    def setUp(self):
        self.mongo = MongoClient(tz_aware=True)
        self.db = self.mongo["live_quote_test_db"]
        self.store = BookingIntentStore(self.db.booking_intents)
        self.mock_opera = MagicMock(spec=OperaClient)
        self.mock_cache = MagicMock(spec=TeesheetCache)
        self.mock_cache.get_course_availability.return_value = make_mock_brs_avail(1, "09:30", 2)
        self.service = PackagePricingService(
            opera_client=self.mock_opera,
            teesheet_cache=self.mock_cache,
            booking_store=self.store,
            database=self.db,
        )

    def tearDown(self):
        self.mongo.close()

    def quote(self, category, room_quantity=1):
        return self.service.calculate_quote(PackageQuoteRequest(
            arrival_date=ARRIVAL,
            departure_date=DEPARTURE,
            rooms=[RoomSelectionQuoteRequest(room_category=category, room_quantity=room_quantity)],
            golf_rounds=[
                GolfRoundQuoteRequest(course_id=1, date=ARRIVAL, time="09:30", players=2),
                GolfRoundQuoteRequest(course_id=3, date=dt.date(2027, 6, 11), time="09:30", players=2),
            ],
        ))

    def test_quote_uses_rbbr_rate_and_passes_rooms(self):
        self.mock_opera.get_room_availability.return_value = live_avail_for_search()
        quote = self.quote("PHKN", room_quantity=2)
        self.assertEqual(quote.status, "available", quote.errors)
        room = quote.itemized_rooms[0]
        self.assertEqual(room.rate_plan_code, "RBBR")
        self.assertEqual(room.rate_per_night, "500.00")
        self.assertEqual(room.subtotal, "2000.00")
        self.assertEqual(self.mock_opera.get_room_availability.call_args.kwargs["rooms"], 2)

    def test_quote_unavailable_when_plan_missing(self):
        self.mock_opera.get_room_availability.return_value = live_avail_for_search()
        quote = self.quote("SSKN")
        self.assertEqual(quote.status, "unavailable")
        self.assertIn(
            "No bed and breakfast rate is available for Superior Suite (King) on these dates.",
            quote.errors,
        )


class PrePaymentRoomCheckTests(unittest.TestCase):
    def test_pre_payment_check_passes_room_quantity(self):
        mock_opera = MagicMock(spec=OperaClient)
        service = PackagePricingService(
            opera_client=mock_opera,
            teesheet_cache=MagicMock(spec=TeesheetCache),
            booking_store=MagicMock(),
            database=MongoClient(tz_aware=True)["pre_payment_test_db"],
        )
        mock_opera.get_room_availability.side_effect = OperaIntegrationError("stop here")
        quote = MagicMock()
        quote.total_package_price = "100.00"
        quote.deposit_amount = "25.00"
        quote.balance_amount = "75.00"
        quote.total_rooms_price = "60.00"
        quote.total_golf_price = "40.00"
        quote.currency = "EUR"
        quote.itemized_rooms = [MagicMock(room_category="PHKN", room_quantity=2)]
        quote.itemized_golf = [MagicMock()]
        quote.arrival_date = ARRIVAL
        quote.departure_date = DEPARTURE
        quote.guest_count = 2
        with self.assertRaises(ValueError):
            service._check_booking_can_complete(quote)
        self.assertEqual(mock_opera.get_room_availability.call_args.kwargs["rooms"], 2)


if __name__ == "__main__":
    unittest.main()


class ConfiguredOperaNeverInventsRoomsTests(unittest.TestCase):
    """A configured OPERA that answers with no usable rates must give no rooms, not fixture rooms."""

    def _client(self, configured: bool):
        from rosapenna_backend.integrations.opera.client import OperaClient, OperaSettings

        client = OperaClient(OperaSettings(
            HOSTNAME="https://opera.example.invalid", CLIENT_ID="id", CLIENT_SECRET="secret", APP_KEY="key",
        ) if configured else OperaSettings())
        client.settings.allow_live_writes = False
        client.settings.enable_mock_fallback = True
        return client

    def test_configured_client_with_empty_answer_returns_no_categories(self):
        import datetime as dt

        payload = {"hotelAvailability": [{"roomStays": [{"roomRates": []}]}]}
        response = self._client(True)._parse_availability_response(
            payload, dt.date(2027, 6, 10), dt.date(2027, 6, 12), 2, 0, 1,
        )
        self.assertEqual(response.categories, [])

    def test_unconfigured_client_keeps_fixture_rooms_for_local_development(self):
        import datetime as dt

        payload = {"hotelAvailability": [{"roomStays": [{"roomRates": []}]}]}
        response = self._client(False)._parse_availability_response(
            payload, dt.date(2027, 6, 10), dt.date(2027, 6, 12), 2, 0, 1,
        )
        self.assertTrue(response.categories)
