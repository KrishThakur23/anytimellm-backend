"""Subscription rules. Callers commit together with the operation they authorize."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.models import CycleCustomer, Document, MetaConnection, PlanEntitlement, Subscription, WhatsAppTrial

TRIAL = timedelta(days=15)
GRACE = timedelta(hours=24)


def utc(value):
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def now_utc():
    return datetime.now(timezone.utc)


def start_signup_trial(db, business_id):
    now = now_utc()
    db.add(Subscription(business_id=business_id, plan_type="STARTER", status="trialing",
                        subscription_start_date=now, subscription_end_date=now + TRIAL,
                        subscription_status_reason="signup_trial"))


def trial_locked(db, business_id):
    # Read the actual deadline even if the periodic expiry sweep has not run.
    row = db.query(Subscription.status, Subscription.subscription_status_reason,
                   Subscription.subscription_end_date).filter_by(business_id=business_id).first()
    if not row:
        return False
    status, reason, end = row
    return ((status == "expired" and reason == "expired_trial") or
            (status == "trialing" and (not end or utc(end) <= now_utc())))


def verified_number(db, business_id):
    phone = db.query(MetaConnection.phone).filter_by(business_id=business_id, active=True).scalar()
    return sha256(phone.encode()).hexdigest() if phone else None


def check_subscription_expiry(db: Session, business_id: UUID) -> Subscription:
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    query = db.query(Subscription).filter_by(business_id=business_id).populate_existing().with_for_update()
    sub = query.first()
    if not sub:
        db.execute(insert(Subscription).values(
            business_id=business_id, plan_type="STARTER", status="pending_payment",
            subscription_status_reason="awaiting_verification"
        ).on_conflict_do_nothing(index_elements=[Subscription.business_id]))
        sub = query.one()
    now = now_utc()
    legacy = sub.status == "active" and sub.subscription_end_date is None
    waiting = sub.status == "pending_payment" and sub.subscription_status_reason in ("awaiting_verification", "trial_used")
    if (waiting or legacy) and sub.plan_type == "STARTER":
        digest = verified_number(db, business_id)
        sub.status = "pending_payment"
        sub.subscription_status_reason = "awaiting_verification"
        if digest:
            claimed = db.execute(insert(WhatsAppTrial).values(
                business_id=business_id, number_digest=digest, started_at=now
            ).on_conflict_do_nothing()).rowcount
            if claimed:
                sub.status = "trialing"
                sub.subscription_status_reason = "verified_number"
                sub.subscription_start_date = now
                sub.subscription_end_date = now + TRIAL
            else:
                sub.subscription_status_reason = "trial_used"
    elif legacy:
        sub.status = "pending_payment"
        sub.subscription_status_reason = "missing_term"

    if (sub.status == "trialing" and sub.subscription_status_reason in ("signup_trial", "trial_used")
            and sub.subscription_end_date and now < utc(sub.subscription_end_date)):
        digest = verified_number(db, business_id)
        if digest:
            db.execute(insert(WhatsAppTrial).values(
                business_id=business_id, number_digest=digest, started_at=sub.subscription_start_date
            ).on_conflict_do_nothing())
            claimed = db.query(WhatsAppTrial).filter_by(number_digest=digest, business_id=business_id).first()
            sub.subscription_status_reason = "verified_number" if claimed else "trial_used"

    if sub.status == "past_due":
        # Freeze the first failure time. Subsequent account edits must not extend grace.
        if not sub.payment_failed_at:
            sub.payment_failed_at = sub.updated_at or now
        if now >= utc(sub.payment_failed_at) + GRACE:
            sub.status = "expired"
            sub.subscription_status_reason = "grace_period_ended"
    elif sub.status in ("trialing", "active"):
        sub.payment_failed_at = None
        if not sub.subscription_end_date or now >= utc(sub.subscription_end_date):
            sub.subscription_status_reason = "expired_trial" if sub.status == "trialing" else "term_ended"
            sub.status = "expired"
    db.flush()
    return sub


def customer_limit(db, sub):
    plan = db.get(PlanEntitlement, sub.plan_type)
    if not plan:
        return 500 if sub.plan_type == "STARTER" else 0
    limit = plan.max_conversations
    # Pricing quotes monthly units. Annual prepayment pools all twelve months.
    if limit > 0 and sub.subscription_start_date and sub.subscription_end_date:
        duration = utc(sub.subscription_end_date) - utc(sub.subscription_start_date)
        if duration.days in (365, 366):
            return 12 * limit
    return limit


def allowed(db, sub):
    if sub.plan_type != "STARTER" and not db.get(PlanEntitlement, sub.plan_type):
        return False
    if sub.status == "trialing":
        digest = verified_number(db, sub.business_id)
        return bool(digest and db.query(WhatsAppTrial).filter_by(
            number_digest=digest, business_id=sub.business_id
        ).first())
    return sub.status in ("active", "past_due")


def get_business_entitlements(db, business_id):
    sub = check_subscription_expiry(db, business_id)
    plan = db.get(PlanEntitlement, sub.plan_type)
    limits = dict(max_documents=20, max_conversations=500, max_agents=1,
                  max_products=50, max_integrations=2, max_users=1)
    if plan:
        limits = {key: getattr(plan, key) for key in limits}
    elif sub.plan_type != "STARTER":
        limits = {key: 0 for key in limits}
    limits["max_conversations"] = customer_limit(db, sub)
    return dict(limits, can_use_bot=allowed(db, sub), status=sub.status)


def check_can_use_bot(db, business_id):
    return allowed(db, check_subscription_expiry(db, business_id))


def cycle_query(db, sub):
    start = sub.subscription_start_date or sub.created_at
    return db.query(CycleCustomer).filter_by(business_id=sub.business_id, cycle_start=start)


def admit_customer(db, business_id, customer_id):
    # The subscription row stays locked until the caller saves the inbound message.
    # Existing customers continue at the cap. A new prepaid term uses a new key.
    sub = check_subscription_expiry(db, business_id)
    if not allowed(db, sub):
        return False
    limit = customer_limit(db, sub)
    usage = cycle_query(db, sub)
    if usage.filter_by(customer_id=customer_id).first():
        return True
    if limit != -1 and usage.count() >= limit:
        return False
    db.add(CycleCustomer(business_id=business_id, customer_id=customer_id,
                         cycle_start=sub.subscription_start_date or sub.created_at))
    db.flush()
    return True


def check_document_limit(db: Session, business_id: UUID) -> bool:
    """Checks if the business can upload another document based on their entitlements."""
    ent = get_business_entitlements(db, business_id)
    max_docs = ent.get("max_documents", 0)
    
    if max_docs == -1: # Unlimited
        return True
        
    current_docs = db.query(func.count(Document.id)).filter(Document.business_id == business_id).scalar()
    return current_docs < max_docs
