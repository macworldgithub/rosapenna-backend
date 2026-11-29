"""N09 live Prommt balance gateway, with a mocked Prommt client (no network)."""

import json
import time
import unittest
from decimal import Decimal
from unittest.mock import MagicMock

from rosapenna_backend.integrations.payments.balance_gateway import (
    BalanceGatewayError,
    BalanceGatewaySignatureError,
    PrommtBalanceGateway,
)
from rosapenna_backend.integrations.prommt import PrommtError
from rosapenna_backend.integrations.prommt.schemas import PrommtPaymentDetailsResponse, PrommtPaymentRequestResponse


def _client():
    c = MagicMock()
    c.create_payment_request.return_value = PrommtPaymentRequestResponse(resourceId="pr_1", url="https://pay.prommt.com/l/abc")
    c.verify_webhook_signature.return_value = True
    c.verify_timestamp.return_value = True
    return c


def _create(gw):
    return gw.create_balance_request(
        booking_reference="rsp-1", property_id="ROSA", amount="1080.00", currency="EUR",
        payer_email="g@example.com", payer_name="Ann Guest", booking_revision=1, ledger_version=2,
        accepted_snapshot_hash="h" * 32, command_id="cmd_12345678", idempotency_key="idem_12345678",
    )


def _hook(resource="pr_1"):
    return json.dumps({
        "eventId": "evt_1", "type": "PAYMENT_REQUEST", "timestamp": int(time.time()),
        "event": "PAID_SUCCESS", "resourceId": resource, "mode": "LIVE",
    }).encode()


class PrommtBalanceGatewayTests(unittest.TestCase):
    def test_create_sends_balance_external_id_and_payer_name(self):
        c = _client()
        doc = _create(PrommtBalanceGateway(client=c))
        sent = c.create_payment_request.call_args.args[0]
        self.assertEqual(sent.external_id, f"BAL:RSP-1:{doc.payment_id}")
        self.assertEqual((sent.payer_first_name, sent.payer_last_name), ("Ann", "Guest"))
        self.assertEqual(sent.amount, 1080.0)
        self.assertFalse(doc.is_test)
        self.assertEqual(doc.provider, "prommt")
        self.assertEqual(doc.hosted_url, "https://pay.prommt.com/l/abc")

    def test_create_rejects_non_https_link(self):
        c = _client()
        c.create_payment_request.return_value = PrommtPaymentRequestResponse(resourceId="pr_1", url="/dev/payments/x")
        with self.assertRaises(BalanceGatewayError):
            _create(PrommtBalanceGateway(client=c))

    def test_create_wraps_prommt_error(self):
        c = _client()
        c.create_payment_request.side_effect = PrommtError("boom")
        with self.assertRaises(BalanceGatewayError):
            _create(PrommtBalanceGateway(client=c))

    def test_verify_uses_api_status_not_webhook(self):
        c = _client()
        c.get_payment_details.return_value = PrommtPaymentDetailsResponse(
            status="PAID_SUCCESS", amount=Decimal("1080.00"), currency="EUR",
            externalId="BAL:RSP-1:pay_bal_abcdef123456", transactionId="tx_1",
        )
        ev = PrommtBalanceGateway(client=c).verify_event(_hook(), "sig")
        c.get_payment_details.assert_called_once_with("pr_1")
        self.assertEqual((ev.status, ev.amount, ev.booking_reference), ("completed", "1080.00", "RSP-1"))
        self.assertEqual(ev.evidence_source, "prommt_verified")

    def test_verify_created_status_is_pending(self):
        c = _client()
        c.get_payment_details.return_value = PrommtPaymentDetailsResponse(
            status="CREATED", amount=Decimal("1080.00"), currency="EUR", externalId="BAL:RSP-1:pay_bal_abcdef123456",
        )
        self.assertEqual(PrommtBalanceGateway(client=c).verify_event(_hook(), "sig").status, "pending")

    def test_verify_rejects_bad_signature_and_foreign_requests(self):
        c = _client()
        c.verify_webhook_signature.return_value = False
        with self.assertRaises(BalanceGatewaySignatureError):
            PrommtBalanceGateway(client=c).verify_event(_hook(), "bad")
        c = _client()
        c.get_payment_details.return_value = PrommtPaymentDetailsResponse(
            status="PAID_SUCCESS", amount=Decimal("1.00"), currency="EUR", externalId="QTE-deposit",
        )
        with self.assertRaises(BalanceGatewaySignatureError):
            PrommtBalanceGateway(client=c).verify_event(_hook(), "sig")


if __name__ == "__main__":
    unittest.main()
