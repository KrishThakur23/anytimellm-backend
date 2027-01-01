import base64
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import UUID

from tests.test_features import FeatureTest
from app.models import OrderAlert, Order, User, Business
from app.routers import order_alerts as alerts
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat


def encoded(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


class OrderWorkflow(FeatureTest):
    url = "/api/order-alerts"
    tea = ("place_order_tool", {"order_items_json": '[{"name":"Tea","quantity":2}]'})

    def request_order(self):
        self.add_service("Tea", price=65)
        self.say("Two teas", self.tea)
        self.assertEqual(self.ok("GET", self.url)["total"], 0)
        self.confirm()
        row, = self.ok("GET", self.url)["rows"]
        self.oid = UUID(row["id"])
        self.path = f"/api/businesses/{self.business_id}/orders/{self.oid}"

    def device(self):
        private = ec.generate_private_key(ec.SECP256R1())
        public = encoded(private.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint))
        for k,v in dict(ORDER_VAPID_PRIVATE=encoded(private.private_numbers().private_value.to_bytes(32, "big")),
                        ORDER_VAPID_PUBLIC=public, ORDER_VAPID_CONTACT="mailto:test@example.com",
                        META_TOKEN_KEY=Fernet.generate_key().decode()).items():
            self.enterContext(patch.object(alerts.settings, k, v))
        self.subscription = dict(endpoint="https://fcm.googleapis.com/fcm/send/" + str(self.business_id),
                                 keys=dict(p256dh=public, auth=encoded(b"x"*16)))
        self.ok("POST", self.url, json=self.subscription)

    def test_preview_and_lifecycle(self):
        self.request_order()
        _, other = self.make_business()
        self.assertEqual(self.client.get(self.url, headers=other).json()["total"], 0)
        self.ok("PATCH", self.path, 409, json={"status":"ready"})
        for stage in ("confirmed","preparing","ready","completed"):
            self.ok("PATCH", self.path, json={"status":stage})
            count = len(self.outbox.sent)
            self.ok("PATCH", self.path, json={"status":stage})
            self.assertEqual(len(self.outbox.sent), count)
            self.assertEqual(self.ok("GET", self.url)["total"], 0)
        self.ok("PATCH", self.path, 409, json={"status":"cancelled"})
        self.assertEqual(self.ok("GET","/api/customers/overview")["buyers"],1)

    def test_reject_stops_alerts(self):
        self.device()
        self.request_order()
        self.ok("PATCH", self.path, json={"status":"rejected"})
        with patch.object(alerts, "send_push") as push:
            alerts.dispatch()
            push.assert_not_called()
        self.assertIsNone(self.db.get(OrderAlert,self.oid).due)

    def test_escalation_and_delivery(self):
        self.device()
        self.request_order()
        with patch.object(alerts.PushSession, "post") as post, patch.object(alerts, "send_email") as mail, patch.object(alerts, "mail_enabled", return_value=True):
            post.return_value.status_code = 201
            for i in range(3):
                self.db.expire_all()
                self.db.get(OrderAlert,self.oid).due = datetime.now(timezone.utc) - timedelta(seconds=1)
                self.db.get(Order,self.oid).created_at = datetime.now(timezone.utc) - timedelta(minutes=[0,5,15][i])
                self.db.commit()
                alerts.dispatch()
                alerts.dispatch()
                self.assertEqual(post.call_count, i+1)
                self.assertEqual(mail.call_count,int(i==2))
            mail.assert_called_once_with(self.db.query(User).filter_by(business_id=self.business_id).one().email, self.oid)

    def test_subscription_validation(self):
        self.device()
        for endpoint in ["http://localhost", "https://fcm.googleapis.com@localhost/x", "https://push.apple.com.example.com/x"]:
            self.ok("POST",self.url,400,json=dict(self.subscription,endpoint=endpoint))
        self.ok("POST",self.url+"/remove",json=self.subscription)

    def test_property_enquiry_cannot_place_purchase(self):
        from app.services.agent.actions import prepare
        from app.services.calendar import CalendarError
        self.say("Hello", "Hi")
        self.db.get(Business, self.business_id).business_type = "Real estate"
        self.db.commit()
        with self.assertRaisesRegex(CalendarError, "viewing"):
            prepare(self.db, self.chat(), *self.tea)

    def test_jewellery_sales_guidance(self):
        self.db.get(Business, self.business_id).business_type = "Jewellery"
        self.db.commit()
        self.say("Gift for my wife", "What is the occasion?")
        self.assertIn("Business category: jewellery", self.model.prompts[-1])
        self.assertIn("try-on", self.model.prompts[-1])
        self.assertFalse(self.orders())

    def test_smtp_requires_allowed_owner(self):
        owner = self.db.query(User).filter_by(business_id=self.business_id).one()
        for key in ("HOST", "USER", "FROM", "PASSWORD"):
            self.enterContext(patch.object(alerts.settings, "ORDER_SMTP_"+key, "test@example.com"))
        with patch.object(alerts.settings, "ORDER_EMAIL_RECIPIENTS", owner.email):
            self.assertTrue(alerts.mail_enabled(owner))
            with patch.object(alerts.smtplib, "SMTP") as smtp:
                alerts.send_email(owner.email, self.business_id)
                client = smtp.return_value.__enter__.return_value
                client.starttls.assert_called_once()
                self.assertEqual(client.send_message.call_args.args[0]["To"],owner.email)
            owner.role = "member"
            self.assertFalse(alerts.mail_enabled(owner))
