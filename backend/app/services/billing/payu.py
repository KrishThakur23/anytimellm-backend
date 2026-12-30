"""PayU India classic Hosted Checkout, INR only."""
import hashlib
import hmac
import logging
import re
import secrets
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

import httpx
from dateutil.relativedelta import relativedelta
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.database import SessionLocal
from app.models import PayUOrder, PlanEntitlement, SubscriptionHistory
from app.services.permissions import check_subscription_expiry, now_utc, utc, GRACE

logger = logging.getLogger(__name__)
ELIGIBLE = ("trialing", "pending_payment", "expired", "past_due")
PRICES = {("STARTER", 1): 99900, ("STARTER", 12): 79900 * 12,
          ("GROWTH", 1): 299900, ("GROWTH", 12): 239900 * 12}
ENDPOINTS = {
    "test": ("https://test.payu.in/_payment", "https://test.payu.in/merchant/postservice?form=2"),
    "live": ("https://secure.payu.in/_payment", "https://info.payu.in/merchant/postservice.php?form=2"),
}
HASH_FIELDS = ("key", "txnid", "amount", "productinfo", "firstname", "email",
               "udf1", "udf2", "udf3", "udf4", "udf5")
TXN = re.compile(r"[a-f0-9]{20}")


def validate_config():
    if not settings.PAYU_ENABLED:
        raise HTTPException(503, "Online payments are disabled.")
    if settings.PAYU_ENV not in ENDPOINTS or not settings.PAYU_KEY.strip() or not settings.PAYU_SALT.strip():
        raise RuntimeError("Configure PayU merchant credentials and environment.")
    if settings.PAYU_ENV == "test" and settings.APP_ENV not in ("staging", "test"):
        raise RuntimeError("Use a separate staging or test environment for PayU test payments.")
    if settings.PAYU_ENV == "live" and settings.APP_ENV != "production":
        raise RuntimeError("Live checkout requires explicit production mode.")
    for origin in (settings.PAYU_API_ORIGIN, settings.PAYU_WEB_ORIGIN):
        parsed = urlsplit(origin)
        if not parsed.hostname or parsed.username or origin != "https://" + parsed.netloc:
            raise RuntimeError("Use public HTTPS origins without paths for PayU.")


def restricted():
    return settings.PAYU_ENV == "live" and not settings.PAYU_LIVE_PUBLIC


def allowed(user):
    return user.role == "owner" and (not restricted() or str(user.id) == settings.PAYU_CHECK_OWNER_ID)


def digest(parts):
    return hashlib.sha512("|".join(parts).encode()).hexdigest()


def fields_for(order, email, first_name, phone):
    callback = settings.PAYU_API_ORIGIN + "/api/billing/payu/return"
    fields = dict(key=settings.PAYU_KEY, txnid=order.txnid, amount=f"{order.amount_paise / 100:.2f}",
                  productinfo="AnytimeLLM payment check" if order.plan == "CHECK" else f"AnytimeLLM {order.plan} {order.months} month",
                  firstname=first_name, email=email, phone=phone, surl=callback, furl=callback)
    fields["hash"] = digest([fields.get(k, "") for k in HASH_FIELDS] + [""] * 5 + [settings.PAYU_SALT])
    return fields


def verify_callback(fields):
    if (fields.get("key") != settings.PAYU_KEY or not TXN.fullmatch(fields.get("txnid", ""))
            or not fields.get("status") or not re.fullmatch("[a-fA-F0-9]{128}", fields.get("hash", ""))):
        return False
    parts = [settings.PAYU_SALT, fields["status"]] + [""] * 5
    parts.extend(fields.get(k, "") for k in reversed(HASH_FIELDS))
    extra = fields.get("additionalCharges") or fields.get("additional_charges")
    if extra:
        parts.insert(0, extra)
    return hmac.compare_digest(fields["hash"].lower(), digest(parts))


