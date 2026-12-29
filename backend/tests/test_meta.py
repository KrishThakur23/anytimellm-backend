import asyncio
import hmac
from datetime import datetime
import json
import time
from unittest.mock import patch
from uuid import uuid4

from cryptography.fernet import Fernet

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tests.support import WhatsAppTest, CUSTOMER, settings
from app.models import MetaConnection, MetaInbox, Message, User
from app.routers import meta
from app.services.meta_cloud import GraphError

API = "/api/integrations/whatsapp"
HOOK = "/api/webhooks/meta"


class Coexistence(WhatsAppTest):
    mock_delivery = False
    def setUp(self):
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

    def connect(self):
        return self.api("POST", API+"/meta", json=self.payload)

    def notify(self, outgoing=False, valid=True):
        field = "smb_message_echoes" if outgoing else "messages"
        message = {"to" if outgoing else "from": CUSTOMER, "id": "wamid."+field+self.phone,
                   "timestamp": str(int(time.time())), "type": "text", "text": {"body": "Hi"}}
        value = {"metadata": {"phone_number_id": self.device["id"]},
                 "message_echoes" if outgoing else "messages": [message]}
        raw = json.dumps({"object": "whatsapp_business_account", "entry": [
            {"id": self.phone, "changes": [{"field": field, "value": value}]}]}).encode()
        signature = hmac.digest(b"secret", raw, "sha256").hex() if valid else "bad"
        return self.client.post(HOOK, content=raw, headers={"X-Hub-Signature-256": "sha256="+signature})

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
