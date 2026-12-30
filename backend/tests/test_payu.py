from datetime import timedelta
import hashlib
from unittest.mock import patch

import httpx
from tests.support import WhatsAppTest, settings
from app.models import PayUOrder, PlanEntitlement, Subscription, SubscriptionHistory, User
from app.services.billing import payu
from app.services.permissions import now_utc, utc
from app.rate_limits import limiter

API = "/api/billing/payu"
HOOK = "/api/billing/webhook/payu"
PAYLOAD = dict(plan_type="STARTER", months=1, firstname="Priya", phone="9876543210")


real_lookup = payu.lookup


class PayUTests(WhatsAppTest):
    paid_workspace = False

    def setUp(self):
        super().setUp()
        limiter.reset()
        self.payload = dict(PAYLOAD, business_id=str(self.business_id))
        self.enterContext(patch.multiple(settings, APP_ENV="staging", PAYU_ENABLED=True,
            PAYU_ENV="test", PAYU_KEY="example", PAYU_SALT="secret-salt",
            PAYU_API_ORIGIN="https://api.example.org", PAYU_WEB_ORIGIN="https://example.org"))
        for plan in ("STARTER", "GROWTH"):
            if not self.db.get(PlanEntitlement, plan):
                self.db.add(PlanEntitlement(plan_type=plan, max_conversations=500))
        self.db.commit()
        self.lookup = self.enterContext(patch.object(payu, "lookup"))

    def start(self, **changes):
        res = self.api("POST", API+"/checkout", json=dict(self.payload, **changes))
        self.assertEqual(res.status_code, 200, res.text)
        fields = res.json()["fields"]
        self.assertEqual(res.json()["action"], "https://test.payu.in/_payment")
        self.assertNotIn("secret-salt", res.text)
        original = f"example|{fields['txnid']}|{fields['amount']}|{fields['productinfo']}|Priya|{fields['email']}|||||||||||secret-salt"
        self.assertEqual(fields["hash"], hashlib.sha512(original.encode()).hexdigest())
        body = f"secret-salt|success|||||||||||{fields['email']}|Priya|{fields['productinfo']}|{fields['amount']}|{fields['txnid']}|example"
        fields.update(status="success", hash=hashlib.sha512(body.encode()).hexdigest())
        self.lookup.return_value = dict(txnid=fields["txnid"], status="success", unmappedstatus="captured",
            amt=fields["amount"], mihpayid=str(int(fields["txnid"], 16)))
        return fields

    def test_live_check_is_private_and_never_activates(self):
        owner = self.db.query(User).filter_by(business_id=self.business_id).one()
        self.enterContext(patch.multiple(settings, APP_ENV="production", PAYU_ENV="live",
                                         PAYU_LIVE_PUBLIC=False, PAYU_CHECK_OWNER_ID=""))
        payload = dict(self.payload, plan_type="CHECK")
        self.assertFalse(self.api("GET", API).json()["enabled"])
        self.assertEqual(self.api("POST", API+"/checkout", json=payload).status_code, 403)
        settings.PAYU_CHECK_OWNER_ID = str(owner.id)
        self.assertTrue(self.api("GET", API).json()["check_only"])
        self.assertEqual(self.api("POST", API+"/checkout", json=self.payload).status_code, 403)
        result = self.api("POST", API+"/checkout", json=payload).json()
        self.assertEqual(result["action"], "https://secure.payu.in/_payment")
        fields = result["fields"]
        self.assertEqual(fields["amount"], "1.00")
        txn = fields["txnid"]
        self.lookup.return_value = dict(txnid=txn, status="success", unmappedstatus="captured",
                                        amt="1.00", mihpayid="12345")
        self.assertEqual(payu.reconcile(txn), "paid")
        self.assertFalse(self.api("GET", API).json()["can_checkout"])
        self.assertEqual(self.api("POST", API+"/checkout", json=payload).status_code, 409)
        settings.PAYU_LIVE_PUBLIC = True
        self.assertEqual(self.api("POST", API+"/checkout", json=payload).status_code, 403)
        self.assertEqual(self.db.query(SubscriptionHistory).filter_by(business_id=self.business_id).count(), 0)
        self.assertFalse(self.db.query(Subscription).filter_by(business_id=self.business_id, status="active").first())

    def test_capture_return_webhook_and_replay(self):
        form = self.start(plan_type="GROWTH", months=12)
        self.assertEqual(form["amount"], "28788.00")
        result = self.client.post(API+"/return", data=form, follow_redirects=False)
        self.assertEqual(result.status_code, 303)
        self.assertEqual(result.headers["location"], "https://example.org/pricing?payment="+form["txnid"])
        self.assertEqual(self.client.post(HOOK, data=form).json()["status"], "paid")
        self.assertEqual(self.lookup.call_count, 1)
        sub = self.db.query(Subscription).filter_by(business_id=self.business_id).one()
        self.assertEqual((sub.status, sub.plan_type), ("active", "GROWTH"))
        self.assertEqual(sub.subscription_end_date.year, sub.subscription_start_date.year+1)
        self.assertEqual(self.db.query(SubscriptionHistory).filter_by(business_id=self.business_id).count(), 1)
        self.assertEqual(self.api("POST", API+"/checkout", json=self.payload).status_code, 409)

    def test_scope_and_duplicate_tabs(self):
        form = self.start()
        self.assertEqual(self.api("POST", API+"/checkout", json=self.payload).status_code, 409)
        _, other = self.make_business()
        self.assertIsNone(self.client.get(API+"?txnid="+form["txnid"], headers=other).json()["payment"])
        self.assertEqual(self.client.post(HOOK, data=dict(form, amount="1.00")).status_code, 403)
        self.lookup.assert_not_called()

    def test_only_owner_and_server_prices(self):
        self.assertEqual(self.api("POST", API+"/checkout", json=dict(self.payload, amount=1)).status_code, 422)
        self.db.query(User).filter_by(business_id=self.business_id).update({"role":"member"})
        self.db.commit()
        self.assertEqual(self.api("POST", API+"/checkout", json=self.payload).status_code, 403)

    def test_amount_mismatch(self):
        form = self.start()
        self.lookup.return_value["amt"] = "1.00"
        self.assertEqual(self.client.post(HOOK, data=form).json()["status"], "review")
        self.assertFalse(self.api("GET", "/api/billing/subscription/"+str(self.business_id)).json()["can_use_bot"])

    def test_status_is_not_proof_of_capture(self):
        form = self.start()
        self.lookup.return_value["unmappedstatus"] = "auth"
        self.assertEqual(self.client.post(HOOK, data=form).json()["status"], "pending")
        self.lookup.return_value.update(status="failure", unmappedstatus="failed")
        self.assertEqual(self.client.post(HOOK, data=form).json()["status"], "failed")
        self.assertFalse(self.api("GET", "/api/billing/subscription/"+str(self.business_id)).json()["can_use_bot"])

    def test_verified_failed_renewal_once(self):
        now = now_utc()
        self.db.add(Subscription(business_id=self.business_id, status="active", plan_type="STARTER",
            subscription_start_date=now-timedelta(days=31), subscription_end_date=now-timedelta(minutes=1)))
        self.db.commit()
        form = self.start()
        self.lookup.return_value.update(status="failure", unmappedstatus="failed")
        self.client.post(HOOK, data=form)
        self.client.post(HOOK, data=form)
        sub = self.db.query(Subscription).filter_by(business_id=self.business_id).one()
        self.assertEqual(sub.status, "past_due")
        self.assertGreaterEqual(utc(sub.payment_failed_at), now)

    def test_closed_browser_and_temporary_outage(self):
        form = self.start()
        self.lookup.side_effect = httpx.ReadTimeout("offline")
        self.assertEqual(self.client.post(HOOK, data=form).status_code, 503)
        self.lookup.side_effect = None
        self.db.query(PayUOrder).filter_by(txnid=form["txnid"]).update({"next_check":now_utc()})
        self.db.commit()
        payu.reconcile_due()
        self.assertEqual(self.api("GET", API).json()["payment"]["status"], "paid")

    def test_disabled_and_environment_guard(self):
        with patch.object(settings, "PAYU_ENABLED", False):
            self.assertEqual(self.api("POST", API+"/checkout", json=self.payload).status_code, 503)
        with patch.object(settings, "APP_ENV", "production"):
            with self.assertRaises(RuntimeError):
                payu.validate_config()

    def test_verify_api_wire_format(self):
        form = self.start()
        txnid = form["txnid"]
        reply = {"status": 1, "transaction_details": {txnid: self.lookup.return_value}}
        with patch("app.services.billing.payu.httpx.Client") as client:
            post = client.return_value.__enter__.return_value.post
            post.return_value.json.return_value = reply
            self.assertEqual(real_lookup(txnid)["unmappedstatus"], "captured")
            expected = hashlib.sha512(f"example|verify_payment|{txnid}|secret-salt".encode()).hexdigest()
            post.assert_called_once_with("https://test.payu.in/merchant/postservice?form=2",
                data=dict(key="example", command="verify_payment", var1=txnid, hash=expected))

    def test_wrong_workspace_and_currency(self):
        other, _ = self.make_business()
        res = self.api("POST", API+"/checkout", json=dict(self.payload, business_id=str(other)))
        self.assertEqual(res.status_code, 403)
        form = self.start()
        self.lookup.return_value["currency"] = "USD"
        self.assertEqual(self.client.post(HOOK, data=form).json()["status"], "review")

    def test_abandoned_checkout_and_late_capture(self):
        form = self.start()
        detail = self.lookup.return_value
        self.lookup.return_value = None
        self.db.query(PayUOrder).filter_by(txnid=form["txnid"]).update({"created_at":now_utc()-timedelta(hours=1)})
        self.db.commit()
        self.assertEqual(payu.reconcile(form["txnid"]), "expired")
        self.lookup.return_value = detail
        self.assertEqual(payu.reconcile(form["txnid"]), "review")
        self.assertEqual(self.api("POST", API+"/checkout", json=self.payload).status_code, 409)

    def test_parallel_capture(self):
        from concurrent.futures import ThreadPoolExecutor
        from tests.support import engine
        if engine.dialect.name != "postgresql":
            self.skipTest("PostgreSQL row locking")
        form = self.start()
        with ThreadPoolExecutor(max_workers=4) as workers:
            results = list(workers.map(payu.reconcile, [form["txnid"]]*4))
        self.assertEqual(results, ["paid"]*4)
        self.assertEqual(self.db.query(SubscriptionHistory).filter_by(business_id=self.business_id).count(), 1)

    def test_expired_trial_only_unlocks_after_capture(self):
        self.db.add(Subscription(business_id=self.business_id, status="trialing",
                    subscription_end_date=now_utc()-timedelta(seconds=1)))
        self.db.commit()
        self.assertEqual(self.api("GET", "/api/auth/business").status_code, 402)
        self.assertTrue(self.api("GET", API).json()["workspace_locked"])
        form = self.start()
        self.assertEqual(self.api("GET", "/api/auth/business").status_code, 402)
        self.assertEqual(self.client.post(HOOK, data=form).json()["status"], "paid")
        self.assertEqual(self.api("GET", "/api/auth/business").status_code, 200)
        self.assertFalse(self.api("GET", API).json()["workspace_locked"])

    def test_live_public_subscription_and_no_check_bypass(self):
        self.enterContext(patch.multiple(settings, APP_ENV="production", PAYU_ENV="live",
                                         PAYU_LIVE_PUBLIC=True))
        self.assertEqual(self.api("POST", API+"/checkout", json=dict(self.payload, plan_type="CHECK")).status_code, 403)
        response = self.api("POST", API+"/checkout", json=self.payload).json()
        self.assertEqual(response["action"], "https://secure.payu.in/_payment")
        txn = response["fields"]["txnid"]
        self.assertEqual(response["fields"]["amount"], "999.00")
        state = self.api("GET", API+"?txnid=old").json()
        self.assertFalse(state["can_checkout"])
        self.assertEqual(state["payment"]["txnid"], txn)
        self.lookup.return_value = dict(txnid=txn, amt="999", status="success",
                                        unmappedstatus="captured", mihpayid=str(int(txn, 16)))
        self.assertEqual(payu.reconcile(txn), "paid")
        state = self.api("GET", API).json()
        self.assertTrue(state["active_until"])
        self.assertFalse(state["can_checkout"])
        self.assertEqual(self.api("POST", API+"/checkout", json=self.payload).status_code, 409)

    def test_cancel_then_retry_and_late_capture(self):
        form = self.start()
        self.lookup.return_value.update(status="failure", unmappedstatus="userCancelled")
        self.assertEqual(payu.reconcile(form["txnid"]), "failed")
        self.assertTrue(self.api("GET", API).json()["can_checkout"])
        self.assertIsNotNone(self.db.get(PayUOrder, form["txnid"]).next_check)
        self.lookup.return_value.update(status="success", unmappedstatus="captured")
        self.assertEqual(payu.reconcile(form["txnid"]), "review")
        self.assertFalse(self.api("GET", API).json()["can_checkout"])

    def test_long_outage_and_large_callback(self):
        self.assertEqual(self.client.post(HOOK, data={"large":"x"*65536}).status_code, 413)
        form = self.start()
        self.db.query(PayUOrder).filter_by(txnid=form["txnid"]).update({"created_at":now_utc()-timedelta(days=2)})
        self.db.commit()
        self.lookup.side_effect = httpx.ReadTimeout("unavailable")
        self.assertEqual(payu.reconcile(form["txnid"]), "review")
        self.assertFalse(self.api("GET", API).json()["can_checkout"])
