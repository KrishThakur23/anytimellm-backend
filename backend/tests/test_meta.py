import asyncio
import hmac
import json
import time
from datetime import datetime
from unittest.mock import patch
from uuid import uuid4

from cryptography.fernet import Fernet

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tests.support import WhatsAppTest, CUSTOMER, settings
from app.models import MetaConnection, MetaInbox, Message, User
from app.routers import meta, webhook
from app.services.meta_cloud import GraphError

API = "/api/integrations/whatsapp"
HOOK = "/api/webhooks/meta"


class Coexistence(WhatsAppTest):
    mock_delivery = False
    paid_workspace = False
    def setUp(self):
        from app.rate_limits import limiter
        limiter.reset()
        super().setUp()
        self.enterContext(patch.multiple(settings, META_APP_ID="123", META_CONFIG_ID="456",
            META_WEBHOOK_VERIFY_TOKEN="verify", META_APP_SECRET="secret", META_COEXISTENCE_ENABLED=True,
            META_TOKEN_KEY=Fernet.generate_key().decode()))
        self.graph = self.enterContext(patch("app.services.meta_cloud.graph"))
        self.phone = str(uuid4().int)[:12]
        self.payload = dict(code="temporary", waba_id=self.phone, phone_number_id="1"+self.phone)
        self.device = dict(id=self.payload["phone_number_id"], display_phone_number="+"+self.phone,
                           platform_type="CLOUD_API", is_on_biz_app=True)
        self.graph.side_effect = [{"access_token": "private"}, {"data": [self.device]}, {"success": True}]

    def use_staging(self):
        self.enterContext(patch.multiple(settings, APP_ENV="staging",
            META_STAGING_WABA_ID=self.phone, META_STAGING_PHONE_ID=self.device["id"],
            META_STAGING_BUSINESS_ID=str(self.business_id)))

    def test_staging_target_and_workspace_checked_before_exchange(self):
        self.use_staging()
        for field in ["waba_id", "phone_number_id"]:
            bad = {**self.payload, field: "9999"}
            self.assertEqual(self.api("POST", API+"/meta", json=bad).status_code, 403)
        _, other = self.make_business()
        self.assertEqual(self.client.post(API+"/meta", headers=other, json=self.payload).status_code, 403)
        with patch.object(settings, "META_STAGING_PHONE_ID", ""):
            self.assertEqual(self.connect().status_code, 503)
        self.graph.assert_not_called()

    def test_staging_override_verified(self):
        self.use_staging()
        url = "https://anytimellm-staging.vercel.app/api/webhooks/meta"
        self.graph.side_effect = [{"access_token":"private"}, {"data":[self.device]}, {"data":[]},
            {"success":True}, {"data":[{"whatsapp_business_api_data":{"id":"123"}, "override_callback_uri":url}]}]
        self.assertEqual(self.connect().status_code, 200)
        self.assertEqual(self.graph.call_args_list[3].kwargs["json"],
                         {"override_callback_uri":url, "verify_token":"verify"})
        with patch.object(settings, "META_STAGING_PHONE_ID", "999"):
            self.assertEqual(self.notify().status_code, 200)
            self.assertEqual(self.asked, [])
            self.assertEqual(self.api("GET", API).json()["status"], "stopped")

    def test_staging_does_not_replace_default_or_shared_account(self):
        self.use_staging()
        self.graph.side_effect = [{"access_token":"private"}, {"data":[self.device, self.device]}]
        self.assertEqual(self.connect().status_code, 409)
        self.graph.side_effect = [{"access_token":"private"}, {"data":[self.device]},
            {"data":[{"whatsapp_business_api_data":{"id":"123"}}]}]
        self.assertEqual(self.connect().status_code, 409)
        self.assertEqual(self.graph.call_args.args[0], "GET")
        self.assertIsNone(self.db.get(MetaConnection, self.business_id))

    def test_staging_unconfirmed_override_does_not_activate(self):
        self.use_staging()
        self.graph.side_effect = [{"access_token":"private"}, {"data":[self.device]}, {"data":[]},
                                  {"success":True}, {"data":[]}]
        self.assertEqual(self.connect().status_code, 502)
        self.assertIsNone(self.db.get(MetaConnection, self.business_id))

    def connect(self):
        return self.api("POST", API+"/meta", json=self.payload)

    def notify(self, outgoing=False, valid=True):
        field = "smb_message_echoes" if outgoing else "messages"
        message = {"to" if outgoing else "from": CUSTOMER, "id": "wamid."+field+self.phone,
                   "timestamp": str(int(time.time())), "type": "text", "text": {"body": "Hi"}}
        value = {"metadata": {"phone_number_id": self.device["id"]},
                 "message_echoes" if outgoing else "messages": [message]}
        return self.post_value(value, field, valid)

    def post_value(self, value, field="messages", valid=True):
        raw = json.dumps({"object": "whatsapp_business_account", "entry": [
            {"id": self.phone, "changes": [{"field": field, "value": value}]}]}).encode()
        signature = hmac.digest(b"secret", raw, "sha256").hex() if valid else "bad"
        return self.client.post(HOOK, content=raw, headers={"X-Hub-Signature-256": "sha256="+signature})

    def test_bad_sibling_does_not_discard_valid_message(self):
        self.assertEqual(self.connect().status_code, 200)
        self.graph.side_effect = [{"messages": [{"id": "sent"+self.phone}]}]
        good = {"from": CUSTOMER, "id": "valid"+self.phone, "timestamp": str(int(time.time())),
                "type": "text", "text": {"body": "hello"}}
        value = {"metadata": {"phone_number_id": self.device["id"]},
                 "messages": [dict(good, timestamp="bad"), good, None]}
        for _ in range(2):
            self.assertEqual(self.post_value(value).status_code, 200)
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(self.transcript()[0], ("customer", "hello"))

    def test_disconnect_hides_history_even_after_relink(self):
        self.assertEqual(self.connect().status_code, 200)
        self.graph.side_effect = [{"messages": [{"id": "sent"+self.phone}]}]
        self.assertEqual(self.notify().status_code, 200)
        chat = self.chat()
        path = f"/api/businesses/{self.business_id}/chats"
        history = f"{path}/{chat.id}/history?before={chat.messages[-1].id}"
        self.assertEqual(self.api("GET", path).json()["total"], 1)
        self.assertEqual(self.api("DELETE", API).status_code, 200)
        self.assertEqual(self.api("GET", path).json()["total"], 0)
        self.assertEqual(self.api("GET", history).status_code, 404)
        self.graph.side_effect = [{"access_token": "private"}, {"data": [self.device]}, {"success": True}]
        self.assertEqual(self.connect().status_code, 200)
        self.assertEqual(self.api("GET", path).json()["total"], 0)
        self.assertEqual(self.api("GET", history).status_code, 404)

    def test_failed_delivery_pauses_once_without_resending(self):
        self.assertEqual(self.connect().status_code, 200)
        mid = "sent"+self.phone
        self.graph.side_effect = [{"messages": [{"id": mid}]}]
        self.assertEqual(self.notify().status_code, 200)
        value = {"metadata": {"phone_number_id": self.device["id"]},
                 "statuses": [{"id": mid, "status": "failed", "errors": [{"code": 131047}]}]}
        self.assertEqual(self.post_value(value, valid=False).status_code, 403)
        self.assertFalse(self.chat().is_ai_paused)
        self.assertEqual(self.post_value(value).status_code, 200)
        chat = self.chat()
        self.assertEqual(chat.ai_pause_reason, "delivery_failed")
        page = self.api("GET", f"/api/businesses/{self.business_id}/chats").json()
        self.assertTrue(page["items"][0]["messages"][-1]["delivery_failed"])
        chat.is_ai_paused = False
        chat.ai_pause_reason = None
        self.db.commit()
        self.assertEqual(self.post_value(value).status_code, 200)
        self.assertFalse(self.chat().is_ai_paused)
        self.assertEqual(self.graph.call_count, 4)

    def test_early_failure_is_rechecked_without_resending(self):
        self.assertEqual(self.connect().status_code, 200)
        mid = "early"+self.phone
        value = {"metadata": {"phone_number_id": self.device["id"]},
                 "statuses": [{"status": "failed", "id": mid}]}
        for _ in range(2):
            self.assertEqual(self.post_value(value).status_code, 200)
        self.graph.side_effect = [{"messages": [{"id": mid}]}]
        self.assertEqual(self.notify().status_code, 200)
        self.assertFalse(self.chat().is_ai_paused)
        generation = self.db.get(MetaConnection, self.business_id).generation
        pending = self.db.query(MetaInbox).filter_by(generation=generation).one()
        pending.available_at = datetime.utcnow()
        self.db.commit()
        asyncio.run(meta.recover_inbox())
        self.assertEqual(self.chat().ai_pause_reason, "delivery_failed")
        self.assertEqual(self.graph.call_count, 4)
        self.assertEqual(self.db.query(MetaInbox).filter_by(generation=generation).count(), 0)

    def test_failed_message_write_is_retried_once(self):
        self.assertEqual(self.connect().status_code, 200)
        commit = Session.commit

        def fail_message_write(session):
            if any(isinstance(row, Message) for row in session.new):
                raise IntegrityError("insert", {}, Exception("constraint failure"))
            return commit(session)

        key = f"{self.business_id}:wamid.messages{self.phone}"
        with patch.object(Session, "commit", fail_message_write):
            self.assertEqual(self.notify().status_code, 200)
        pending = self.db.get(MetaInbox, key)
        self.assertIsNotNone(pending)
        self.assertEqual(pending.attempts, 1)
        self.assertFalse(self.asked)
        pending.available_at = datetime.utcnow()
        self.db.commit()
        self.graph.side_effect = [{"messages": [{"id": "retry"+self.phone}]}]
        asyncio.run(meta.process_batch(False))
        self.db.expire_all()
        self.assertIsNone(self.db.get(MetaInbox, key))
        self.assertEqual(self.notify().status_code, 200)
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(len(self.transcript()), 2)

    def recover_now(self):
        key = f"{self.business_id}:wamid.messages{self.phone}"
        pending = self.db.get(MetaInbox, key)
        self.assertIsNotNone(pending)
        pending.available_at = datetime.utcnow()
        self.db.commit()
        asyncio.run(meta.process_batch(False))
        self.db.expire_all()
        self.assertIsNone(self.db.get(MetaInbox, key))

    def test_restart_before_agent_resumes_once(self):
        self.assertEqual(self.connect().status_code, 200)
        checkpoint = webhook.checkpoint

        def stop(db, event, stage):
            if stage == "working":
                raise RuntimeError("restart")
            checkpoint(db, event, stage)

        with patch.object(webhook, "checkpoint", stop):
            self.notify()
        self.assertEqual(self.transcript(), [("customer", "Hi")])
        self.graph.side_effect = [{"messages": [{"id": "recovered"+self.phone}]}]
        self.recover_now()
        self.notify()
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(len(self.transcript()), 2)
        self.assertFalse(self.chat().is_ai_paused)

    def test_reclaimed_worker_cannot_send_or_delete_new_claim(self):
        self.assertEqual(self.connect().status_code, 200)
        key = f"{self.business_id}:wamid.messages{self.phone}"

        def reclaim(state):
            row = self.db.get(MetaInbox, key)
            row.attempts += 1
            self.db.commit()
            return self.answer(state)

        self.ai.invoke.side_effect = reclaim
        self.notify()
        self.assertEqual(self.graph.call_count, 3)
        self.assertEqual(self.db.get(MetaInbox, key).attempts, 2)
        self.recover_now()
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(self.graph.call_count, 3)
        self.assertEqual(self.chat().ai_pause_reason, "reply_unconfirmed")

    def test_restart_after_send_never_replays_agent(self):
        self.assertEqual(self.connect().status_code, 200)
        self.graph.side_effect = [{"messages": [{"id": "uncertain"+self.phone}]}]
        with patch.object(webhook, "add_agent_message", side_effect=RuntimeError("write failed")), \
                patch.object(webhook, "needs_review", side_effect=RuntimeError("db offline")):
            self.notify()
        self.assertEqual(self.graph.call_count, 4)
        self.recover_now()
        self.notify()
        self.assertEqual(self.graph.call_count, 4)
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(self.chat().ai_pause_reason, "reply_unconfirmed")

    def test_restart_after_saved_reply_does_not_pause(self):
        self.assertEqual(self.connect().status_code, 200)
        self.graph.side_effect = [{"messages": [{"id": "confirmed"+self.phone}]}]
        with patch.object(webhook, "send_alerts", side_effect=RuntimeError("restart")):
            self.notify()
        self.recover_now()
        self.assertFalse(self.chat().is_ai_paused)
        self.assertEqual(len(self.transcript()), 2)
        self.assertEqual(self.graph.call_count, 4)

    def test_parallel_customers_and_per_chat_order(self):
        from threading import Barrier
        from datetime import timedelta
        from tests.support import engine
        if engine.dialect.name != "postgresql" or settings.WHATSAPP_WORKERS < 2:
            self.skipTest("Requires PostgreSQL worker concurrency")
        self.assertEqual(self.connect().status_code, 200)
        link = self.db.get(MetaConnection, self.business_id)
        now = datetime.utcnow()
        for index, (contact, text) in enumerate([(CUSTOMER, "first"), (CUSTOMER, "second"),
                                                 ("919811111112", "other")]):
            event = webhook.WhatsAppEvent(business_id=self.business_id, contact=contact,
                    direction="incoming", sent_at=int(time.time()), text=text, message_id=text)
            self.db.add(MetaInbox(id=webhook.external_id(event), generation=link.generation,
                outgoing=False, created_at=now+timedelta(milliseconds=index), payload=event.model_dump(mode="json")))
        self.db.commit()
        overlap = Barrier(2, timeout=8)

        def answer(state):
            text = state["messages"][-1].content
            if text != "second":
                overlap.wait()
            return self.answer(state)

        self.ai.invoke.side_effect = answer
        self.graph.side_effect = [{"messages": [{"id": str(uuid4())}]} for _ in range(3)]
        asyncio.run(meta.dispatch({False}))
        self.assertEqual(len(self.asked), 3)
        self.assertEqual(self.asked[-1][0], "first")
        self.assertEqual(self.asked[-1][-1], "second")
        self.assertEqual([s for s, _ in self.transcript()], ["customer", "agent", "customer", "agent"])

    def test_delivery(self):
        self.assertEqual(self.client.get(HOOK+"?hub.mode=subscribe&hub.verify_token=verify&hub.challenge=42").text,"42")
        result = self.connect()
        self.assertEqual(result.status_code, 200, result.text)
        self.assertNotIn("private", result.text)
        self.assertNotEqual(self.db.get(MetaConnection, self.business_id).encrypted_token, "private")
        self.graph.side_effect = [{"messages": [{"id": "reply"+self.phone}]}]
        self.assertEqual(self.notify(valid=False).status_code, 403)
        self.assertFalse(self.asked)
        self.assertEqual(self.notify().status_code, 200)
        self.notify()
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(len(self.transcript()), 2)
        self.assertEqual(self.graph.call_count, 4)
        self.notify(outgoing=True)
        self.assertTrue(self.chat().is_ai_paused)
        self.assertEqual(self.api("DELETE", API).status_code, 200)
        self.db.expire_all()
        self.assertIsNone(self.db.get(MetaConnection, self.business_id))

    def test_owner_only(self):
        self.db.query(User).filter_by(business_id=self.business_id).update({"role":"member"})
        self.db.commit()
        self.assertEqual(self.connect().status_code, 403)
        self.graph.assert_not_called()

    def test_stale_staging_worker_does_not_acknowledge_message(self):
        self.assertEqual(self.connect().status_code, 200)
        self.use_staging()
        with patch.object(settings, "META_STAGING_BUSINESS_ID", str(uuid4())):
            self.assertEqual(self.notify().status_code, 503)
            self.assertFalse(self.asked)
        self.graph.side_effect = [{"messages": [{"id": "reply"+self.phone}]}]
        self.assertEqual(self.notify().status_code, 200)
        self.assertEqual(len(self.asked), 1)

    def test_wrong_number(self):
        self.payload["phone_number_id"] = "42"
        self.assertEqual(self.connect().status_code, 403)

    def test_non_coexistence(self):
        self.device["is_on_biz_app"] = False
        self.assertEqual(self.connect().status_code, 409)

    def test_subscription_failure(self):
        self.graph.side_effect = [{"access_token":"abc"}, {"data":[self.device]}, GraphError(190)]
        self.assertEqual(self.connect().status_code, 502)
        self.assertIsNone(self.db.get(MetaConnection, self.business_id))

    def test_phone_reply_during_ai(self):
        self.assertEqual(self.connect().status_code, 200)
        def takeover(state):
            self.notify(outgoing=True)
            return self.answer(state)
        self.ai.invoke.side_effect = takeover
        self.notify()
        self.assertTrue(self.chat().is_ai_paused)
        self.assertEqual(self.graph.call_count, 3)

    def test_number_exclusive_between_workspaces(self):
        self.assertEqual(self.connect().status_code, 200)
        _, self.login = self.make_business()
        self.graph.side_effect = [{"access_token":"other"}, {"data":[self.device]}]
        self.assertEqual(self.connect().status_code, 409)

    def test_disabled(self):
        with patch.object(settings, "META_COEXISTENCE_ENABLED", False):
            self.assertEqual(self.api("GET", API+"/meta/config").json(), {"enabled":False})
            self.assertEqual(self.connect().status_code, 503)
            self.assertEqual(self.notify().status_code, 503)
        self.graph.assert_not_called()

    def test_unlinked_workspace_cannot_send(self):
        import asyncio
        from app.services.whatsapp import send_whatsapp_message, WhatsAppError
        self.assertEqual(self.api("GET", API).json(), {"status": "unlinked"})
        with self.assertRaises(WhatsAppError):
            asyncio.run(send_whatsapp_message(self.business_id, CUSTOMER, "Hello"))
        self.graph.assert_not_called()


