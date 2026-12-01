"""Live deposit safety: no real Prommt call is possible here. Every HTTP call is mocked,
and a tripwire fails the test if any code reaches the real network functions."""

import io
import json
import types
import unittest
from decimal import Decimal
from unittest.mock import patch

from pydantic import SecretStr

from rosapenna_backend.integrations.prommt import client as prommt_client_module
from rosapenna_backend.integrations.prommt.client import PrommtClient, PrommtError, PrommtSettings
from rosapenna_backend.integrations.prommt.schemas import PrommtCreatePaymentRequest


def _tripwire(*args, **kwargs):
    raise AssertionError("A real network call was attempted")


def _live_settings(**over):
    values = dict(PROMMT_API_KEY=SecretStr("k"), PROMMT_MODE="LIVE", PROMMT_ALLOW_LIVE_CALLS=True,
                  PROMMT_BASE_URL="https://gw.prommt.com/api/v1", PROMMT_WEBHOOK_SECRET=SecretStr("w"))
    values.update(over)
    return PrommtSettings(**values)


PROD = types.SimpleNamespace(environment="production", payment_mode="prommt_live")
TEST_ENV = types.SimpleNamespace(environment="test", payment_mode="prommt_test")


def _request():
    return PrommtCreatePaymentRequest(
        amount=360.0, currency="EUR", payerEmail="g@example.com", payerFirstName="Ann",
        payerLastName="Guest", externalId="RSP-20270101-ABC123", description="Deposit",
    )


class _FakeOpener:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def open(self, req, timeout=None):
        self.calls.append((req.get_method(), req.full_url))
        for key, body in self.routes.items():
            if req.full_url.endswith(key):
                return io.BytesIO(json.dumps(body).encode())
        raise AssertionError(f"Unexpected URL {req.full_url}")


def _routes(listed_mode="LIVE", amount=360.0):
    record = {"id": "pr_9", "externalId": "RSP-20270101-ABC123", "requestedAmount": amount, "currency": "EUR"}
    return {
        "/paymentrequests": {"resourceId": "pr_9", "url": "https://pay.prommt.com/link/pr_9"},
        "/paymentrequests?mode=LIVE": {"content": [record] if listed_mode == "LIVE" else []},
        "/paymentrequests?mode=TEST": {"content": [record] if listed_mode == "TEST" else []},
    }


@patch.object(prommt_client_module.urllib.request, "urlopen", _tripwire)
class LiveDepositClientTests(unittest.TestCase):
    def test_refused_in_test_environment_before_any_call(self):
        with patch("rosapenna_backend.config.settings", TEST_ENV), \
             patch.object(prommt_client_module.urllib.request, "build_opener", _tripwire):
            client = PrommtClient(_live_settings())
            self.assertFalse(client.live_ready())
            with self.assertRaises(PrommtError):
                client.create_live_checkout_link(_request())
            with self.assertRaises(PrommtError):
                client.get_live_payment_details("pr_9")

    def test_refused_when_prommt_mode_not_live_or_live_calls_off(self):
        with patch("rosapenna_backend.config.settings", PROD), \
             patch.object(prommt_client_module.urllib.request, "build_opener", _tripwire):
            for settings in (_live_settings(PROMMT_MODE="TEST"), _live_settings(PROMMT_ALLOW_LIVE_CALLS=False),
                             _live_settings(PROMMT_BASE_URL="https://evil.example/api/v1")):
                with self.assertRaises(PrommtError):
                    PrommtClient(settings).create_live_checkout_link(_request())

    def test_live_link_created_and_verified_in_live_list(self):
        opener = _FakeOpener(_routes())
        with patch("rosapenna_backend.config.settings", PROD), \
             patch.object(prommt_client_module.urllib.request, "build_opener", lambda *a: opener):
            created = PrommtClient(_live_settings()).create_live_checkout_link(_request())
        self.assertEqual(created.payment_url, "https://pay.prommt.com/link/pr_9")
        self.assertEqual(created.prommt_mode, "LIVE")
        self.assertEqual([c[1] for c in opener.calls], [
            "https://gw.prommt.com/api/v1/paymentrequests",
            "https://gw.prommt.com/api/v1/paymentrequests?mode=LIVE",
        ])

    def test_account_in_test_mode_returns_test_link(self):
        # The TEST/LIVE switch is on the Prommt website; production follows it.
        opener = _FakeOpener(_routes(listed_mode="TEST"))
        with patch("rosapenna_backend.config.settings", PROD), \
             patch.object(prommt_client_module.urllib.request, "build_opener", lambda *a: opener):
            created = PrommtClient(_live_settings()).create_live_checkout_link(_request())
        self.assertEqual(created.prommt_mode, "TEST")

    def test_link_withheld_when_neither_mode_lists_request(self):
        opener = _FakeOpener(_routes(listed_mode="NONE"))
        with patch("rosapenna_backend.config.settings", PROD), \
             patch.object(prommt_client_module.urllib.request, "build_opener", lambda *a: opener):
            with self.assertRaisesRegex(PrommtError, "LIVE/TEST. The link was withheld"):
                PrommtClient(_live_settings()).create_live_checkout_link(_request())

    def test_link_withheld_on_amount_mismatch(self):
        opener = _FakeOpener(_routes(amount=1.0))
        with patch("rosapenna_backend.config.settings", PROD), \
             patch.object(prommt_client_module.urllib.request, "build_opener", lambda *a: opener):
            with self.assertRaises(PrommtError):
                PrommtClient(_live_settings()).create_live_checkout_link(_request())

    def test_live_details_read(self):
        opener = _FakeOpener({"/paymentrequests/pr_9": {
            "status": "PAID_SUCCESS", "amount": 360.0, "currency": "EUR",
            "externalId": "RSP-20270101-ABC123", "transactionId": "tx_1"}})
        with patch("rosapenna_backend.config.settings", PROD), \
             patch.object(prommt_client_module.urllib.request, "build_opener", lambda *a: opener):
            details = PrommtClient(_live_settings()).get_live_payment_details("pr_9")
        self.assertEqual((details.status, details.amount), ("PAID_SUCCESS", Decimal("360.0")))


