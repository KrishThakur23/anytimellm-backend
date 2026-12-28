import json
import hmac
from unittest.mock import patch
from datetime import datetime, timedelta
from tests.support import WhatsAppTest, settings
from app.models import Subscription, PlanEntitlement
from app.services.permissions import check_subscription_expiry


class CheckoutTest(WhatsAppTest):
    @patch.multiple(settings, CHECKOUT_ENABLED=True, RAZORPAY_KEY_ID="test",
                    RAZORPAY_KEY_SECRET="test", RAZORPAY_WEBHOOK_SECRET="secret")
    @patch("app.routers.billing.httpx.post")
    def test_capture(self, post):
        self.db.merge(PlanEntitlement(plan_type="GROWTH"))
        self.db.commit()
        post.return_value.json.return_value = dict(id="order_test", status="created",
                                                   currency="INR", amount=299900)
        result = self.api("POST", "/api/billing/upgrade", json={"plan_type":"GROWTH","amount":1})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(post.call_args.kwargs["json"]["amount"], 299900)
        def send(amount, attempt):
            entity = dict(order_id="order_test", id="pay_test", captured=True, currency="INR",
                          status="captured", amount=amount, notes={"business_id":"untrusted"})
            body = json.dumps(dict(event="payment.captured", attempt=attempt,
                                   payload=dict(payment=dict(entity=entity)))).encode()
            signature = hmac.digest(b"secret", body, "sha256").hex()
            res = self.client.post("/api/billing/webhook/razorpay", content=body,
                                   headers={"X-Razorpay-Signature":signature})
            self.assertEqual(res.status_code, 200)
            self.db.expire_all()
            return self.db.query(Subscription).filter_by(business_id=self.business_id).first()
        self.assertIsNone(send(1, 1))
        sub = send(299900, 2)
        self.assertEqual(sub.plan_type, "GROWTH")
        end = sub.subscription_end_date
        self.assertEqual(send(299900, 3).subscription_end_date, end)
        sub.subscription_end_date = datetime.utcnow() - timedelta(days=1)
        self.db.commit()
        self.assertEqual(check_subscription_expiry(self.db, self.business_id).status, "expired")