def new_checkout(db, user, payload):
    validate_config()
    check = restricted()
    if not allowed(user) or check != (payload.plan_type == "CHECK") or (check and payload.months != 1):
        raise HTTPException(403, "Checkout unavailable for this account or payment type.")
    business_id, email = user.business_id, user.email
    if "|" in email:
        raise HTTPException(422, "Use an account email without a pipe character.")
    if check and db.query(PayUOrder.txnid).filter_by(
            business_id=business_id, environment="live", plan="CHECK", status="paid").first():
        raise HTTPException(409, "Payment check already completed.")
    if not check and check_subscription_expiry(db, business_id).status not in ELIGIBLE:
        raise HTTPException(409, "An active or restricted plan cannot be replaced. Renew after expiry.")
    if db.query(PayUOrder.txnid).filter_by(business_id=business_id, status="review").first():
        raise HTTPException(409, "Contact support about the previous payment before paying again.")
    if not check and not db.get(PlanEntitlement, payload.plan_type):
        raise HTTPException(409, "Plan limits have not been configured.")
    now = now_utc()
    order = PayUOrder(txnid=secrets.token_hex(10), business_id=business_id, open_business=business_id,
                      environment=settings.PAYU_ENV, plan=payload.plan_type, months=payload.months,
                      amount_paise=100 if check else PRICES[payload.plan_type, payload.months], created_at=now,
                      next_check=now+timedelta(minutes=2))
    form = fields_for(order, email, payload.firstname, payload.phone)
    db.add(order)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "A payment is already pending. Check its status before trying again.") from None
    return {"action": ENDPOINTS[settings.PAYU_ENV][0], "fields": form}


def lookup(txnid):
    command = "verify_payment"
    key = settings.PAYU_KEY
    data = {"key": key, "command": command, "var1": txnid,
            "hash": digest([key, command, txnid, settings.PAYU_SALT])}
    with httpx.Client(timeout=8, trust_env=False) as client:
        response = client.post(ENDPOINTS[settings.PAYU_ENV][1], data=data)
        response.raise_for_status()
        result = response.json()
    if not isinstance(result, dict) or not isinstance(result.get("transaction_details"), dict):
        raise ValueError("Invalid payment verification response")
    detail = result["transaction_details"].get(txnid)
    if not isinstance(detail, dict):
        raise ValueError("Missing transaction")
    if detail.get("status") == "Not Found" and str(result.get("status")) == "0":
        return None
    if str(result.get("status")) != "1":
        raise ValueError("Verification unavailable")
    return detail


def matches(order, detail):
    try:
        return (detail.get("txnid") == order.txnid and detail.get("currency", "INR") == "INR"
                and Decimal(str(detail["amt"])) == Decimal(order.amount_paise) / 100
                and re.fullmatch(r"[0-9]{1,64}", str(detail.get("mihpayid", ""))))
    except (InvalidOperation, KeyError):
        return False


