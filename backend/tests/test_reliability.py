import asyncio
import hashlib
import hmac
import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from tests.support import WhatsAppTest, settings
from app.models import BillingWebhookEvent, Subscription, Message, Order
from app.services.permissions import check_subscription_expiry
from app.services.pubsub import ChatPubSub


class Reliability(WhatsAppTest):
    def test_google_requires_configured_audience(self):
        with patch.object(settings, "GOOGLE_CLIENT_ID", ""):
            self.assertEqual(self.client.post("/api/auth/google", json={"credential":"test"}).status_code, 503)

    def test_google_requires_verified_email(self):
        with patch.object(settings, "GOOGLE_CLIENT_ID", "unit-test"), patch(
            "google.oauth2.id_token.verify_oauth2_token", return_value={"email":"test@example.com","email_verified":False}
        ):
            self.assertEqual(self.client.post("/api/auth/google", json={"credential":"test"}).status_code, 401)

    def test_no_simulated_upgrade(self):
        r = self.api("POST", "/api/billing/upgrade", json={"plan_type":"GROWTH"})
        self.assertEqual(r.status_code, 503)
        self.assertIsNone(self.db.query(Subscription).filter_by(business_id=self.business_id).first())

    def test_webhook_needs_secret_and_is_idempotent(self):
        path = "/api/billing/webhook/razorpay"
        body = json.dumps({"event":"payment.captured", "payload":{"payment":{"entity":{
            "notes":{"business_id":str(self.business_id)}}}}}).encode()
        with patch.object(settings, "RAZORPAY_WEBHOOK_SECRET", ""):
            self.assertEqual(self.client.post(path, content=body).status_code, 503)
        with patch.object(settings, "RAZORPAY_WEBHOOK_SECRET", "test-only"):
            self.assertEqual(self.client.post(path, content=body).status_code, 403)
            headers = {"X-Razorpay-Signature":hmac.new(b"test-only", body, hashlib.sha256).hexdigest()}
            before = self.db.query(BillingWebhookEvent).count()
            ignored = self.db.query(BillingWebhookEvent).filter_by(status="ignored").count()
            for result in ("success", "duplicate"):
                self.assertEqual(self.client.post(path, content=body, headers=headers).json()["status"], result)
            self.assertEqual(self.db.query(BillingWebhookEvent).count(), before+1)
            self.assertEqual(self.db.query(BillingWebhookEvent).filter_by(status="ignored").count(), ignored+1)

    def test_logout_and_stream_isolation(self):
        path = f"/api/businesses/{self.business_id}/chats/stream"
        _, other = self.make_business()
        self.assertEqual(self.client.get(path, headers=other).status_code, 403)
        self.assertEqual(self.api("POST", "/api/auth/logout").status_code, 200)
        self.assertEqual(self.api("GET", path).status_code, 401)
        self.assertEqual(self.api("GET", "/api/auth/me").status_code, 401)

    def test_chat_history_pages_are_disjoint_and_scoped(self):
        self.event("First", ago=7200)
        chat_id = self.chat().id
        now = datetime.utcnow()
        for i in range(62):
            self.db.add(Message(conversation_id=chat_id, created_at=now, sender="customer", content=str(i)))
        self.db.commit()
        path = f"/api/businesses/{self.business_id}/chats"
        page = self.api("GET", path).json()["items"][0]
        self.assertEqual(len(page["messages"]), 30)
        seen = set()
        while True:
            ids = [m["id"] for m in page["messages"]]
            self.assertTrue(seen.isdisjoint(ids))
            seen.update(ids)
            if not page["has_older"]:
                break
            url = f"{path}/{chat_id}/history?before={ids[0]}"
            page = self.api("GET", url).json()
        self.assertEqual(len(seen), 63)
        _, other = self.make_business()
        self.assertEqual(self.client.get(url, headers=other).status_code, 403)

    def test_metrics_include_all_pages_and_ignore_pending_orders(self):
        self.event("Hello", ago=7200)
        for i in range(13):
            self.db.add(Order(business_id=self.business_id, customer_id=self.chat().customer_id,
                              status="confirmed" if i < 12 else "pending",
                              details={"items":[{"name":"Coffee","price":"8.50","quantity":2}]}))
        self.db.commit()
        path = f"/api/businesses/{self.business_id}"
        metrics = self.api("GET", path + "/analytics").json()
        self.assertEqual(metrics["orderCount"], 12)
        self.assertEqual(metrics["revenue"], 204)
        self.assertEqual(metrics["topItems"][0]["quantity"], 24)
        stats = self.api("GET", path + "/stats").json()
        self.assertEqual(stats["followups_due"], 1)
        self.assertIsNone(stats["ai_resolution_rate"])
        _, other = self.make_business()
        self.assertEqual(self.client.get(path + "/analytics", headers=other).status_code, 403)

    def test_web_session_continuity_and_isolation(self):
        url = f"/api/chat/{self.business_id}"
        body = {"content":"Hello", "customer_phone":"test"}
        with patch("app.routers.chat.agent_graph") as graph:
            graph.invoke.side_effect = self.answer
            first = self.client.post(url, json=body).json()["session_token"]
            self.client.post(url, json=body)
            self.client.post(url, json={**body, "session_token":first})
            self.assertEqual([len(turn) for turn in self.asked], [1, 1, 3])
            other, _ = self.make_business()
            self.assertEqual(self.client.post(f"/api/chat/{other}", json={**body,"session_token":first}).status_code, 401)

    def test_page_size_cap(self):
        r = self.api("GET", f"/api/businesses/{self.business_id}/chats?limit=101")
        self.assertEqual(r.status_code, 422)

    def test_past_due_grace_period(self):
        self.db.add(Subscription(business_id=self.business_id, status="past_due",
                                 updated_at=datetime.utcnow()-timedelta(hours=25)))
        self.db.commit()
        self.assertEqual(check_subscription_expiry(self.db, self.business_id).status, "expired")


class ChatLoad(unittest.IsolatedAsyncioTestCase):
    async def test_slow_listeners_coalesce_worker_bursts(self):
        bus = ChatPubSub()
        listeners = [bus.subscribe("shop") for _ in range(100)]
        other = bus.subscribe("other")
        def burst():
            for _ in range(1000):
                bus.publish("shop")
        await asyncio.to_thread(burst)
        await asyncio.sleep(0)
        self.assertTrue(other.empty())
        for q in listeners:
            self.assertEqual(q.qsize(), 1)
            self.assertEqual(q.get_nowait(), "refresh")
            bus.unsubscribe("shop", q)
        bus.unsubscribe("other", other)
        self.assertFalse(bus._listeners)
