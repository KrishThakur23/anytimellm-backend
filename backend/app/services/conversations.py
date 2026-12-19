"""Finding, pausing and notifying customer conversations."""
from datetime import datetime
from typing import Optional, Tuple
from uuid import UUID

from sqlalchemy.orm import Session

from app.models import Conversation, Customer, Message, Order
from app.services.analytics import log_conversion_event
from app.services.pubsub import chat_pubsub
from app.services.whatsapp import WhatsAppError, send_whatsapp_message, whatsapp_contact


def find_whatsapp_conversation(db: Session, business_id: UUID, contact: str) -> Optional[Conversation]:
    return (
        db.query(Conversation)
        .join(Customer, Conversation.customer_id == Customer.id)
        .filter(
            Conversation.business_id == business_id,
            Conversation.channel == "whatsapp",
            Conversation.status == "active",
            Customer.phone_number == contact
        )
        .first()
    )


def open_whatsapp_conversation(
    db: Session, business_id: UUID, contact: str, name: Optional[str] = None
) -> Tuple[Conversation, bool]:
    """Returns the active conversation with `contact` and whether it had to be created."""
    conversation = find_whatsapp_conversation(db, business_id, contact)
    if conversation:
        return conversation, False

    customer = (
        db.query(Customer)
        .filter(Customer.business_id == business_id, Customer.phone_number == contact)
        .first()
    )
    if not customer:
        customer = Customer(business_id=business_id, phone_number=contact, name=(name or "WhatsApp User")[:255])
        db.add(customer)
        db.flush()

    conversation = Conversation(business_id=business_id, customer_id=customer.id, channel="whatsapp", status="active")
    db.add(conversation)
    db.commit()
    log_conversion_event(db, business_id, "First Conversation")
    return conversation, True


def pause_ai(conversation: Conversation, reason: str, at: Optional[datetime] = None):
    conversation.is_ai_paused = True
    conversation.ai_pause_reason = reason
    conversation.ai_paused_at = at or datetime.utcnow()


def resume_ai(conversation: Conversation):
    conversation.is_ai_paused = False
    conversation.ai_pause_reason = None
    conversation.ai_paused_at = None


def add_agent_message(db: Session, conversation: Conversation, text: str, whatsapp_id: Optional[str] = None) -> Message:
    """Saves something said on the business's behalf and refreshes open dashboards."""
    business_id = conversation.business_id
    message = Message(
        conversation_id=conversation.id,
        sender="agent",
        content=text,
        external_message_id=f"{business_id}:{whatsapp_id}" if whatsapp_id else None
    )
    db.add(message)
    db.commit()
    chat_pubsub.publish(str(business_id), "refresh")
    return message


async def notify_order_customer(db: Session, order: Order, text: str) -> Optional[str]:
    """Tells the customer about their order on WhatsApp. Returns None once sent, or why it couldn't be."""
    latest = (
        db.query(Conversation)
        .filter(Conversation.customer_id == order.customer_id)
        .order_by(Conversation.created_at.desc())
        .first()
    )
    if latest and latest.channel not in ("whatsapp", "web"):
        return "This customer wrote to you on a channel that is no longer connected."
    contact = whatsapp_contact(order.customer.phone_number)
    if not contact:
        return "This customer has no phone number on file."

    try:
        # Web chat visitors type their own number, so check it before messaging it.
        is_known = latest is not None and latest.channel == "whatsapp"
        sent = await send_whatsapp_message(order.business_id, contact, text, verify=not is_known)
    except WhatsAppError as e:
        return e.detail
    conversation, _ = open_whatsapp_conversation(db, order.business_id, sent["contact"], order.customer.name)
    add_agent_message(db, conversation, text, sent["id"])
    return None
