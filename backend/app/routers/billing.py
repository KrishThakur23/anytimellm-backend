import logging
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
        
    from app.services.permissions import check_subscription_expiry, allowed, cycle_query, GRACE, utc, customer_limit
    sub = check_subscription_expiry(db, business_id)
    result = {
        "plan_type": sub.plan_type, "status": sub.status,
        "reason": sub.subscription_status_reason,
        "subscription_start_date": utc(sub.subscription_start_date) if sub.subscription_start_date else None,
        "subscription_end_date": utc(sub.subscription_end_date) if sub.subscription_end_date else None,
        "grace_end": utc(sub.payment_failed_at) + GRACE if sub.status == "past_due" else None,
        "can_use_bot": allowed(db, sub),
        "customers_used": cycle_query(db, sub).count(),
        "customer_limit": customer_limit(db, sub),
    }
    db.commit()
    return result


class UpgradeRequest(BaseModel):
    plan_type: str

@router.post("/upgrade")
def upgrade_subscription(
    payload: UpgradeRequest,
    current_user = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    # No checkout provider has verified a payment for this request.
    raise HTTPException(status_code=503, detail="Online upgrades are unavailable. Contact support.")
