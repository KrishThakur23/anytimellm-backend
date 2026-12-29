import unittest
from unittest.mock import patch

from tests.support import app, settings, TestClient


class StartupTests(unittest.TestCase):
    def test_production_secrets(self):
        with patch.object(settings, "APP_ENV", "production"):
            for key, value in (("JWT_SECRET_KEY", ""), ("JWT_SECRET_KEY", "anytimellm_secret_key_change_me_in_production")):
                with self.subTest(key=key), patch.object(settings, key, value):
                    with self.assertRaisesRegex(RuntimeError, key), TestClient(app):
                        pass

    def test_database_failure_aborts_startup(self):
        with patch("app.main.Base.metadata.create_all", side_effect=RuntimeError("offline")):
            with self.assertLogs("app.main", level="ERROR"):
                with self.assertRaisesRegex(RuntimeError, "offline"), TestClient(app):
                    pass

    def test_restart(self):
        for _ in range(2):
            with TestClient(app) as client:
                self.assertEqual(client.get("/").status_code, 200)
