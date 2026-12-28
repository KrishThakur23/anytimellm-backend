"""Leads: who on the team gets one, and telling them on WhatsApp."""
import logging
from datetime import datetime, timedelta
from typing import List, Optional
from uuid import UUID

from sqlalchemy import func, update
from sqlalchemy.orm import Session

from app.services.calendar import local_now
from app.database import SessionLocal
from app.models import Business, Conversation, Customer, Lead, LeadContact
from app.services.whatsapp import WhatsAppError, send_whatsapp_message, whatsapp_contact

logger = logging.getLogger(__name__)

# A customer who comes back within this time is still the same lead.
SAME_LEAD = timedelta(days=7)
RETRY_AFTER = [timedelta(minutes=m) for m in (2, 10, 60, 360)]
# Long enough that a second worker can't take over an alert that is still being sent.
CLAIM = timedelta(minutes=5)
# Trying again won't help, or might send the alert twice.
FINAL = ("not_on_whatsapp", "bad_contact", "unconfirmed")


def rupees(value) -> str:
    """1250000 becomes ₹12,50,000."""
    digits = str(round(value))
    head, tail = digits[:-3], digits[-3:]
    groups = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return "₹" + ",".join(groups + [tail])


def choose_contact(db: Session, business_id: UUID, value: Optional[float]) -> Optional[LeadContact]:
    """The contact with the highest starting amount the lead reaches. Contacts with the same amount take turns."""
    contacts: List[LeadContact] = (
        db.query(LeadContact).filter(LeadContact.business_id == business_id, LeadContact.min_value <= (value or 0)).all()
    )
    if not contacts:
        return None
    top = max(contact.min_value for contact in contacts)
    last_lead = dict(
        db.query(Lead.assigned_phone, func.max(Lead.created_at))
        .filter(Lead.business_id == business_id, Lead.assigned_phone.isnot(None))
        .group_by(Lead.assigned_phone)
        .all()
    )
    never = datetime.min
    return min(
        (contact for contact in contacts if contact.min_value == top),
        key=lambda contact: ((last_lead.get(contact.phone) or never).replace(tzinfo=None), contact.name)
    )


def set_stage(db: Session, lead: Lead, stage: str):
    if stage == lead.status:
        return
    previous = lead.status
    lead.status = stage
    if stage in ("won", "lost"):
        lead.follow_up_on = lead.next_alert_at = None
        lead.auto_follow_up = False
    elif lead.auto_follow_up or previous in ("won", "lost"):
        today = local_now(db.get(Business, lead.business_id)).date()
        lead.follow_up_on = today + timedelta(days=2 if stage == "contacted" else 0)
        lead.auto_follow_up = True


def record_human_reply(db: Session, conversation: Conversation, sent_at=None):
    """Update only the latest enquiry, in the same transaction as the human message."""
    lead = db.query(Lead).filter(
        Lead.business_id == conversation.business_id, Lead.customer_id == conversation.customer_id
    ).order_by(Lead.created_at.desc(), Lead.id.desc()).with_for_update().first()
    if not lead or lead.status != "new":
        return
    # Phone events use whole seconds and may arrive out of order after a reconnect.
    if sent_at and sent_at < lead.created_at.replace(tzinfo=None, microsecond=0):
        return
    set_stage(db, lead, "contacted")


def save_lead(db: Session, business_id: UUID, customer_id: UUID, interest: str, value: Optional[float]) -> Lead:
    now = datetime.utcnow()
    # Makes a second message from the same customer wait, so that one lead isn't saved twice.
    customer = db.query(Customer.id).filter(
        Customer.id == customer_id, Customer.business_id == business_id
    ).with_for_update().first()
    if not customer:
        raise ValueError("Customer does not belong to this workspace.")
    lead = (
        db.query(Lead)
        .filter(Lead.business_id == business_id, Lead.customer_id == customer_id, Lead.status.in_(("new", "contacted")), Lead.created_at >= now - SAME_LEAD)
        .order_by(Lead.created_at.desc())
        .first()
    )
    is_new = lead is None
    if is_new:
        lead = Lead(business_id=business_id, customer_id=customer_id, status="new", created_at=now,
                    auto_follow_up=True, follow_up_on=local_now(db.get(Business, business_id)).date())
        db.add(lead)
    lead.interest = interest.strip()[:1000]
    previous, lead.value = lead.value, value if value is not None else lead.value

    if is_new or (lead.status == "new" and lead.value != previous):
        contact = choose_contact(db, business_id, lead.value)
        # An update only goes to someone else when the lead now belongs to them.
        current = db.query(LeadContact).filter(
            LeadContact.business_id == business_id, LeadContact.phone == lead.assigned_phone
        ).first()
        if contact and (not current or current.min_value != contact.min_value):
            assign(db, lead, contact)
    db.commit()
    return lead


