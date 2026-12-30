from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from unittest.mock import patch
from uuid import uuid4

from tests.support import WhatsAppTest, SessionLocal, engine
from app.models import Subscription, MetaConnection, PlanEntitlement
from app.services.permissions import admit_customer

NOW = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)


class BillingRules(WhatsAppTest):
    paid_workspace = False

    def setUp(self):
        super().setUp()
        self.clock = self.enterContext(patch("app.services.permissions.now_utc", return_value=NOW))
        self.number = str(uuid4().int)[:13]

    def link(self):
        self.db.add(MetaConnection(business_id=self.business_id, waba=self.number, phone_id=self.number,
                                   phone=self.number, encrypted_token="fake", active=True))
        self.db.commit()

    def status(self):
        response = self.api("GET", f"/api/billing/subscription/{self.business_id}")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_email_and_google_trial_deadline_and_billing_access(self):
        from app.config import settings
        from app.rate_limits import limiter
        limiter.reset()
        for provider in ("register", "google"):
            self.clock.return_value = NOW
            email = f"{uuid4()}@example.com"
            data = dict(business_name="Test Store")
            if provider == "register":
                data.update(email=email, password="TestSignUp123!")
            else:
                data.update(credential="fake")
            with patch.object(settings, "GOOGLE_CLIENT_ID", "test"), patch(
                    "app.routers.users.verify_google_token", return_value={"email": email}):
                res = self.client.post("/api/auth/" + provider, json=data)
            self.assertIn(res.status_code, (200, 201))
            token = res.json()["access_token"]
            headers = {"Authorization": "Bearer " + token}
            path = "/api/billing/subscription/" + res.json()["business_id"]
            self.clock.return_value += timedelta(days=14)
            status = self.client.get(path, headers=headers).json()
            self.assertEqual(status["status"], "trialing")
            self.assertFalse(status["can_use_bot"])
            self.assertEqual(self.client.get("/api/auth/business", headers=headers).status_code, 200)
            self.clock.return_value += timedelta(days=1)
            self.assertEqual(self.client.get("/api/auth/business", headers=headers).status_code, 402)
            self.assertEqual(self.client.get("/api/auth/me", headers=headers).status_code, 200)
            self.assertTrue(self.client.get(path, headers=headers).json()["workspace_locked"])
            self.assertEqual(self.client.get("/api/billing/payu", headers=headers).status_code, 200)

    def test_verifying_late_does_not_restart_trial(self):
        from app.services.permissions import start_signup_trial
        start_signup_trial(self.db, self.business_id)
        self.db.commit()
        self.clock.return_value += timedelta(days=14)
        self.link()
        self.assertTrue(self.status()["can_use_bot"])
        self.clock.return_value += timedelta(days=1)
        self.assertTrue(self.status()["workspace_locked"])

    def test_verified_only_and_no_reset_on_relink_or_transfer(self):
        self.assertFalse(self.status()["can_use_bot"])
        self.link()
        first = self.status()
        self.assertEqual(first["status"], "trialing")
        self.assertTrue(first["can_use_bot"])
        self.clock.return_value += timedelta(days=2)
        self.db.delete(self.db.get(MetaConnection, self.business_id))
        self.db.commit()
        self.assertFalse(self.status()["can_use_bot"])
        self.link()
        self.assertEqual(self.status()["subscription_end_date"], first["subscription_end_date"])
        self.db.delete(self.db.get(MetaConnection, self.business_id))
        self.db.commit()
        self.business_id, self.login = self.make_business()
        self.link()
        self.assertEqual(self.status()["reason"], "trial_used")
        self.assertFalse(self.status()["can_use_bot"])

    def test_legacy_starter_and_lock_after_expiry(self):
        self.db.add(Subscription(business_id=self.business_id, status="active"))
        self.link()
        self.assertTrue(self.status()["can_use_bot"])
        self.event("Before")
        self.clock.return_value += timedelta(days=15)
        self.event("After")
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(self.status()["status"], "expired")
        path = f"/api/businesses/{self.business_id}/chats/{self.chat().id}/messages"
        self.assertEqual(self.api("POST", path, json={"content":"Manual"}).status_code, 402)
        self.assertEqual(len(self.transcript()), 3)
        with patch("app.routers.chat.agent_graph") as graph:
            self.client.post(f"/api/chat/{self.business_id}", json={"content":"Hello"})
            graph.invoke.assert_not_called()

    def test_grace_has_exact_deadline(self):
        self.db.add(Subscription(business_id=self.business_id, status="past_due", payment_failed_at=NOW))
        self.db.commit()
        self.clock.return_value += timedelta(hours=23, minutes=59)
        self.assertTrue(self.status()["can_use_bot"])
        self.clock.return_value += timedelta(minutes=1)
        self.assertEqual(self.status()["status"], "expired")

    def limited_plan(self):
        plan = uuid4().hex
        self.db.add(PlanEntitlement(plan_type=plan, max_conversations=1))
        self.db.add(Subscription(business_id=self.business_id, plan_type=plan, status="active",
                                 subscription_start_date=NOW, subscription_end_date=NOW+timedelta(days=31)))
        self.db.commit()

    def test_cycle_limits_allow_repeat_customers(self):
        self.limited_plan()
        self.event("First")
        self.event("Again")
        self.event("Another", contact="918888888888")
        self.assertEqual(len(self.asked), 2)
        self.assertEqual(self.status()["customers_used"], 1)
        self.clock.return_value += timedelta(days=31)
        self.assertFalse(self.status()["can_use_bot"])
        sub = self.db.query(Subscription).filter_by(business_id=self.business_id).one()
        sub.status = "active"
        sub.subscription_start_date = self.clock.return_value
        sub.subscription_end_date = self.clock.return_value + timedelta(days=31)
        self.db.commit()
        self.assertEqual(self.status()["customers_used"], 0)
        self.event("New term", contact="918888888888")
        self.assertEqual(len(self.asked), 3)

    def test_annual_term_pools_monthly_allowance(self):
        self.limited_plan()
        sub = self.db.query(Subscription).filter_by(business_id=self.business_id).one()
        sub.subscription_end_date = NOW + timedelta(days=365)
        self.db.commit()
        self.assertEqual(self.status()["customer_limit"], 12)

    def test_unconfigured_paid_plan_has_no_implicit_ai_access(self):
        self.db.add(Subscription(business_id=self.business_id, status="active", plan_type="UNKNOWN",
                                 subscription_start_date=NOW, subscription_end_date=NOW+timedelta(days=31)))
        self.db.commit()
        self.assertFalse(self.status()["can_use_bot"])

    def test_last_slot_is_atomic(self):
        if engine.dialect.name != "postgresql":
            self.skipTest("PostgreSQL row locks")
        self.limited_plan()
        def reserve(_):
            with SessionLocal.begin() as db:
                return admit_customer(db, self.business_id, uuid4())
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(reserve, range(8))), 1)
