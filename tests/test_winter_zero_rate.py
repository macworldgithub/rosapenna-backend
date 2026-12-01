"""Winter EUR 0 rooms: when OPERA has no stay-play price for the stay, free rooms show at EUR 0."""

import datetime as dt
import unittest
from unittest.mock import patch

from rosapenna_backend.integrations.opera.client import OperaClient
from rosapenna_backend.integrations.opera.schemas import (
    RoomAvailabilityResponse,
    RoomCategoryAvailability,
    RoomRatePlan,
)

ARRIVE, DEPART = dt.date(2027, 1, 12), dt.date(2027, 1, 14)


def _response(categories=(), unpriced=()):
    return RoomAvailabilityResponse(
        hotel_id="H", arrival_date=ARRIVE, departure_date=DEPART,
        categories=list(categories), unpriced_room_types=len(unpriced), unpriced_room_codes=list(unpriced),
    )


def _priced(code, plan="RBBR", amount=600.0):
    return RoomCategoryAvailability(
        room_category=code, category_name=code, available_rooms=1,
        rates=[RoomRatePlan(rate_plan_code=plan, rate_plan_name=plan, total_amount=amount)],
    )


class WinterZeroRateTests(unittest.TestCase):
    def _run(self, plan_result, every_plan_result):
        client = OperaClient()
        calls = []

        def fetch(gateway, hotel_id, app_key, token, query, *rest):
            calls.append("ratePlanCode" in query)
            return plan_result if "ratePlanCode" in query else every_plan_result

        with patch.object(OperaClient, "is_configured", True), \
             patch.object(client, "_get_oauth_token", return_value="t"), \
             patch.object(client, "_fetch_availability", side_effect=fetch):
            result = client.get_room_availability(ARRIVE, DEPART, adults=2)
        return result, calls

    def test_closed_season_offers_free_rooms_at_zero_under_stay_play_plan(self):
        result, calls = self._run(_response(), _response(unpriced=["FAMY", "SDTR"]))
        self.assertTrue(result.winter_zero_rate)
        self.assertEqual([c.room_category for c in result.categories], ["FAMY", "SDTR"])
        rate = result.categories[0].rates[0]
        self.assertEqual((rate.rate_plan_code, rate.total_amount), (OperaClient().settings.stay_play_rate_plan, 0.0))
        self.assertEqual(calls, [True, False])

    def test_priced_stay_never_calls_fallback(self):
        result, calls = self._run(_response([_priced("SDTR")]), None)
        self.assertFalse(result.winter_zero_rate)
        self.assertEqual(calls, [True])

    def test_sold_out_in_season_is_not_offered_free(self):
        # Other plans have prices (season open), so a missing stay-play price means sold out.
        result, _ = self._run(_response(), _response([_priced("SDTR", plan="BGO")], unpriced=["PHKN"]))
        self.assertFalse(result.winter_zero_rate)
        self.assertEqual(result.categories, [])

    def test_no_rooms_at_all_stays_empty(self):
        result, _ = self._run(_response(), _response())
        self.assertEqual(result.categories, [])


if __name__ == "__main__":
    unittest.main()
