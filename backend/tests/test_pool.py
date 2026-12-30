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

    def test_bcrypt_runs_without_database_checkout(self):
        from app.models import User
        email = self.db.query(User).filter_by(business_id=self.business_id).one().email
        self.db.close()
        seen = []

        def verify(*args):
            seen.append(engine.pool.checkedout())
            return True

        with patch("app.routers.users.verify_password", verify):
            response = self.client.post("/api/auth/login", json={"email": email, "password": "example-password"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(seen, [0])

    def test_admission_reserves_reads_and_recovers_from_cancellation(self):
        import anyio
        from contextlib import asynccontextmanager
        from fastapi import Request
        from sqlalchemy.exc import TimeoutError as PoolTimeout
        from app.database import get_db, settings

        session = asynccontextmanager(get_db)
        read = Request({"type": "http", "method": "GET"})
        write = Request({"type": "http", "method": "POST"})
        self.db.close()

        async def exercise():
            async def hold(*, task_status):
                async with session(write) as db:
                    db.connection()
                    task_status.started()
                    await anyio.sleep_forever()

            async with anyio.create_task_group() as group:
                await group.start(hold)
                with self.assertRaises(PoolTimeout):
                    async with session(write):
                        self.fail("slow requests exhausted the read reserve")
                async with session(read) as db:
                    self.assertEqual(db.connection().exec_driver_sql("SELECT 1").scalar(), 1)
                group.cancel_scope.cancel()
            self.assertEqual(engine.pool.checkedout(), 0)
            async with session(write) as db:
                self.assertEqual(db.connection().exec_driver_sql("SELECT 1").scalar(), 1)

        with patch.multiple(settings, DB_POOL_SIZE=2, DB_POOL_TIMEOUT=0.1):
            anyio.run(exercise)
