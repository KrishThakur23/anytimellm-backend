import logging
from datetime import datetime, timedelta
from typing import Dict, Any, Optional
from uuid import UUID

from sqlalchemy.orm import Session
from sqlalchemy import func

from app.models import Subscription, PlanEntitlement, AuditLog, Business, Document, Conversation

logger = logging.getLogger(__name__)

def check_subscription_expiry(db: Session, business_id: UUID) -> Subscription:
    """
    Retrieves or initializes subscription status for a business.
    All workspaces default to active status.
    """
    sub = db.query(Subscription).filter(Subscription.business_id == business_id).first()
    from datetime import timezone
    now = datetime.now(timezone.utc)
    
    if not sub:
        # First messages from different customers can initialize the same workspace.
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert
        insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
        db.execute(insert(Subscription).values(
            business_id=business_id, plan_type="STARTER", status="active"
        ).on_conflict_do_nothing(index_elements=[Subscription.business_id]))
        db.commit()
        sub = db.query(Subscription).filter_by(business_id=business_id).one()

    if sub.status == "past_due" and sub.updated_at:
        # Check if 24-hour grace period has passed
        updated = sub.updated_at
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        if now - updated > timedelta(hours=24):
            sub.status = "expired"
            sub.subscription_status_reason = "grace_period_ended"
            db.commit()
            db.refresh(sub)

    return sub

def get_business_entitlements(db: Session, business_id: UUID) -> Dict[str, Any]:
    """
    Returns the current entitlements for a business, factoring in their subscription status.
    If expired or suspended, premium features are disabled.
    """
    sub = check_subscription_expiry(db, business_id)
    
    entitlements = db.query(PlanEntitlement).filter(PlanEntitlement.plan_type == sub.plan_type).first()
    
    if not entitlements:
        # Fallback to defaults if missing
        return {
            "max_documents": 20,
            "max_conversations": 500,
            "max_agents": 1,
            "max_products": 50,
            "max_integrations": 2,
            "max_users": 1,
            "can_use_bot": sub.status in ["active", "past_due"],
            "status": sub.status
        }
        
    return {
        "max_documents": entitlements.max_documents,
        "max_conversations": entitlements.max_conversations,
        "max_agents": entitlements.max_agents,
        "max_products": entitlements.max_products,
        "max_integrations": entitlements.max_integrations,
        "max_users": entitlements.max_users,
        "can_use_bot": sub.status in ["active", "past_due"],
        "status": sub.status
    }

def check_can_use_bot(db: Session, business_id: UUID) -> bool:
    """Convenience method to quickly check if a business can use the AI bot."""
    ent = get_business_entitlements(db, business_id)
    return ent.get("can_use_bot", False)

def check_document_limit(db: Session, business_id: UUID) -> bool:
    """Checks if the business can upload another document based on their entitlements."""
    ent = get_business_entitlements(db, business_id)
    max_docs = ent.get("max_documents", 0)
    
    if max_docs == -1: # Unlimited
        return True
        
    current_docs = db.query(func.count(Document.id)).filter(Document.business_id == business_id).scalar()
    return current_docs < max_docs

def check_conversation_limit(db: Session, business_id: UUID) -> bool:
    """
    Checks if the business can start/continue a conversation based on the 30-day active customers logic.
    """
    ent = get_business_entitlements(db, business_id)
    max_convos = ent.get("max_conversations", 0)
    
    if max_convos == -1: # Unlimited
        return True
        
    # We define a 'conversation' conceptually as unique customers interacted with in the last 30 days
    # (In a full implementation, you'd calculate rolling 30-day active customers)
    from datetime import timezone
    thirty_days_ago = datetime.now(timezone.utc) - timedelta(days=30)
    current_convos = (
        db.query(func.count(func.distinct(Conversation.customer_id)))
        .filter(Conversation.business_id == business_id)
        .filter(Conversation.created_at >= thirty_days_ago)
        .scalar()
    )
    
    return current_convos < max_convos