class TestSender(WhatsAppTest):
    def test_provisioning_is_staging_only(self):
        from staging_number import provision
        from fastapi import HTTPException
        with patch.object(settings, "APP_ENV", "production"), self.assertRaises(HTTPException):
            asyncio.run(provision("example"))

    def test_cloud_test_sender(self):
        from staging_number import provision
        from app.services.meta_cloud import STAGING_CALLBACK
        from fastapi import HTTPException
        device = dict(id="456", display_phone_number="+1 555 123 4567", platform_type="CLOUD_API", is_on_biz_app=False)
        with patch.multiple(settings, APP_ENV="staging", META_STAGING_BUSINESS_ID=str(self.business_id),
                            META_STAGING_WABA_ID="123", META_STAGING_PHONE_ID="456", META_APP_ID="234",
                            META_CONFIG_ID="123", META_APP_SECRET="test", META_WEBHOOK_VERIFY_TOKEN="verify",
                            META_TOKEN_KEY=Fernet.generate_key().decode(), META_COEXISTENCE_ENABLED=True), \
                patch("app.services.meta_cloud.graph") as graph:
            graph.side_effect = [{"data":[dict(device, id="999")]}, {"data":[device]},
                {"data":[]}, {"success":True}, {"data":[{"whatsapp_business_api_data":{"id":"234"},
                                                        "override_callback_uri":STAGING_CALLBACK}]}]
            with self.assertRaises(HTTPException):
                asyncio.run(provision("example"))
            asyncio.run(provision("example"))
            link = self.db.get(MetaConnection, self.business_id)
            self.assertTrue(link.active)
            self.assertNotEqual(link.encrypted_token, "example")
