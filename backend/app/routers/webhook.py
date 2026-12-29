"""Receives WhatsApp messages from the gateway and answers them with the AI agent."""
import hmac
import logging
from datetime import datetime, timedelta, timezone
from typing import List, Literal, Optional, Tuple
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException
from fastapi.concurrency import run_in_threadpool
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.services import meta_cloud
from app.models import MetaConnection
from app.database import get_db
from app.models import Business, Conversation, Document, Message
from app.services.agent import agent_graph
from app.services.conversations import (
    add_agent_message, find_whatsapp_conversation, open_whatsapp_conversation, pause_ai, resume_ai
)
from app.services.documents import MARKER, MIME_TYPES, sent_documents
from app.services.leads import is_lead_contact, record_human_reply, send_alerts
from app.services.permissions import check_can_use_bot, check_conversation_limit
from app.services.pubsub import chat_pubsub
from app.services.whatsapp import accepts_event, WhatsAppError, send_whatsapp_document, send_whatsapp_message

logger = logging.getLogger(__name__)

# Replying from the phone pauses the AI in that chat for this long, since a phone has no "resume" button.
PHONE_TAKEOVER = timedelta(hours=1)
# Messages that waited longer than this, after an outage, are left for a person. A late automatic answer can do harm.
MAX_REPLY_DELAY = timedelta(minutes=15)
# More AI replies than this in one chat means the other side is probably a bot as well.
LOOP_LIMIT = 20
LOOP_WINDOW = timedelta(minutes=10)
HISTORY_LENGTH = 15
# WhatsApp's times are whole seconds, too coarse to order a live chat, so they are only used past this delay.
LIVE = timedelta(minutes=1)
DOCUMENT_FAILED = "Sorry, I had trouble sending the file. Someone from our team will get it to you."


def require_gateway(authorization: str = Header(default="")):
    if not settings.WHATSAPP_GATEWAY_TOKEN:
        raise HTTPException(status_code=503, detail="WhatsApp linking isn't set up on this server.")
    if not hmac.compare_digest(authorization.encode(), f"Bearer {settings.WHATSAPP_GATEWAY_TOKEN}".encode()):
        raise HTTPException(status_code=401, detail="Invalid gateway token.")


router = APIRouter(
    prefix="/api/webhooks/whatsapp",
    tags=["WhatsApp Gateway Events"],
    dependencies=[Depends(require_gateway)]
)


class WhatsAppEvent(BaseModel):
    business_id: UUID
    message_id: str = Field(min_length=1, max_length=200)
    direction: Literal["incoming", "outgoing"] # 'outgoing' is the owner writing from their phone
    contact: str = Field(min_length=1, max_length=50)
    contact_name: Optional[str] = None
    text: str = Field(min_length=1)
    typed: bool = True # False for a voice note or photo without words, which the AI can't read
    sent_at: int
    owner_wrote_at: Optional[int] = None # when the owner last wrote to this contact from their phone


@router.post("/events")
async def receive_whatsapp_event(event: WhatsAppEvent, background: BackgroundTasks, db: Session = Depends(get_db)):
    """Handles one WhatsApp message. The gateway retries server errors, so only fail before the message is saved."""
    if db.get(MetaConnection, event.business_id):
        raise HTTPException(409, "This workspace is connected through Meta.")
    ctx = meta_cloud.source.set("qr")
    try:
        return await process_event(event, background, db)
    finally:
        meta_cloud.source.reset(ctx)


async def process_event(event: WhatsAppEvent, background: BackgroundTasks, db: Session):
    if not accepts_event(db, event):
        return {"status": "ignored"}
    if not db.get(Business, event.business_id):
        raise HTTPException(status_code=404, detail="Business not found.")
    if db.query(Message.id).filter(Message.external_message_id == external_id(event)).first():
        return {"status": "duplicate"}

    if event.direction == "outgoing":
        record_phone_reply(db, event)
    else:
        await handle_customer_message(db, event)
        background.add_task(send_alerts, event.business_id) # afterwards, so that it doesn't hold up the chat
    return {"status": "ok"}


def external_id(event: WhatsAppEvent) -> str:
    # Two businesses messaging each other both see the same WhatsApp ID, so it isn't unique by itself.
    return f"{event.business_id}:{event.message_id}"


def to_utc(value: datetime) -> datetime:
    """Postgres returns timestamps with a zone and SQLite without one. This gives naive UTC for both."""
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def save_event(db: Session, conversation: Conversation, event: WhatsAppEvent, sender: str) -> bool:
    """Saves the message with any other pending changes. Returns False if it was already there."""
    now = datetime.utcnow()
    sent_at = datetime.utcfromtimestamp(event.sent_at)
    db.add(Message(
        conversation_id=conversation.id,
        sender=sender,
        content=event.text,
        external_message_id=external_id(event),
        created_at=sent_at if now - sent_at > LIVE else now
    ))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return False
    chat_pubsub.publish(str(event.business_id), "refresh")
    return True