class LiveDepositConfigTests(unittest.TestCase):
    def _validate(self, environment, env_vars):
        from rosapenna_backend import config

        fake = config.Settings(BOOKING_ENVIRONMENT=environment, BOOKING_PAYMENT_MODE="prommt_live")
        with patch.object(config, "settings", fake), patch.dict("os.environ", env_vars, clear=False):
            config.validate_security_settings()

    def test_prommt_live_refused_in_development_and_test(self):
        for environment in ("development", "test"):
            with self.assertRaises(RuntimeError):
                self._validate(environment, {"PROMMT_ALLOW_LIVE_CALLS": "false"})

    def test_prommt_live_refused_without_allow_flag(self):
        with self.assertRaises(RuntimeError):
            self._validate("production", {"PROMMT_ALLOW_LIVE_CALLS": "false"})


class LiveDepositServiceTests(unittest.TestCase):
    def test_live_record_verified_through_live_lookup_only(self):
        from mongomock import MongoClient
        from rosapenna_backend.integrations.prommt.schemas import PrommtPaymentDetailsResponse
        from rosapenna_backend.services.package_pricing import PackagePricingService

        db = MongoClient(tz_aware=True)["live_dep"]
        svc = PackagePricingService.__new__(PackagePricingService)
        svc.settings = PROD
        svc.payments_collection = db["package_payments"]
        svc._payments_cache = {}
        calls = []

        class _Client:
            def get_test_payment_details(self, rid):
                raise AssertionError("TEST lookup used for a live deposit")

            def get_live_payment_details(self, rid):
                calls.append(rid)
                return PrommtPaymentDetailsResponse(
                    status="PAID_SUCCESS", amount=Decimal("360.00"), currency="EUR",
                    externalId="RSP-1", transactionId="tx_live",
                )

        svc.prommt_client = _Client()
        db["package_payments"].insert_one({
            "payment_id": "pay_1", "booking_reference": "RSP-1", "quote_id": "QTE-1", "prommt_request_id": "pr_9",
            "evidence_source": "prommt", "is_test": False, "purpose": "deposit", "amount": "360.00",
            "currency": "EUR", "status": "unpaid",
        })
        paid = svc.reconcile_prommt_test_payment("pay_1")
        self.assertEqual(calls, ["pr_9"])
        self.assertEqual((paid["status"], paid["transaction_id"]), ("verified_paid", "tx_live"))

        # Production with the Prommt account in TEST mode: the TEST deposit is verified through the
        # production lookup (never the isolated TEST profile) and must match the saved amount.
        db["package_payments"].insert_one({
            "payment_id": "pay_t", "booking_reference": "RSP-1", "quote_id": "QTE-2", "prommt_request_id": "pr_t",
            "evidence_source": "prommt", "is_test": True, "prommt_mode": "TEST", "purpose": "deposit",
            "amount": "360.00", "currency": "EUR", "status": "unpaid",
        })
        paid_test = svc.reconcile_prommt_test_payment("pay_t")
        self.assertEqual(calls, ["pr_9", "pr_t"])
        self.assertEqual(paid_test["status"], "verified_paid")


if __name__ == "__main__":
    unittest.main()
