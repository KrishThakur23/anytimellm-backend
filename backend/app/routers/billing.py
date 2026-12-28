import logging
import httpx
from typing import Literal
from datetime import timezone
from dateutil.relativedelta import relativedelta
from app.models import Checkout, PlanEntitlement
from app.rate_limits import limiter
from fastapi import APIRouter, Depends, Request, HTTPException, Header
from sqlalchemy.orm import Session
from uuid import UUID
import json
import uuid
from datetime import datetime, timedelta
from pydantic import BaseModel

from app.database import get_db
from app.config import settings
from app.models import BillingWebhookEvent, Subscription, SubscriptionHistory, AuditLog, Business
from app.services.billing.provider_interface import get_billing_provider
from app.services.security import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/billing", tags=["Billing"])

@router.post("/webhook/{provider_name}")
async def receive_billing_webhook(
    provider_name: str,
    request: Request,
    x_razorpay_signature: str = Header(None),
    db: Session = Depends(get_db)
):
    """
    Receives webhooks from billing providers (Razorpay, Stripe), verifies signature,
    and logs them to BillingWebhookEvent for idempotency and asynchronous processing.
    """
    try:
        provider = get_billing_provider(provider_name)
    except ValueError:
        raise HTTPException(status_code=400, detail="Unsupported billing provider.")
    secret = settings.RAZORPAY_WEBHOOK_SECRET
    if not secret.strip():
        raise HTTPException(status_code=503, detail="Billing webhooks are not configured.")
    raw = await request.body()
    if len(raw) > 1024 * 1024:
        raise HTTPException(status_code=413, detail="Billing payload too large.")
    try:
        payload_str = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="Invalid billing payload.")
    if not provider.verify_webhook_signature(payload_str, x_razorpay_signature, secret):
        raise HTTPException(status_code=403, detail="Invalid signature")
    try:
        payload_dict = json.loads(payload_str)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")
    if not isinstance(payload_dict, dict) or not isinstance(payload_dict.get("event"), str):
        raise HTTPException(status_code=400, detail="Invalid billing event.")

    event_type = payload_dict["event"]
    
    # The same signed body must never apply a second subscription transition.
    from sqlalchemy.exc import IntegrityError
    event_id = uuid.uuid5(uuid.NAMESPACE_URL, "razorpay:" + payload_str)
    webhook_event = BillingWebhookEvent(
        id=event_id,
        provider=provider_name.lower(),
        event_type=event_type,
        payload=payload_dict,
        status="pending"
    )
    db.add(webhook_event)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        if db.get(BillingWebhookEvent, event_id):
            return {"status": "duplicate"}
        raise

    # Provider notes alone cannot establish workspace ownership.
    webhook_event.status = "ignored"
    if event_type == "payment.captured" and settings.CHECKOUT_ENABLED:
        apply_capture(db, payload_dict, webhook_event)
    db.commit()
    return {"status": "success"}

@router.get("/subscription/{business_id}")
def get_subscription_status(
    business_id: UUID,
    current_user = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Retrieve subscription and trial status for a business."""
    if current_user.business_id != business_id:
        raise HTTPException(status_code=403, detail="Not authorized.")
        
    sub = db.query(Subscription).filter(Subscription.business_id == business_id).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found.")
        
    return {
        "plan_type": sub.plan_type,
        "status": sub.status,
        "subscription_end_date": sub.subscription_end_date
    }

PRICES = {
    ("STARTER", 1): 99900, ("STARTER", 12): 79900 * 12,
    ("GROWTH", 1): 299900, ("GROWTH", 12): 239900 * 12,
}


class UpgradeRequest(BaseModel):
    plan_type: Literal["STARTER", "GROWTH"]
    months: Literal[1, 12] = 1


@router.post("/upgrade")
@limiter.limit("5/minute")
def upgrade_subscription(request: Request, payload: UpgradeRequest,
                         current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    if not (settings.CHECKOUT_ENABLED and settings.RAZORPAY_KEY_ID and
            settings.RAZORPAY_KEY_SECRET and settings.RAZORPAY_WEBHOOK_SECRET.strip()):
        raise HTTPException(503, "Checkout unavailable.")
    if current_user.role != "owner":
        raise HTTPException(403, "Only owners can purchase plans.")
    business_id = current_user.business_id
    if not db.get(PlanEntitlement, payload.plan_type):
        raise HTTPException(503, "Plan limits unavailable.")
    sub = db.query(Subscription).filter_by(business_id=business_id).first()
    if sub and sub.status == "active" and (sub.subscription_end_date or sub.plan_type != "STARTER"):
        raise HTTPException(409, "Contact support to change an active paid plan.")
    amount = PRICES[payload.plan_type, payload.months]
    db.rollback()  # Release the connection before contacting the provider.
    try:
        response = httpx.post("https://api.razorpay.com/v1/orders",
                              auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET),
                              json={"amount": amount, "currency": "INR", "receipt": uuid.uuid4().hex},
                              timeout=8)
        response.raise_for_status()
        order = response.json()
        if not (order["amount"] == amount and order["currency"] == "INR"
                and order["status"] == "created" and str(order["id"]).startswith("order_")):
            raise ValueError
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise HTTPException(502, "Could not create checkout.") from None
    db.add(Checkout(order_id=order["id"], business_id=business_id, plan=payload.plan_type,
                    months=payload.months, amount=amount))
    db.commit()
    return {"key": settings.RAZORPAY_KEY_ID, "order_id": order["id"],
            "amount": amount, "currency": "INR"}


def apply_capture(db, body, event):
    try:
        payment = body["payload"]["payment"]["entity"]
        order_id, payment_id = payment["order_id"], payment["id"]
    except (KeyError, TypeError):
        return
    if not (isinstance(order_id, str) and isinstance(payment_id, str)
            and payment_id.startswith("pay_") and payment.get("captured") is True
            and payment.get("status") == "captured" and payment.get("currency") == "INR"):
        return
    order = db.query(Checkout).filter_by(order_id=order_id).with_for_update().first()
    if not order or order.payment_id or order.amount != payment.get("amount"):
        return
    db.query(Business).filter_by(id=order.business_id).with_for_update().one()
    sub = db.query(Subscription).filter_by(business_id=order.business_id).with_for_update().first()
    now = datetime.now(timezone.utc)
    if sub is None:
        sub = Subscription(business_id=order.business_id)
        db.add(sub)
    elif sub.status == "active" and (sub.subscription_end_date or sub.plan_type != "STARTER"):
        event.status = "review"
        order.payment_id = payment_id
        logger.error("Overlapping payment requires manual reconciliation")
        return
    sub.plan_type = order.plan
    sub.status = "active"
    sub.subscription_status_reason = None
    sub.subscription_start_date = now
    sub.subscription_end_date = now + relativedelta(months=order.months)
    order.payment_id = payment_id
    event.status = "processed"
    event.processed_at = now