def record_phone_reply(db: Session, event: WhatsAppEvent):
    """Saves what the owner typed on their phone and keeps the AI out of that chat for a while."""
    conversation = find_whatsapp_conversation(db, event.business_id, event.contact)
    if not conversation:
        return # A chat this workspace has never seen may well be private, so don't store it.
    # Replayed phone messages belong in history but must never shorten an active takeover.
    sent_at = datetime.utcfromtimestamp(event.sent_at)
    if not conversation.is_ai_paused or (
        conversation.ai_pause_reason == "phone_reply"
        and (conversation.ai_paused_at is None or sent_at > to_utc(conversation.ai_paused_at))
    ):
        pause_ai(conversation, "phone_reply", sent_at)
    record_human_reply(db, conversation, sent_at)
    save_event(db, conversation, event, sender="agent")


async def handle_customer_message(db: Session, event: WhatsAppEvent):
    business_id = event.business_id
    now = datetime.utcnow()

    conversation, is_new = open_whatsapp_conversation(db, business_id, event.contact, event.contact_name)
    conversation_id, customer_id = conversation.id, conversation.customer_id

    if is_new and event.owner_wrote_at:
        # The owner started this chat from their phone, so the customer is answering a person.
        pause_ai(conversation, "phone_reply", datetime.utcfromtimestamp(event.owner_wrote_at))
    if conversation.ai_pause_reason == "phone_reply" and now - to_utc(conversation.ai_paused_at) > PHONE_TAKEOVER:
        resume_ai(conversation)

    recent = db.query(Message).filter(Message.conversation_id == conversation_id)
    history = recent.order_by(Message.created_at.desc()).limit(HISTORY_LENGTH).all()[::-1]
    messages = [
        HumanMessage(content=m.content) if m.sender == "customer" else AIMessage(content=m.content)
        # The AI would start writing these lines itself instead of sending files.
        for m in history if not m.content.startswith(MARKER)
    ]

    if not conversation.is_ai_paused:
        replies = recent.filter(Message.sender == "agent", Message.created_at >= now - LOOP_WINDOW).count()
        if replies >= LOOP_LIMIT:
            logger.warning(f"Pausing the AI in conversation {conversation_id}: {replies} replies in {LOOP_WINDOW}.")
            pause_ai(conversation, "possible_bot_loop")

    should_answer = (
        event.typed
        and not conversation.is_ai_paused
        and now - datetime.utcfromtimestamp(event.sent_at) <= MAX_REPLY_DELAY
        # People on the team answer the alerts they get, and they aren't customers.
        and not is_lead_contact(db, business_id, event.contact)
        and check_can_use_bot(db, business_id)
        and check_conversation_limit(db, business_id)
    )
    # Saving last also hands the database connection back before the slow AI call.
    if not save_event(db, conversation, event, sender="customer") or not should_answer:
        return

    # The message is safe now. Failing from here on would only make the gateway send a duplicate.
    try:
        reply, documents = await run_in_threadpool(
            ask_agent, messages + [HumanMessage(content=event.text)], business_id, customer_id
        )
        db.refresh(conversation)
        if conversation.is_ai_paused:
            return # Someone took over while the AI was thinking.
        for document in documents:
            if not await deliver_document(db, conversation, event.contact, UUID(document["id"])):
                reply = f"{reply}\n\n{DOCUMENT_FAILED}".strip()
                pause_ai(conversation, "document_failed")
                break
        if not reply.strip():
            return
        db.commit()
        try:
            sent = await send_whatsapp_message(business_id, event.contact, reply)
            add_agent_message(db, conversation, reply, sent["id"])
        except WhatsAppError as e:
            logger.error(f"AI reply in conversation {conversation_id} wasn't confirmed: {e.detail}")
            add_agent_message(db, conversation, f"[Delivery not confirmed] {reply}")
    except Exception:
        db.rollback()
        logger.exception(f"Could not answer a WhatsApp message in conversation {conversation_id}")


async def deliver_document(db: Session, conversation: Conversation, contact: str, document_id: UUID) -> bool:
    document = db.get(Document, document_id)
    if not document or not document.is_shared or not document.file:
        return False # the owner withdrew it in the last few seconds
    name, kind, content = document.file_name, document.file_type, document.file.content
    business_id, conversation_id = conversation.business_id, conversation.id
    db.commit()
    try:
        sent = await send_whatsapp_document(business_id, contact, name, MIME_TYPES[kind], content)
    except WhatsAppError as e:
        logger.error(f"A document in conversation {conversation_id} wasn't confirmed: {e.detail}")
        add_agent_message(db, conversation, f"{MARKER}{name} [Delivery not confirmed]")
        return False
    add_agent_message(db, conversation, f"{MARKER}{name}", sent["id"])
    return True


def ask_agent(messages: List[BaseMessage], business_id: UUID, customer_id: UUID) -> Tuple[str, List[dict]]:
    """The AI's reply, and the files to send with it."""
    result = agent_graph.invoke({
        "messages": messages,
        "business_id": str(business_id),
        "customer_id": str(customer_id),
        "db_results": None,
        "vector_results": None,
        "next_action": None
    })
    return result["messages"][-1].content, sent_documents(result["messages"])
