"""Shared test setup: a throwaway database, and a stand-in for the WhatsApp gateway."""
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import unquote
from uuid import uuid4

# Must come before the app is imported, so tests never touch the database in .env.
# TEST_DATABASE_URL runs them on Postgres instead. Use an empty database.
_tmp = tempfile.TemporaryDirectory()
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{_tmp.name}/test.db"
os.environ["JWT_SECRET_KEY"] = "test-secret-that-is-long-enough-for-hs256"
os.environ["META_COEXISTENCE_ENABLED"] = "false"

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from app.config import settings
from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import Business, Conversation, Customer, Message, User
from app.services.security import create_access_token

TOKEN = "gateway-token-for-tests-0123456789"
CUSTOMER = "919811111111"
HOUR = 3600
LINKED = {"status": "linked", "reason": None, "qr": None, "phone": "919800000001", "name": "Shop"}


class FakeGateway(ThreadingHTTPServer):
    """Records what the backend asks for and answers with `replies[path ending]`, or success."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.reset()
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def reset(self):
        self.calls = []
        self.session = LINKED
        self.failure = None

    @property
    def sent(self):
        return [body for method, path, body in self.calls if path.endswith("/messages")]

    @property
    def files(self):
        return [body for method, path, body in self.calls if path.endswith("/documents")]


class Handler(BaseHTTPRequestHandler):
    def handle_one(self):
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length)
        if self.path.endswith("/documents"):
            body = {
                "to": self.headers["x-to"], "name": unquote(self.headers["x-file-name"]),
                "type": self.headers["content-type"], "content": body
            }
        else:
            body = json.loads(body) if body else None
        gateway = self.server
        gateway.calls.append((self.command, self.path, body))
        if self.headers.get("authorization") != f"Bearer {TOKEN}":
            status, reply = 401, {"code": "unauthorized", "message": "Missing or wrong gateway token."}
        elif gateway.failure:
            status, reply = gateway.failure[0], {"code": (*gateway.failure, "x")[2], "message": gateway.failure[1]}
        elif self.path.endswith(("/messages", "/documents")):
            # WhatsApp has this Brazilian number on file without its extra 9.
            contact = {"5511987654321": "551187654321"}.get(body["to"], body["to"])
            status, reply = 200, {"id": f"SENT{len(gateway.calls)}", "contact": contact}
        else:
            status, reply = 200, gateway.session
        data = json.dumps(reply).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_DELETE = handle_one

    def log_message(self, *args):
        pass


class WhatsAppTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(engine)
        cls.gateway = FakeGateway()
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        cls.gateway.shutdown()
        cls.gateway.server_close()
        engine.dispose()

    def setUp(self):
        self.gateway.reset()
        settings.WHATSAPP_GATEWAY_TOKEN = TOKEN
        settings.WHATSAPP_GATEWAY_URL = f"http://127.0.0.1:{self.gateway.server_port}"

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

    def make_business(self):
        business = Business(name="Shop", api_settings={})
        self.db.add(business)
        self.db.flush()
        user = User(business_id=business.id, email=f"{uuid4()}@example.com", hashed_password="x")
        self.db.add(user)
        self.db.commit()
        token = create_access_token({"user_id": str(user.id), "business_id": str(business.id), "email": user.email})
        return business.id, {"Authorization": f"Bearer {token}"}

    def event(self, text="Hi", token=TOKEN, ago=0, **fields):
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
        return self.client.post(
            "/api/webhooks/whatsapp/events", json=body, headers={"Authorization": f"Bearer {token}"}
        )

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
