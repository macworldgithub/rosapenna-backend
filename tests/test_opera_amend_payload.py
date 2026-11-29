"""OHIP putReservation body shape (rsv.json v26.3) and GET parsing for N10 rooming writes."""

import datetime as dt
import unittest

from rosapenna_backend.integrations.opera.client import OperaClient, OperaSettings
from rosapenna_backend.integrations.opera.schemas import (
    DateSharingAssignment,
    RoomOccupant,
    RoomReservationDetail,
    UpdateReservationRequest,
)

A, D = dt.date(2027, 6, 10), dt.date(2027, 6, 12)


def _client():
    return OperaClient(OperaSettings(HOTEL_ID="ROSA"))


def _current():
    return RoomReservationDetail(
        reservation_id="123", hotel_id="ROSA", status="Reserved", arrival_date=A, departure_date=D,
        room_category="FAMY", rate_plan_code="RBBR", total_amount=600.0,
    )


class AmendPayloadTests(unittest.TestCase):
    def test_occupant_only_update_sends_comment_not_room_stay(self):
        req = UpdateReservationRequest(
            reservation_id="123",
            occupants=[RoomOccupant(first_name="Ann", last_name="Lead", is_primary=True),
                       RoomOccupant(first_name="Bob", last_name="Two")],
            sharing_assignments=[DateSharingAssignment(date=A, occupant_names=["Ann Lead", "Bob Two"], bed_type_preference="TWIN")],
        )
        body = _client()._build_ohip_amend_payload(req, _current(), A, D, "FAMY", req.occupants)
        res = body["reservations"][0]
        self.assertEqual(res["reservationIdList"], [{"id": "123", "type": "Reservation"}])
        self.assertNotIn("roomStay", res)
        self.assertNotIn("reservationGuests", res)
        text = res["comments"]["commentInfo"][0]["comment"]["text"]["value"]
        self.assertIn("Ann Lead (lead)", text)
        self.assertIn("2027-06-10: Ann Lead, Bob Two (TWIN)", text)

    def test_date_change_keeps_current_rate_plan_and_uses_start_end(self):
        req = UpdateReservationRequest(reservation_id="123", departure_date=dt.date(2027, 6, 13))
        body = _client()._build_ohip_amend_payload(req, _current(), A, dt.date(2027, 6, 13), "FAMY", [])
        rate = body["reservations"][0]["roomStay"]["roomRates"][0]
        self.assertEqual(rate["ratePlanCode"], "RBBR")
        self.assertEqual((rate["start"], rate["end"]), ("2027-06-10", "2027-06-13"))
        self.assertEqual(rate["rates"]["rate"][0]["end"], "2027-06-13")


class ParseReservationTests(unittest.TestCase):
    def test_room_type_rate_plan_and_comments_from_room_rates(self):
        payload = {"reservations": {"reservation": [{
            "hotelId": "ROSA", "reservationStatus": "Reserved",
            "roomStay": {"arrivalDate": "2027-06-10", "departureDate": "2027-06-12",
                         "roomRates": [{"roomType": "BVTW", "ratePlanCode": "RBBR"}]},
            "comments": [{"comment": {"text": {"value": "Rooming list: Guests: Ann"}}}],
        }]}}
        detail = _client()._parse_reservation_detail(payload, "123")
        self.assertEqual((detail.room_category, detail.rate_plan_code), ("BVTW", "RBBR"))
        self.assertEqual(detail.comment_texts, ["Rooming list: Guests: Ann"])


class PhoneProfileWriteTests(unittest.TestCase):
    def test_phone_update_keeps_profile_and_changes_only_primary_phone(self):
        import io as _io
        import json as _json
        from unittest.mock import patch
        from rosapenna_backend.integrations.opera import client as client_module

        client = OperaClient(OperaSettings(HOTEL_ID="ROSA", OPERA_ALLOW_LIVE_WRITES=True, OPERA_GATEWAY_URL="https://opera.example.test", OPERA_HOSTNAME=""))
        reservation = {"reservations": {"reservation": [{
            "hotelId": "ROSA", "reservationStatus": "Reserved",
            "roomStay": {"arrivalDate": "2027-06-10", "departureDate": "2027-06-12", "roomRates": [{"roomType": "FAMY"}]},
            "reservationGuests": [{"profileInfo": {"profileIdList": [{"id": "687128", "type": "Profile"}]}, "primary": True}],
        }]}}
        profile = {"profileIdList": [{"type": "Profile", "id": "687128"}], "profileDetails": {
            "customer": {"personName": [{"givenName": "Ann", "surname": "Lead"}]},
            "telephones": {"telephoneInfo": [{"telephone": {"phoneNumber": "+1 000", "primaryInd": True}}]},
            "emails": {"emailInfo": [{"email": {"emailAddress": "keep@example.com"}}]}}}
        sent = []

        def fake_urlopen(req, timeout=None):
            if req.get_method() == "PUT":
                body = _json.loads(req.data)
                sent.append((req.full_url, body))
                profile.update(body)
                return _io.BytesIO(b"")
            if "/crm/v1/profiles/687128" in req.full_url:
                return _io.BytesIO(_json.dumps(profile).encode())
            return _io.BytesIO(_json.dumps(reservation).encode())

        with patch.object(OperaClient, "is_configured", True), \
             patch.object(OperaClient, "_get_oauth_token", lambda self: "t"), \
             patch.object(client_module.urllib.request, "urlopen", fake_urlopen):
            evidence = client.update_reservation_phone("123", "+353 87 000 0000")
        self.assertTrue(evidence.verified_via_readback)
        url, body = sent[0]
        self.assertTrue(url.endswith("/crm/v1/profiles/687128"))
        details = body["profileDetails"]
        self.assertEqual(details["telephones"]["telephoneInfo"][0]["telephone"]["phoneNumber"], "+353 87 000 0000")
        self.assertEqual(details["emails"]["emailInfo"][0]["email"]["emailAddress"], "keep@example.com")
        self.assertEqual(details["customer"]["personName"][0]["surname"], "Lead")


class CreatePayloadTests(unittest.TestCase):
    def test_comments_are_reservation_level(self):
        from rosapenna_backend.integrations.opera.schemas import CreateReservationRequest

        req = CreateReservationRequest(
            booking_intent_id="bki_1", arrival_date=A, departure_date=D, room_category="FAMY",
            rate_plan_code="RBBR", occupants=[RoomOccupant(first_name="Ann", last_name="Lead", is_primary=True)],
            special_requests="Late arrival",
        )
        res = _client()._build_ohip_create_payload(req)["reservations"]["reservation"][0]
        self.assertNotIn("comments", res["roomStay"])
        self.assertEqual(res["comments"][0]["comment"]["text"]["value"], "Late arrival")


if __name__ == "__main__":
    unittest.main()
