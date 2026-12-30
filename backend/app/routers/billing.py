from typing import Literal
from urllib.parse import parse_qsl
from uuid import UUID

from fastapi import APIRouter, Depends, Request, HTTPException, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import settings
from app.database import request_db
from app.models import PayUOrder
from app.rate_limits import limiter
from app.services.billing import payu
from app.services.security import get_current_user

router = APIRouter(prefix="/api/billing", tags=["Billing"])


class Checkout(BaseModel, extra="forbid"):
    business_id: UUID
    plan_type: Literal["STARTER", "GROWTH", "CHECK"]
    months: Literal[1, 12]
    firstname: str = Field(min_length=1, max_length=50, pattern=r"^[A-Za-z][A-Za-z .'-]*$")
    phone: str = Field(pattern=r"^[6-9][0-9]{9}$")


@router.get("/payu")
def checkout_state(response: Response, txnid: str | None = None,
                   user=Depends(get_current_user), db: Session = request_db):
    response.headers["Cache-Control"] = "no-store"
    from app.services.permissions import trial_locked
    locked = trial_locked(db, user.business_id)
    if not settings.PAYU_ENABLED or not payu.allowed(user):
        return {"enabled": False, "workspace_locked": locked}
    payu.validate_config()
    query = db.query(PayUOrder).filter_by(business_id=user.business_id, environment=settings.PAYU_ENV)
    if not payu.restricted():
        query = query.filter(PayUOrder.plan != "CHECK")
    blocker = query.filter(PayUOrder.status.in_(("review", "pending"))).order_by(
        PayUOrder.status.desc(), PayUOrder.created_at.desc()).first()
    if txnid:
        query = query.filter_by(txnid=txnid)
    order = blocker or query.order_by(PayUOrder.created_at.desc()).first()
    from app.services.permissions import check_subscription_expiry
    business_id = user.business_id
    if payu.restricted():
        can_checkout = db.query(PayUOrder.txnid).filter_by(business_id=business_id, environment="live", plan="CHECK", status="paid").first() is None
    else:
        sub = check_subscription_expiry(db, business_id)
        can_checkout = sub.status in payu.ELIGIBLE
    result = {"enabled": True, "workspace_locked": locked, "environment": settings.PAYU_ENV, "business_id": business_id,
              "can_checkout": can_checkout and blocker is None,
              "active_until": sub.subscription_end_date if not payu.restricted() and sub.status == "active" else None, "check_only": payu.restricted(),
            "payment": {"txnid": order.txnid, "status": order.status,
                        "plan": order.plan, "months": order.months, "amount": order.amount_paise}
            if order else None}
    db.commit()
    return result


@router.post("/payu/checkout")
@limiter.limit("8/minute")
def checkout(request: Request, response: Response, payload: Checkout,
             user=Depends(get_current_user), db: Session = request_db):
    if user.role != "owner" or user.business_id != payload.business_id:
        raise HTTPException(403, "Only the owner can pay for this workspace.")
    response.headers["Cache-Control"] = "no-store"
    return payu.new_checkout(db, user, payload)


async def callback(request):
    payu.validate_config()
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/x-www-form-urlencoded":
        raise HTTPException(415, "Expected a PayU form.")
    try:
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 65536:
                raise HTTPException(413, "Callback too large.")
            body.extend(chunk)
        pairs = parse_qsl(body.decode(), keep_blank_values=True,
                          max_num_fields=128, errors="strict")
    except ValueError:
        raise HTTPException(400, "Invalid callback.") from None
    fields = dict(pairs)
    if len(fields) != len(pairs) or not payu.verify_callback(fields):
        raise HTTPException(403, "Invalid PayU signature.")
    return fields["txnid"]


@router.post("/webhook/payu")
async def webhook(request: Request):
    txnid = await callback(request)
    return {"status": await run_in_threadpool(payu.reconcile, txnid)}


@router.post("/payu/return")
async def payment_return(request: Request):
    txnid = await callback(request)
    try:
        await run_in_threadpool(payu.reconcile, txnid)
    except HTTPException as exc:
        if exc.status_code != 503:
            raise
    return RedirectResponse(settings.PAYU_WEB_ORIGIN + "/pricing?payment=" + txnid, status_code=303)


@router.get("/subscription/{business_id}")
def get_subscription_status(
    business_id: UUID,
    current_user = Depends(get_current_user),
    db: Session = request_db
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
        "workspace_locked": sub.status == "expired" and sub.subscription_status_reason == "expired_trial",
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
    db: Session = request_db
):
    # No checkout provider has verified a payment for this request.
    raise HTTPException(status_code=503, detail="Online upgrades are unavailable. Contact support.")