def apply(db, order, detail, now):
    if detail is None:
        if order.status == "pending" and now - utc(order.created_at) >= timedelta(minutes=30):
            order.status = "expired"
            order.open_business = None
        return
    if not matches(order, detail):
        order.status = "review"
        return
    state = (detail.get("status"), detail.get("unmappedstatus"))
    if state[0] == "failure" and state[1] in ("userCancelled", "bounced", "dropped"):
        # A cancelled checkout must never grant renewal grace.
        if order.status == "pending":
            order.status, order.open_business = "failed", None
        return
    if order.plan == "CHECK":
        if state == ("success", "captured"):
            order.payment_id = str(detail["mihpayid"])
            if order.status == "pending":
                order.status, order.open_business = "paid", None
            else:
                order.status = "review"
        elif state == ("failure", "failed") and order.status == "pending":
            order.status, order.open_business = "failed", None
        return
    if state == ("failure", "failed"):
        if order.status != "pending":
            return
        order.status, order.open_business = "failed", None
        sub = check_subscription_expiry(db, order.business_id)
        # Only a failed renewal of an actual paid term can grant grace, once.
        if (sub.status == "expired" and sub.subscription_status_reason == "term_ended"
                and sub.subscription_end_date and utc(sub.subscription_end_date) <= utc(order.created_at)
                and now < utc(sub.subscription_end_date) + GRACE and sub.plan_type == order.plan
                and not sub.payment_failed_at):
            sub.status = "past_due"
            sub.payment_failed_at = now
            sub.subscription_status_reason = "payment_failed"
        return
    if state != ("success", "captured"):
        return
    sub = check_subscription_expiry(db, order.business_id)
    order.payment_id = str(detail["mihpayid"])
    if (order.status != "pending" or sub.status not in ELIGIBLE
            or not db.get(PlanEntitlement, order.plan) or now - utc(order.created_at) > timedelta(days=1)):
        order.status = "review"
        return
    db.add(SubscriptionHistory(business_id=order.business_id, old_plan=sub.plan_type, new_plan=order.plan,
                               amount=Decimal(order.amount_paise)/100, provider="payu", status_change="captured"))
    sub.plan_type, sub.status = order.plan, "active"
    sub.subscription_start_date = now
    sub.subscription_end_date = now + relativedelta(months=order.months)
    sub.payment_failed_at = sub.subscription_status_reason = None
    order.status, order.open_business = "paid", None


def reconcile(txnid):
    validate_config()
    with SessionLocal() as db:
        order = db.get(PayUOrder, txnid)
        if not order or order.environment != settings.PAYU_ENV:
            raise HTTPException(404, "Unknown transaction.")
        if order.status in ("paid", "review"):
            return order.status
    # Release the pool checkout across the network call.
    try:
        detail = lookup(txnid)
    except (httpx.HTTPError, ValueError):
        with SessionLocal.begin() as db:
            order = db.get(PayUOrder, txnid, with_for_update=True)
            if order.status != "pending":
                return order.status
            if now_utc() - utc(order.created_at) >= timedelta(days=1):
                order.status, order.next_check = "review", None
                logger.error("PayU verification unavailable for a day: %s", txnid)
                return "review"
        raise HTTPException(503, "Payment verification pending.") from None
    with SessionLocal() as db:
        order = db.get(PayUOrder, txnid, with_for_update=True)
        if order.status in ("paid", "review"):
            return order.status
        now = now_utc()
        apply(db, order, detail, now)
        if order.status == "pending" and now - utc(order.created_at) >= timedelta(days=1):
            order.status = "review"
        order.next_check = None
        if order.status == "pending":
            order.next_check = now + timedelta(minutes=3)
        elif order.status in ("expired", "failed") and now - utc(order.created_at) < timedelta(days=1):
            # Catch late debits even when neither the browser nor the webhook returns.
            order.next_check = now + timedelta(hours=1)
        status = order.status
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            # Never grant two terms for the same provider ID.
            order = db.get(PayUOrder, txnid, with_for_update=True)
            if order.status != "paid":
                order.status, order.next_check = "review", None
                db.commit()
                status = "review"
            else:
                status = "paid"
        if status == "review":
            logger.error("PayU transaction requires review: %s", txnid)
        return status


def reconcile_due():
    now = now_utc()
    with SessionLocal.begin() as db:
        rows = db.query(PayUOrder).filter(
            PayUOrder.environment == settings.PAYU_ENV, PayUOrder.next_check <= now
        ).order_by(PayUOrder.next_check).limit(10).with_for_update(skip_locked=True).all()
        ids = [row.txnid for row in rows]
        for row in rows:
            row.next_check = now + timedelta(minutes=3)
    for txnid in ids:
        try:
            reconcile(txnid)
        except Exception as exc:
            logger.warning("PayU reconciliation deferred for %s (%s)", txnid, type(exc).__name__)
