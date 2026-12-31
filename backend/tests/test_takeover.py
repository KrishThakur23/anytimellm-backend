from unittest.mock import Mock, patch

from tests.support import WhatsAppTest, settings, SessionLocal
from app.models import Conversation
from app.services.agent.graph import FallbackLLM, ModelUnavailable
from app.services.whatsapp import WhatsAppError
from langchain_core.messages import AIMessage


class Handoff(WhatsAppTest):
    def test_pause_precedes_manual_delivery(self):
        self.event("Hi")
        cid = self.chat().id
        self.db.close()

        async def sending(business, phone, text):
            with SessionLocal() as db:
                self.assertTrue(db.get(Conversation, cid).is_ai_paused)
            raise WhatsAppError(502, "Check WhatsApp", "unconfirmed")

        with patch("app.routers.auth.send_whatsapp_message", sending):
            res = self.api("POST", f"/api/businesses/{self.business_id}/chats/{cid}/messages",
                           json={"content": "Just a moment"})
        self.assertEqual(res.status_code, 502)
        self.assertEqual(self.chat().ai_pause_reason, "reply_unconfirmed")
        self.event("Still waiting")
        self.assertEqual(len(self.asked), 1)

    def test_manual_pause_overrides_phone_expiry(self):
        self.link_inbox()
        self.event("Hi")
        self.event("Hello", direction="outgoing", ago=7200)
        path = f"/api/businesses/{self.business_id}/chats/{self.chat().id}"
        res = self.api("PATCH", path, json={"is_ai_paused": True})
        self.assertEqual(res.json()["ai_pause_reason"], "human_takeover")
        self.event("Checking back")
        self.assertEqual(len(self.asked), 1)

    def test_no_fake_replies_and_fallback_on_blank(self):
        with patch.multiple(settings, GEMINI_API_KEY="", OPENAI_API_KEY=""):
            llm = FallbackLLM([])
        with self.assertRaises(ModelUnavailable):
            llm.invoke([])
        clients = [Mock(), Mock(), Mock()]
        clients[0].invoke.side_effect = TimeoutError()
        clients[1].invoke.return_value = AIMessage(content=" ")
        clients[2].invoke.return_value = AIMessage(content="Available")
        llm.models_config = [dict(model_id=str(i), client=c) for i, c in enumerate(clients)]
        self.assertEqual(llm.invoke([]).content, "Available")
        for client in clients:
            client.invoke.assert_called_once()

    def test_lazy_client_reuse_keeps_tool_bindings_separate(self):
        from app.services.agent.graph import _model_client
        _model_client.cache_clear()
        self.addCleanup(_model_client.cache_clear)
        with patch.multiple(settings, GEMINI_API_KEY="demo", OPENAI_API_KEY=""), \
                patch("app.services.agent.graph.ChatGoogleGenerativeAI") as create:
            bound = create.return_value.bind_tools
            bound.return_value.invoke.return_value = AIMessage(content="Hello")
            FallbackLLM(["first"]).invoke([])
            FallbackLLM(["second"]).invoke([])
            self.assertEqual(create.call_count, 1)
            self.assertEqual([call.args[0] for call in bound.call_args_list], [["first"], ["second"]])
            bound.return_value.invoke.side_effect = [TimeoutError(), AIMessage(content="OK")]
            self.assertEqual(FallbackLLM([]).invoke([]).content, "OK")
            self.assertEqual(create.call_count, 2)
