import asyncio
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from tests.support import WhatsAppTest, settings
from app.models import Subscription, Message, Order, Customer, Conversation
from app.services.permissions import check_subscription_expiry
from app.services.pubsub import ChatPubSub


class Reliability(WhatsAppTest):
    paid_workspace = False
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

    def test_logout_and_stream_isolation(self):
        path = f"/api/businesses/{self.business_id}/chats/stream"
        _, other = self.make_business()
        self.assertEqual(self.client.get(path, headers=other).status_code, 403)
        self.assertEqual(self.api("POST", "/api/auth/logout").status_code, 200)
        self.assertEqual(self.api("GET", path).status_code, 401)
        self.assertEqual(self.api("GET", "/api/auth/me").status_code, 401)

    def test_chat_list_checks_auth_membership_and_revocation(self):
        path = f"/api/businesses/{self.business_id}/chats"
        _, other = self.make_business()
        self.assertIn(self.client.get(path).status_code, (401, 403))
        self.assertEqual(self.client.get(path, headers=other).status_code, 403)
        self.assertEqual(self.api("POST", "/api/auth/logout").status_code, 200)
        self.assertEqual(self.api("GET", path).status_code, 401)

    def test_chat_list_limits_each_history_and_preserves_empty_chats(self):
        self.link_inbox()
        path = f"/api/businesses/{self.business_id}/chats"
        self.assertEqual(self.api("GET", path).json()["total"], 0)
        now = datetime.utcnow()
        for size in (0, 30, 45):
            customer = Customer(business_id=self.business_id, phone_number=str(size))
            chat = Conversation(business_id=self.business_id, customer=customer, channel="whatsapp")
            chat.messages = [
                Message(sender="customer", content=f"{size}-{i}", created_at=now + timedelta(seconds=i))
                for i in range(size)
            ]
            self.db.add(chat)
        self.db.commit()
        result = self.api("GET", path).json()
        self.assertEqual(result["total"], 3)
        self.assertEqual(len(result["items"]), 3)
        for item in result["items"]:
            size = int(item["customer_phone"])
            self.assertEqual(item["has_older"], size > 30)
            self.assertEqual([m["content"] for m in item["messages"]],
                             [f"{size}-{i}" for i in range(max(0, size-30), size)])

    def test_chat_history_pages_are_disjoint_and_scoped(self):
        self.link_inbox()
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

    def test_order_values_keep_currencies_separate(self):
        self.event("Hello")
        customer = self.chat().customer_id
        for state, currency, price in [("confirmed", "$", 10), ("ready", "$", 2.5),
                                       ("completed", "₹", 30), ("pending", "$", 100),
                                       ("rejected", "£", 15), ("cancelled", "$", 99)]:
            self.db.add(Order(business_id=self.business_id, customer_id=customer, status=state,
                              details={"items":[{"name":"Tea","price":price,"currency":currency,"quantity":1}]}))
        self.db.commit()
        path = f"/api/businesses/{self.business_id}"
        metrics = self.api("GET", path+"/analytics").json()
        self.assertEqual(metrics["orderValues"], {"$":12.5,"₹":30})
        self.assertEqual(metrics["revenue"], 30)
        self.assertEqual(metrics["orderCount"], 3)
        self.assertEqual({i["currency"]:i["quantity"] for i in metrics["topItems"]}, {"$":2,"₹":1})
        self.assertEqual(self.api("GET", path+"/stats").json()["order_values_today"], metrics["orderValues"])

    def test_web_session_continuity_and_isolation(self):
        self.activate_plan(self.business_id)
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
