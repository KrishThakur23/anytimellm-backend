"""Isolated database and Cloud API delivery doubles."""
import asyncio
import httpx
import os
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

# Must come before the app is imported, so tests never touch the database in .env.
# TEST_DATABASE_URL runs them on Postgres instead. Use an empty database.
_tmp = tempfile.TemporaryDirectory()
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{_tmp.name}/test.db"
os.environ["JWT_SECRET_KEY"] = "test-secret-that-is-long-enough-for-hs256"
os.environ["PAYU_ENABLED"] = "false"
os.environ["META_COEXISTENCE_ENABLED"] = "false"

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from app.config import settings
from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import Business, Conversation, Customer, Message, User
from app.services.security import create_access_token

from fastapi import BackgroundTasks, HTTPException
from app.routers.webhook import WhatsAppEvent, process_event
from app.services.whatsapp import WhatsAppError

CUSTOMER = "919811111111"
HOUR = 3600


class Outbox:
    failure = None

    def __init__(self):
        self.calls, self.sent, self.files = [], [], []

    async def send(self, business_id, to, text=None, alert=False, document=None):
        if document:
            name, mime, content = document
            self.files.append(dict(to=to, name=name, type=mime, content=content))
            self.calls.append("documents")
        else:
            self.sent.append(dict(to=to, text=text, alert=alert))
            self.calls.append("messages")
        if self.failure:
            status, detail, *reason = self.failure
            raise WhatsAppError(503 if status >= 500 else status, detail, *reason)
        return {"id": f"SENT{len(self.calls)}", "contact": to}


class WhatsAppTest(unittest.TestCase):
    mock_delivery = True
    paid_workspace = True
    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(engine)
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        engine.dispose()

    def setUp(self):
        self.outbox = Outbox()
        if self.mock_delivery:
            for module in ("app.routers.auth", "app.routers.webhook", "app.services.conversations"):
                self.enterContext(patch(module + ".send_whatsapp_message", self.outbox.send))
            async def notify(business_id, to, text):
                return await self.outbox.send(business_id, to, text=text, alert=True)
            self.enterContext(patch("app.services.leads.send_whatsapp_message", notify))
            async def deliver(business_id, to, name, mime, content):
                return await self.outbox.send(business_id, to, document=(name, mime, content))
            self.enterContext(patch("app.routers.webhook.send_whatsapp_document", deliver))
        self.db = SessionLocal()
        self.addCleanup(self.db.close)
        self.business_id, self.login = self.make_business()

        self.asked = []
        ai = patch("app.routers.webhook.agent_graph")
        self.ai = ai.start()
        self.addCleanup(ai.stop)
        self.ai.invoke.side_effect = self.answer

    def answer(self, state):
        self.asked.append([m.content for m in state["messages"]])
        return {"messages": [AIMessage(content=f"Answer {len(self.asked)}")]}

    def activate_plan(self, business_id):
        from datetime import datetime, timedelta, timezone
        from app.models import Subscription
        now = datetime.now(timezone.utc)
        self.db.add(Subscription(business_id=business_id, status="active",
                                 subscription_start_date=now, subscription_end_date=now+timedelta(days=30)))
        self.db.commit()

    def link_inbox(self):
        from app.models import MetaConnection
        ident = str(self.business_id.int)[:14]
        self.db.add(MetaConnection(business_id=self.business_id, waba=ident, phone_id=ident,
                                   phone=ident, encrypted_token="stub", active=True))
        self.db.commit()

    def make_business(self):
        business = Business(name="Shop", api_settings={})
        self.db.add(business)
        self.db.flush()
        user = User(business_id=business.id, email=f"{uuid4()}@example.com", hashed_password="x")
        self.db.add(user)
        self.db.commit()
        if self.paid_workspace:
            self.activate_plan(business.id)
        token = create_access_token({"user_id": str(user.id), "business_id": str(business.id), "email": user.email})
        return business.id, {"Authorization": f"Bearer {token}"}

    def event(self, text="Hi", ago=0, **fields):
        body = {
            "business_id": str(self.business_id),
            "message_id": uuid4().hex,
            "direction": "incoming",
            "contact": CUSTOMER,
            "contact_name": "Priya",
            "text": text,
            "typed": True,
            "sent_at": int(time.time()) - ago,
            **fields
        }
        async def handle():
            with SessionLocal() as db:
                tasks = BackgroundTasks()
                try:
                    result = await process_event(WhatsAppEvent(**body), tasks, db)
                    await tasks()
                    return httpx.Response(200, json=result)
                except HTTPException as exc:
                    return httpx.Response(exc.status_code, json={"detail": exc.detail})
        return asyncio.run(handle())

    def chat(self, contact=CUSTOMER):
        self.db.expire_all()
        return (
            self.db.query(Conversation).join(Customer)
            .filter(Conversation.business_id == self.business_id, Customer.phone_number == contact)
            .first()
        )

    def transcript(self, contact=CUSTOMER):
        messages = (
            self.db.query(Message).join(Conversation).join(Customer)
            .filter(Conversation.business_id == self.business_id, Customer.phone_number == contact)
            .order_by(Message.created_at)
        )
        return [(m.sender, m.content) for m in messages]

    def api(self, method, path, **kwargs):
        return self.client.request(method, path, headers=self.login, **kwargs)
