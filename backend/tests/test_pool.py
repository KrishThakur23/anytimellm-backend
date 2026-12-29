from unittest.mock import patch

from tests.support import WhatsAppTest, engine


class ConnectionBudget(WhatsAppTest):
    def test_manual_send_releases_checkout(self):
        self.event("Hi")
        path = f"/api/businesses/{self.business_id}/chats/{self.chat().id}/messages"
        self.db.close()
        seen = []

        async def send(business, contact, content):
            seen.append(engine.pool.checkedout())
            return {"id": "operator-reply"}

        with patch("app.routers.auth.send_whatsapp_message", send):
            response = self.api("POST", path, json={"content": "Hello"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(seen, [0])

    def test_full_pool_returns_service_unavailable_then_recovers(self):
        if engine.dialect.name != "postgresql":
            self.skipTest("PostgreSQL checkout timeout")
        from app.config import settings
        self.db.close()
        held = []
        try:
            for _ in range(settings.DB_POOL_SIZE + settings.DB_MAX_OVERFLOW):
                held.append(engine.connect())
            response = self.api("GET", "/api/auth/me")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.headers["retry-after"], "3")
        finally:
            for connection in held:
                connection.close()
        self.assertEqual(self.api("GET", "/api/auth/me").status_code, 200)
