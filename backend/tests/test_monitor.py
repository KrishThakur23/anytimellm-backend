import importlib.util
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import smtplib
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from tests.support import WhatsAppTest, settings
from app import monitor_probe
from app.models import MetaConnection, MetaInbox

spec = importlib.util.spec_from_file_location("monitor", Path(__file__).resolve().parents[2] / "ops/monitor.py")
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)


class Notifications(unittest.TestCase):
    def test_fleeting_failure_and_no_repeat(self):
        send, state = Mock(), {}
        for ok in (False, False, True, False, False):
            monitor.evaluate({"database": ok}, state, send)
        send.assert_not_called()
        for _ in range(12):
            monitor.evaluate({"database": False}, state, send)
        send.assert_called_once_with({"database"}, set())
        for sample in ({"database": True}, {}, {"database": False}):
            monitor.evaluate(sample, state, send)
        self.assertEqual(send.call_count, 1)
        for _ in range(4):
            monitor.evaluate({"database": True}, state, send)
        self.assertEqual(send.call_count, 2)
        send.assert_called_with(set(), {"database"})

    def test_timer_persists_and_retries_unsent_digest(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
            "STATE_DIRECTORY": folder, "MONITOR_EMAIL_ENABLED": "true"
        }), patch.object(monitor, "run_checks", return_value={"local": False, "public": False}), \
                patch.object(monitor, "notify", side_effect=[smtplib.SMTPException("private"), None]) as send, \
                patch("sys.stderr") as err:
            for _ in range(6):
                self.assertEqual(monitor.main(), 1)
            self.assertNotIn("private", str(err.mock_calls))
            self.assertEqual(send.call_count, 2)
            send.assert_called_with({"local", "public"}, set())

    def test_disabled_and_missing_samples_never_send_recovery(self):
        state, send = {}, Mock()
        for _ in range(4):
            monitor.evaluate({"inbox": False}, state, None)
        for _ in range(4):
            monitor.evaluate({"inbox": True}, state, send)
        send.assert_not_called()

    def test_notifications_require_tls_and_contain_only_fixed_descriptions(self):
        with patch.dict(os.environ, {"SMTP_FROM": "notify@example.org", "SMTP_HOST": "smtp.example.org",
                "SMTP_PORT": "587", "SMTP_USER": "user", "SMTP_PASSWORD": "private-password",
                "MONITOR_TO": "ops@example.org"}), patch.object(smtplib, "SMTP") as connect:
            monitor.notify({"local", "inbox"}, set())
            client = connect.return_value.__enter__.return_value
            self.assertEqual([c[0] for c in client.method_calls], ["starttls", "login", "send_message"])
            message = client.send_message.call_args.args[0]
            self.assertEqual(message["To"], "ops@example.org")
            self.assertNotIn("private-password", str(message))
            self.assertIn("WhatsApp", message.get_content())
            client.starttls.side_effect = smtplib.SMTPNotSupportedError("no TLS")
            with self.assertRaises(smtplib.SMTPNotSupportedError):
                monitor.notify({"local"}, set())
            self.assertEqual(client.login.call_count, 1)

    def test_probe_timeout_and_error_burst(self):
        journal = subprocess.CompletedProcess([], 0, b"ANYTIMELLM_HTTP_5XX\n" * 10, b"")
        with patch.object(monitor, "healthy", return_value=True), patch.object(
            subprocess, "run", side_effect=[subprocess.TimeoutExpired("probe", 12), journal]
        ) as run, patch.dict(os.environ, {"SMTP_PASSWORD": "private-password"}):
            checks = monitor.run_checks()
            self.assertFalse(checks["probe"])
            self.assertFalse(checks["errors"])
            self.assertNotIn("database", checks)
            for call in run.call_args_list:
                self.assertNotIn("SMTP_PASSWORD", call.kwargs["env"])


class MonitorDatabase(WhatsAppTest):
    def test_old_inbox_event(self):
        link = MetaConnection(business_id=self.business_id, phone=str(uuid4().int)[:12], waba=uuid4().hex,
                              phone_id=uuid4().hex, encrypted_token="fake", active=True)
        self.db.add(link)
        self.db.flush()
        row = MetaInbox(id=uuid4().hex, generation=link.generation, payload={}, outgoing=False,
                        created_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=11))
        self.db.add(row)
        self.db.commit()
        with patch.object(settings, "META_COEXISTENCE_ENABLED", True), patch.object(monitor_probe, "ready", return_value=True):
            self.assertFalse(monitor_probe.probe()["inbox"])
            self.db.delete(row)
            self.db.commit()
            self.assertTrue(monitor_probe.probe()["inbox"])


del WhatsAppTest
