"""Owner-approved balance timing rule, approved N08 policy, and live SMTP transport (mocked)."""

import datetime as dt
import smtplib
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from pydantic import SecretStr

from rosapenna_backend.services.balance_schedule import balance_due_date
from rosapenna_backend.services.email_delivery import (
    DisabledConfirmationTransport,
    SmtpConfirmationTransport,
    SmtpSettings,
    build_confirmation_transport,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from seed_pre_arrival_policy import build_policy  # noqa: E402

ARRIVAL = dt.date(2027, 6, 30)


class BalanceDueDateTests(unittest.TestCase):
    def test_no_booking_date_is_six_weeks(self):
        self.assertEqual(balance_due_date(ARRIVAL), ARRIVAL - dt.timedelta(days=42))

    def test_booked_early_is_six_weeks(self):
        booked = ARRIVAL - dt.timedelta(days=120)
        self.assertEqual(balance_due_date(ARRIVAL, booked_on=booked), ARRIVAL - dt.timedelta(days=42))

    def test_booked_at_eight_weeks_keeps_six_weeks(self):
        booked = ARRIVAL - dt.timedelta(days=56)
        self.assertEqual(balance_due_date(ARRIVAL, booked_on=booked), ARRIVAL - dt.timedelta(days=42))

    def test_booked_45_days_out_gets_seven_days(self):
        booked = ARRIVAL - dt.timedelta(days=45)
        self.assertEqual(balance_due_date(ARRIVAL, booked_on=booked), booked + dt.timedelta(days=7))

    def test_booked_inside_six_weeks_is_due_at_once_window(self):
        booked = ARRIVAL - dt.timedelta(days=30)
        # Paid in full at booking; the nominal date stays at six weeks.
        self.assertEqual(balance_due_date(ARRIVAL, booked_on=booked), ARRIVAL - dt.timedelta(days=42))

    def test_accepts_datetime_and_iso_string(self):
        booked = dt.datetime(2027, 5, 15, 10, tzinfo=dt.timezone.utc)  # 46 days out
        self.assertEqual(balance_due_date(ARRIVAL, booked_on=booked), dt.date(2027, 5, 22))
        self.assertEqual(balance_due_date(ARRIVAL, booked_on="2027-05-15T10:00:00Z"), dt.date(2027, 5, 22))


class ApprovedPolicyTests(unittest.TestCase):
    def test_policy_is_approved_with_owner_timing(self):
        policy = build_policy("production", 1)
        self.assertEqual(policy.approval_status, "approved")
        self.assertEqual(policy.balance_request_lead_days, 56)
        self.assertEqual(policy.balance_due_lead_days, 42)
        self.assertEqual(policy.rooming_caddy_lead_days, 42)
        self.assertEqual(policy.late_booking_action, "immediate")
        self.assertEqual(policy.timezone, "Europe/Dublin")


def _smtp(allow=True, password="pw"):
    return SmtpSettings(
        smtp_host="smtp.example.test", smtp_port=465, smtp_secure=True, smtp_user="u",
        smtp_pass=SecretStr(password), from_email="sender@example.test", allow_live_send=allow,
    )


class SmtpTransportTests(unittest.TestCase):
    def _submit(self, transport, recipient="guest@example.com"):
        return transport.submit(b"Subject: x\r\n\r\nbody", recipient, "<m1@test>", "ATT-1")

    def test_blocked_when_live_send_off(self):
        out = self._submit(SmtpConfirmationTransport(_smtp(allow=False)))
        self.assertEqual((out.state, out.error_code), ("blocked_dependency", "LIVE_SEND_DISABLED"))

    def test_blocked_without_credentials(self):
        out = self._submit(SmtpConfirmationTransport(_smtp(password="")))
        self.assertEqual(out.error_code, "SMTP_NOT_CONFIGURED")

    def test_invalid_recipient_is_permanent(self):
        out = self._submit(SmtpConfirmationTransport(_smtp()), recipient="not-an-address")
        self.assertEqual(out.state, "permanent_failure")

    @patch("rosapenna_backend.services.email_delivery.smtplib.SMTP_SSL")
    def test_accepted(self, smtp_ssl):
        server = MagicMock()
        server.sendmail.return_value = {}
        smtp_ssl.return_value.__enter__.return_value = server
        out = self._submit(SmtpConfirmationTransport(_smtp()))
        self.assertEqual(out.state, "accepted_by_transport")
        server.sendmail.assert_called_once()

    @patch("rosapenna_backend.services.email_delivery.smtplib.SMTP_SSL")
    def test_error_after_login_is_unknown(self, smtp_ssl):
        server = MagicMock()
        server.sendmail.side_effect = smtplib.SMTPServerDisconnected("gone")
        smtp_ssl.return_value.__enter__.return_value = server
        self.assertEqual(self._submit(SmtpConfirmationTransport(_smtp())).state, "unknown")

    @patch("rosapenna_backend.services.email_delivery.smtplib.SMTP_SSL", side_effect=OSError("down"))
    def test_connect_error_is_retryable(self, _):
        self.assertEqual(self._submit(SmtpConfirmationTransport(_smtp())).state, "retryable_failure")

    def test_builder(self):
        self.assertIsInstance(build_confirmation_transport("disabled"), DisabledConfirmationTransport)
        self.assertIsInstance(build_confirmation_transport("live"), SmtpConfirmationTransport)


if __name__ == "__main__":
    unittest.main()
