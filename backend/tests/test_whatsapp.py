"""
WhatsApp linking, incoming messages and replies, with a stand-in for the gateway and for the AI.

Run from backend/ with: python -m unittest tests.test_whatsapp
"""
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.support import CUSTOMER, HOUR, LINKED, TOKEN, WhatsAppTest

from slowapi.middleware import _should_exempt

from app.config import settings
from app.main import app, limiter
from app.models import Conversation, Customer, Message, Order
from app.routers.webhook import receive_whatsapp_event
from app.services.pubsub import chat_pubsub


class IncomingMessages(WhatsAppTest):
    def test_customer_gets_an_answer_with_the_chat_as_context(self):
        self.assertEqual(self.event("Are you open?").status_code, 200)
        self.assertEqual(self.event("Until when?").status_code, 200)
        self.assertEqual(self.asked, [["Are you open?"], ["Are you open?", "Answer 1", "Until when?"]])
        self.assertEqual([m["to"] for m in self.gateway.sent], [CUSTOMER, CUSTOMER])
        self.assertEqual([m["text"] for m in self.gateway.sent], ["Answer 1", "Answer 2"])
        self.assertEqual(self.gateway.calls[0][1], f"/sessions/{self.business_id}/messages")
        self.assertEqual(self.transcript(), [
            ("customer", "Are you open?"), ("agent", "Answer 1"), ("customer", "Until when?"), ("agent", "Answer 2")
        ])
        self.assertEqual(self.chat().customer.name, "Priya")

    def test_only_the_gateway_can_post_messages(self):
        self.assertEqual(self.event(token="wrong").status_code, 401)
        self.assertEqual(self.event(token="").status_code, 401)
        settings.WHATSAPP_GATEWAY_TOKEN = ""
        self.assertEqual(self.event(token="").status_code, 503)
        self.assertEqual(self.transcript(), [])

    def test_a_redelivered_message_is_answered_once(self):
        self.event("Hi", message_id="SAME")
        self.assertEqual(self.event("Hi", message_id="SAME").json(), {"status": "duplicate"})
        self.assertEqual(len(self.gateway.sent), 1)

        # Two businesses writing to each other both see the same WhatsApp ID.
        self.business_id, _ = self.make_business()
        self.assertEqual(self.event("Hi", message_id="SAME").json(), {"status": "ok"})

    def test_media_and_stale_messages_are_saved_for_a_person(self):
        self.event("[Voice message]", typed=False)
        self.event("Are you there?", ago=2 * HOUR)
        self.assertEqual(len(self.transcript()), 2)
        self.assertEqual(self.asked, [])

    def test_a_taken_over_chat_stays_quiet_but_updates_the_dashboard(self):
        self.event("Hi")
        chat = self.chat()
        chat.is_ai_paused, chat.ai_pause_reason = True, "human_takeover"
        self.db.commit()
        with patch.object(chat_pubsub, "publish") as publish:
            self.event("Hello?")
        publish.assert_called_once_with(str(self.business_id), "refresh")
        self.assertEqual(self.transcript()[-1], ("customer", "Hello?"))
        self.assertEqual(len(self.asked), 1)

    def test_takeover_while_the_ai_is_thinking_wins(self):
        def take_over_first(state):
            self.event("I'll handle this one", direction="outgoing")
            return self.answer(state)

        self.ai.invoke.side_effect = take_over_first
        self.event("Hi")
        self.assertEqual(self.gateway.sent, [])
        self.assertEqual(self.transcript(), [("customer", "Hi"), ("agent", "I'll handle this one")])

    def test_phone_reply_pauses_the_ai_for_an_hour(self):
        self.event("Hi", ago=3 * HOUR)
        self.event("Sure, come by at 5", direction="outgoing", ago=HOUR // 2)
        self.assertEqual(self.chat().ai_pause_reason, "phone_reply")
        self.event("Thanks!")
        self.assertEqual(self.asked, [])

        self.event("Delayed older reply", direction="outgoing", ago=HOUR + 60)
        self.event("Still talking?")
        self.assertEqual(self.asked, [])
        self.assertTrue(self.chat().is_ai_paused)

    def test_expired_phone_pause_resumes_on_customer_message(self):
        self.event("Hi", ago=3 * HOUR)
        self.event("See you", direction="outgoing", ago=HOUR + 60)
        self.event("What's the address?")
        self.assertEqual(len(self.asked), 1)
        self.assertFalse(self.chat().is_ai_paused)

    def test_phone_reply_does_not_shorten_a_dashboard_takeover(self):
        self.event("Hi")
        chat = self.chat()
        chat.is_ai_paused, chat.ai_pause_reason = True, "human_takeover"
        self.db.commit()
        self.event("On my way", direction="outgoing", ago=2 * HOUR)
        self.event("Great")
        self.assertEqual(self.chat().ai_pause_reason, "human_takeover")
        self.assertEqual(len(self.asked), 1)

    def test_chats_the_owner_starts_on_the_phone_stay_private_and_unanswered(self):
        self.event("Can you deliver flour?", direction="outgoing")
        self.assertIsNone(self.chat())
        self.event("Yes, tomorrow", owner_wrote_at=int(time.time()) - 60)
        self.assertEqual(self.asked, [])
        self.assertEqual(self.chat().ai_pause_reason, "phone_reply")

        self.event("Are you open?", contact="919822222222", owner_wrote_at=int(time.time()) - 2 * HOUR)
        self.assertEqual(len(self.asked), 1, "an old exchange no longer counts")

    def test_resume_button_beats_an_earlier_phone_reply(self):
        self.event("Hi")
        self.event("Hello from my phone", direction="outgoing")
        path = f"/api/businesses/{self.business_id}/chats/{self.chat().id}"
        self.assertEqual(self.api("PATCH", path, json={"is_ai_paused": False}).status_code, 200)
        self.event("Are you open?", owner_wrote_at=int(time.time()) - 60)
        self.assertEqual(len(self.asked), 2)

    def test_two_bots_cannot_talk_forever(self):
        for _ in range(25):
            self.event("Thank you for contacting us!")
        self.assertEqual(len(self.gateway.sent), 20)
        self.assertEqual(self.chat().ai_pause_reason, "possible_bot_loop")
        self.assertEqual(sum(sender == "customer" for sender, _ in self.transcript()), 25)

    def test_ai_failure_keeps_the_message_and_is_not_retried(self):
        self.ai.invoke.side_effect = RuntimeError("model overloaded")
        self.assertEqual(self.event("Hi").status_code, 200)
        self.assertEqual(self.transcript(), [("customer", "Hi")])

    def test_an_undelivered_answer_is_marked(self):
        self.gateway.failure = (409, "WhatsApp isn't connected, so the message wasn't sent.")
        self.assertEqual(self.event("Hi").status_code, 200)
        self.assertEqual(self.transcript()[-1], ("agent", "[Delivery not confirmed] Answer 1"))

    def test_messages_from_an_outage_keep_their_real_time(self):
        self.event("From the phone", direction="incoming", ago=2 * HOUR)
        self.event("Live")
        sent = [m.created_at for m in self.db.query(Message).join(Conversation).filter(
            Conversation.business_id == self.business_id, Message.sender == "customer").order_by(Message.created_at)]
        self.assertAlmostEqual((sent[1] - sent[0]).total_seconds(), 2 * HOUR, delta=5)

    def test_unknown_business_is_rejected(self):
        self.assertEqual(self.event(business_id=str(uuid4())).status_code, 404)

    def test_busy_days_are_not_rate_limited(self):
        self.assertTrue(_should_exempt(limiter, receive_whatsapp_event))


class Linking(WhatsAppTest):
    PATH = "/api/integrations/whatsapp"

    def test_each_login_controls_its_own_workspace(self):
        self.assertEqual(self.client.get(self.PATH).status_code, 401)
        self.gateway.session = {**LINKED, "status": "scan", "qr": "data:image/png;base64,AA", "phone": None, "name": None}
        response = self.api("POST", f"{self.PATH}/connect")
        self.assertEqual(response.json()["qr"], "data:image/png;base64,AA")
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.gateway.session = LINKED
        self.assertEqual(self.api("GET", self.PATH).json(), LINKED)
        self.assertEqual(self.api("DELETE", self.PATH).status_code, 200)
        session = f"/sessions/{self.business_id}"
        self.assertEqual(
            [(method, path) for method, path, _ in self.gateway.calls],
            [("POST", f"{session}/connect"), ("GET", session), ("DELETE", session)]
        )

    def test_gateway_problems_are_explained_and_never_look_like_a_logout(self):
        settings.WHATSAPP_GATEWAY_TOKEN = "does-not-match"
        self.assertEqual(self.api("GET", self.PATH).status_code, 503)
        settings.WHATSAPP_GATEWAY_TOKEN = ""
        self.assertIn("isn't set up", self.api("GET", self.PATH).json()["detail"])
        settings.WHATSAPP_GATEWAY_TOKEN = TOKEN
        settings.WHATSAPP_GATEWAY_URL = "http://127.0.0.1:9"
        response = self.api("GET", self.PATH)
        self.assertEqual(response.status_code, 503)
        self.assertIn("offline", response.json()["detail"])

    def test_only_supported_meta_routes_remain(self):
        paths = app.openapi()["paths"]
        self.assertEqual({p for p in paths if "meta" in p}, {
            "/api/webhooks/meta", self.PATH + "/meta", self.PATH + "/meta/config"
        })
        self.assertEqual([p for p in paths if "instagram" in p or p.endswith("/incoming")], [])


class OutgoingMessages(WhatsAppTest):
    def chats(self, path=""):
        return f"/api/businesses/{self.business_id}/chats{path}"

    def test_dashboard_reply_is_sent_and_pauses_the_ai(self):
        self.event("Hi")
        response = self.api("POST", self.chats(f"/{self.chat().id}/messages"), json={"content": "Hello!"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["content"], "Hello!")
        self.assertEqual(self.gateway.sent[-1], {"to": CUSTOMER, "text": "Hello!", "verify": False})
        self.assertEqual(self.chat().ai_pause_reason, "human_takeover")

    def test_a_reply_that_fails_is_not_shown_as_sent(self):
        self.event("Hi")
        for code, expected in [(409, 409), (504, 503), (502, 503)]:
            self.gateway.failure = (code, "The reason")
            response = self.api("POST", self.chats(f"/{self.chat().id}/messages"), json={"content": "Hello!"})
            self.assertEqual((response.status_code, response.json()["detail"]), (expected, "The reason"))
        self.assertNotIn(("agent", "Hello!"), self.transcript())
        self.assertFalse(self.chat().is_ai_paused)

    def test_new_chat_uses_the_number_whatsapp_has_on_file(self):
        body = {"phone_number": "+55 (11) 98765-4321", "customer_name": "Ana", "message": "Oi"}
        response = self.api("POST", self.chats("/initiate"), json=body)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.gateway.sent, [{"to": "5511987654321", "text": "Oi", "verify": True}])
        self.assertEqual(response.json()["customer_phone"], "551187654321")
        self.assertEqual(response.json()["ai_pause_reason"], "human_initiated")

        self.event("Oi!", contact="551187654321")
        self.assertEqual(self.transcript("551187654321"), [("agent", "Oi"), ("customer", "Oi!")])

    def test_new_chat_with_a_bad_number_leaves_nothing_behind(self):
        body = {"phone_number": "call me", "customer_name": "Ana", "message": "Hi"}
        self.assertEqual(self.api("POST", self.chats("/initiate"), json=body).status_code, 400)
        self.gateway.failure = (404, "That number isn't on WhatsApp.")
        response = self.api("POST", self.chats("/initiate"), json={**body, "phone_number": "15550199"})
        self.assertEqual(response.json()["detail"], "That number isn't on WhatsApp.")
        self.assertEqual(self.api("GET", self.chats()).json()["total"], 0)

    def make_order(self, channel, phone=CUSTOMER):
        customer = Customer(business_id=self.business_id, phone_number=phone, name="Priya")
        self.db.add(customer)
        self.db.flush()
        self.db.add(Conversation(business_id=self.business_id, customer_id=customer.id, channel=channel))
        order = Order(business_id=self.business_id, customer_id=customer.id, details={})
        self.db.add(order)
        self.db.commit()
        return f"/api/businesses/{self.business_id}/orders/{order.id}"

    def test_confirming_an_order_tells_the_customer(self):
        path = self.make_order("whatsapp")
        response = self.api("PATCH", path, json={"status": "confirmed"})
        self.assertIsNone(response.json()["notification_error"])
        self.assertIn("has been confirmed", self.gateway.sent[0]["text"])
        self.assertEqual(self.transcript()[0][0], "agent")
        self.api("PATCH", path, json={"status": "confirmed"})
        self.assertEqual(len(self.gateway.sent), 1, "nothing changed, so nothing is sent")

    def test_an_order_is_updated_even_if_the_customer_cannot_be_told(self):
        path = self.make_order("whatsapp")
        self.gateway.failure = (409, "WhatsApp isn't connected, so the message wasn't sent.")
        body = self.api("PATCH", path, json={"status": "cancelled"}).json()
        self.assertEqual(body["status"], "cancelled")
        self.assertIn("isn't connected", body["notification_error"])
        self.assertEqual(self.transcript(), [])

    def test_numbers_typed_in_web_chat_are_checked_first(self):
        self.api("PATCH", self.make_order("web", "+91 98111-11111"), json={"status": "confirmed"})
        self.assertEqual(self.gateway.sent[0]["to"], CUSTOMER)
        self.assertTrue(self.gateway.sent[0]["verify"])

    def test_people_without_a_whatsapp_number_are_not_messaged(self):
        # An Instagram ID is all digits too, so it must never be mistaken for a phone number.
        for channel, contact in [("instagram", "178414000000000"), ("web", "WebUser-1234")]:
            body = self.api("PATCH", self.make_order(channel, contact), json={"status": "confirmed"}).json()
            self.assertEqual(body["status"], "confirmed")
            self.assertTrue(body["notification_error"])
        self.assertEqual(self.gateway.sent, [])


if __name__ == "__main__":
    unittest.main()


class TestAudience(WhatsAppTest):
    path = "/api/integrations/whatsapp/audience"

    def test_private_messages_and_echoes_are_ignored(self):
        result = self.api("PUT", self.path, json={"mode":"test","tester":"+"+CUSTOMER})
        self.assertEqual(result.status_code, 200, result.text)
        for contact in ("919812345678", "123456789@lid"):
            for direction in ("incoming", "outgoing"):
                self.assertEqual(self.event(contact=contact, direction=direction).json()["status"], "ignored")
            self.assertIsNone(self.chat(contact))
        self.assertEqual(self.asked, [])
        self.assertEqual(self.gateway.sent, [])
        self.event()
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(self.gateway.sent[0]["to"], CUSTOMER)
        self.assertEqual(self.api("PUT",self.path,json={"mode":"live"}).status_code,422)
        self.assertEqual(self.api("GET",self.path).json()["mode"],"test")
        self.api("PUT",self.path,json={"mode":"live","confirm_live":True})
        self.assertEqual(self.event(contact="919812345678",ago=60).json()["status"],"ignored")

    def test_manual_sends_and_files(self):
        import asyncio
        from app.services import whatsapp
        self.api("PUT", self.path, json={"mode":"test","tester":"+"+CUSTOMER})
        for send in [whatsapp.send_whatsapp_message(self.business_id,"919812345678","Hello"),
                     whatsapp.send_whatsapp_document(self.business_id,"919812345678","sample.pdf","application/pdf",b"test")]:
            with self.assertRaises(whatsapp.WhatsAppError) as error:
                asyncio.run(send)
            self.assertEqual(error.exception.status_code,403)
        self.assertFalse(self.gateway.calls)

    def test_owner_and_validation(self):
        from app.models import User
        for invalid in ("123", "+123@lid", "", None):
            self.assertEqual(self.api("PUT",self.path,json={"mode":"test","tester":invalid}).status_code,422)
        self.db.query(User).filter_by(business_id=self.business_id).update({"role":"member"})
        self.db.commit()
        self.assertEqual(self.api("PUT",self.path,json={"mode":"test","tester":"+"+CUSTOMER}).status_code,403)