def assign(db: Session, lead: Lead, contact: LeadContact):
    lead.assigned_name, lead.assigned_phone = contact.name, contact.phone
    lead.alerted_at, lead.alert_error, lead.alert_attempts = None, None, 0
    # Anyone can open the web chat and type anything, so it must not be able to message the team.
    on_whatsapp = db.query(Conversation.id).filter(
        Conversation.customer_id == lead.customer_id, Conversation.channel == "whatsapp"
    ).first()
    if on_whatsapp:
        lead.next_alert_at = datetime.utcnow()
    else:
        lead.next_alert_at = None
        lead.alert_error = "Leads from web chat are listed here but not sent on WhatsApp."


def alert_text(lead: Lead, business: Business) -> str:
    customer = lead.customer
    lines = [f"New lead for {business.name}", f"Customer: {customer.name or 'Unknown'}"]
    phone = whatsapp_contact(customer.phone_number)
    if phone and phone.isdigit():
        lines.append(f"WhatsApp: https://wa.me/{phone}")
    else:
        lines.append("Their number is hidden, so reply from the business's own WhatsApp.")
    lines.append(f"Interested in: {lead.interest}")
    if lead.value is not None:
        lines.append(f"Worth about: {rupees(lead.value)}")
    return "\n".join(lines)


async def send_alerts(business_id: Optional[UUID] = None):
    """Sends every alert that is due. Runs each minute, and for one business right after a chat."""
    db = SessionLocal()
    try:
        now = datetime.utcnow()
        due = db.query(Lead.id).filter(Lead.next_alert_at <= now)
        if business_id:
            due = due.filter(Lead.business_id == business_id)
        for (lead_id,) in due.order_by(Lead.next_alert_at).limit(100).all():
            # Only one worker wins this update, so nobody is told twice.
            claimed = db.execute(
                update(Lead)
                .where(Lead.id == lead_id, Lead.status.in_(("new", "contacted")), Lead.next_alert_at <= now)
                .values(next_alert_at=now + CLAIM, alert_attempts=Lead.alert_attempts + 1)
                .execution_options(synchronize_session=False)
            ).rowcount
            db.commit()
            if claimed:
                try:
                    await send_alert(db, db.get(Lead, lead_id))
                except Exception:
                    db.rollback()
                    logger.exception(f"Could not send the alert for lead {lead_id}")
    finally:
        db.close()


async def send_alert(db: Session, lead: Lead):
    if lead.status in ("won", "lost"):
        return
    business_id, phone = lead.business_id, lead.assigned_phone
    text = alert_text(lead, db.get(Business, business_id))
    attempt = lead.alert_attempts
    db.commit() # gives the database connection back during the send
    try:
        sent = await send_whatsapp_message(business_id, phone, text, verify=True)
    except WhatsAppError as e:
        db.refresh(lead)
        if lead.assigned_phone == phone and lead.status not in ("won", "lost"): # it may have been passed on to someone else meanwhile
            lead.alert_error = str(e.detail)[:255]
            can_retry = e.code not in FINAL and attempt <= len(RETRY_AFTER)
            lead.next_alert_at = datetime.utcnow() + RETRY_AFTER[attempt - 1] if can_retry else None
        db.commit()
        return

    # WhatsApp's own version of the number is the one that replies will come from.
    db.query(LeadContact).filter(LeadContact.business_id == business_id, LeadContact.phone == phone).update(
        {"phone": sent["contact"]}, synchronize_session=False
    )
    db.refresh(lead)
    if lead.assigned_phone == phone:
        lead.assigned_phone = sent["contact"]
        lead.alerted_at, lead.alert_error, lead.next_alert_at = datetime.utcnow(), None, None
    db.commit()


def is_lead_contact(db: Session, business_id: UUID, phone: str) -> bool:
    return db.query(LeadContact.id).filter(LeadContact.business_id == business_id, LeadContact.phone == phone).first() is not None
