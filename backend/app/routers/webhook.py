"""Receives WhatsApp messages from Meta and answers them with the AI agent."""
import logging
from time import monotonic
from datetime import datetime, timedelta, timezone
from typing import List, Literal, Optional, Tuple
from uuid import UUID

from fastapi import BackgroundTasks, HTTPException
from fastapi.concurrency import run_in_threadpool
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Business, Conversation, Document, Message, MetaInbox, PromotionConsent
from app.services.agent.actions import workspace_enabled
from app.services.agent import agent_graph
from app.services.agent.graph import Takeover, ModelUnavailable
from app.services.conversations import (
    add_agent_message, find_whatsapp_conversation, open_whatsapp_conversation, pause_ai, resume_ai
)
from app.services.documents import MARKER, MIME_TYPES, sent_documents
from app.services.leads import is_lead_contact, record_human_reply, send_alerts
from app.services.permissions import admit_customer
from app.services.pubsub import chat_pubsub
from app.services.whatsapp import WhatsAppError, send_whatsapp_document, send_whatsapp_message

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


def checkpoint(db, event, stage):
    """Persist with the caller's transaction. A reclaimed worker cannot advance the queue."""
    claim = db.info.get("inbox_claim")
    if not claim:
        return
    key, generation, attempt = claim
    payload = dict(event.model_dump(mode="json"), _reply_stage=stage)
    updated = db.query(MetaInbox).filter_by(id=key, generation=generation, attempts=attempt).update(
        {"payload": payload, "available_at": datetime.utcnow() + timedelta(minutes=3)},
        synchronize_session=False,
    )
    if not updated:
        raise RuntimeError("Inbox claim expired")


def needs_review(db, conversation, reason):
    db.refresh(conversation)
    if not conversation.is_ai_paused:
        business = str(conversation.business_id)
        pause_ai(conversation, reason)
        db.commit()
        chat_pubsub.publish(business, "refresh")


async def process_event(event: WhatsAppEvent, background: BackgroundTasks, db: Session):
    if not db.get(Business, event.business_id):
        raise HTTPException(status_code=404, detail="Business not found.")
    saved = db.query(Message).filter_by(external_message_id=external_id(event)).first()
    if saved:
        stage = db.info.get("reply_stage")
        if stage == "working":
            # Agent tools and Meta sends may already have run. Never repeat them blindly.
            needs_review(db, saved.conversation, "reply_unconfirmed")
        if stage != "pending":
            return {"status": "duplicate"}

    if event.direction == "outgoing":
        record_phone_reply(db, event)
    else:
        await handle_customer_message(db, event, saved)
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
        # Only a concurrent insert of this exact event is safe to acknowledge.
        # Let the inbox worker retry all other failed transactions.
        if db.query(Message.id).filter_by(external_message_id=external_id(event)).first():
            return False
        raise
    chat_pubsub.publish(str(event.business_id), "refresh")
    return True


def record_phone_reply(db: Session, event: WhatsAppEvent):
    """Saves what the owner typed on their phone and keeps the AI out of that chat for a while."""
    conversation = find_whatsapp_conversation(db, event.business_id, event.contact)
    if not conversation:
        return # A chat this workspace has never seen may well be private, so don't store it.
    # Replayed phone messages belong in history but must never shorten an active takeover.
    sent_at = datetime.utcfromtimestamp(event.sent_at)
    if not conversation.is_ai_paused or conversation.ai_pause_reason == "human_sending" or (
        conversation.ai_pause_reason == "phone_reply"
        and (conversation.ai_paused_at is None or sent_at > to_utc(conversation.ai_paused_at))
    ):
        pause_ai(conversation, "phone_reply", sent_at)
    record_human_reply(db, conversation, sent_at)
    save_event(db, conversation, event, sender="agent")


async def handle_customer_message(db: Session, event: WhatsAppEvent, saved=None):
    business_id = event.business_id
    now = datetime.utcnow()

    if saved:
        conversation, is_new = saved.conversation, False
        if conversation.status != "active":
            return
    else:
        conversation, is_new = open_whatsapp_conversation(db, business_id, event.contact, event.contact_name)
    conversation_id, customer_id = conversation.id, conversation.customer_id

    command = event.text.strip().casefold().rstrip("!.")
    if event.typed and command in {"join offers", "stop", "unsubscribe", "stop offers", "opt out"}:
        if not saved:
            db.add(PromotionConsent(
                business_id=business_id, phone=event.contact, allowed=command == "join offers",
                source="WhatsApp · " + command.upper(),
                recorded_at=datetime.fromtimestamp(event.sent_at, timezone.utc),
            ))
            save_event(db, conversation, event, sender="customer")
        return

    if is_new and event.owner_wrote_at:
        # The owner started this chat from their phone, so the customer is answering a person.
        pause_ai(conversation, "phone_reply", datetime.utcfromtimestamp(event.owner_wrote_at))
    if conversation.ai_pause_reason == "phone_reply" and now - to_utc(conversation.ai_paused_at) > PHONE_TAKEOVER:
        resume_ai(conversation)

    recent = db.query(Message).filter(Message.conversation_id == conversation_id)
    if saved:
        newer = recent.filter(Message.created_at > saved.created_at)
        if newer.first():
            if not newer.filter(Message.sender == "agent").first():
                needs_review(db, conversation, "reply_failed")
            return
        recent = recent.filter(Message.id != saved.id)
    history = recent.order_by(Message.created_at.desc()).limit(HISTORY_LENGTH).all()[::-1]
    messages = [
        HumanMessage(content=m.content) if m.sender == "customer" else AIMessage(content=m.content)
        # The AI would start writing these lines itself instead of sending files.
        for m in history if not m.content.startswith((MARKER, "[Delivery not confirmed]"))
    ]

    if not conversation.is_ai_paused:
        replies = recent.filter(Message.sender == "agent", Message.created_at >= now - LOOP_WINDOW).count()
        if replies >= LOOP_LIMIT:
            logger.warning(f"Pausing the AI in conversation {conversation_id}: {replies} replies in {LOOP_WINDOW}.")
            pause_ai(conversation, "possible_bot_loop")

    enabled = workspace_enabled(db, business_id)
    should_answer = (
        enabled and
        event.typed
        and not conversation.is_ai_paused
        and now - datetime.utcfromtimestamp(event.sent_at) <= MAX_REPLY_DELAY
        # People on the team answer the alerts they get, and they aren't customers.
        and not is_lead_contact(db, business_id, event.contact)
        and admit_customer(db, business_id, customer_id)
    )
    if not saved:
        if should_answer:
            checkpoint(db, event, "pending")
        if not save_event(db, conversation, event, sender="customer"):
            return
    if not should_answer:
        if saved and enabled and not conversation.is_ai_paused:
            needs_review(db, conversation, "reply_failed")
        return

    # A restart before this commit can safely resume generation. After it, the
    # agent may have placed an order, so only a person can resolve uncertainty.
    checkpoint(db, event, "working")
    db.commit()
    try:
        started = monotonic()
        reply, documents = await run_in_threadpool(
            ask_agent, messages + [HumanMessage(content=event.text)], business_id, customer_id, conversation_id
        )
        logger.info("WhatsApp agent completed in %.0f ms", (monotonic() - started) * 1000)
        document_failed = False
        for document in documents:
            db.refresh(conversation)
            if conversation.is_ai_paused or conversation.status != "active" or not workspace_enabled(db, business_id):
                return
            checkpoint(db, event, "working")
            db.commit()
            if not await deliver_document(db, conversation, event.contact, UUID(document["id"])):
                reply = f"{reply}\n\n{DOCUMENT_FAILED}".strip()
                document_failed = True
                break
        if not reply.strip():
            if not documents:
                needs_review(db, conversation, "reply_failed")
            else:
                checkpoint(db, event, "done")
                db.commit()
            return
        db.refresh(conversation)
        if conversation.is_ai_paused or conversation.status != "active" or not workspace_enabled(db, business_id):
            return
        if document_failed:
            pause_ai(conversation, "document_failed")
        checkpoint(db, event, "working")
        db.commit()
        try:
            sending = monotonic()
            sent = await send_whatsapp_message(business_id, event.contact, reply)
            logger.info("WhatsApp send accepted in %.0f ms", (monotonic() - sending) * 1000)
            checkpoint(db, event, "done")
            add_agent_message(db, conversation, reply, sent["id"])
        except WhatsAppError as e:
            logger.error(f"AI reply in conversation {conversation_id} wasn't confirmed: {e.detail}")
            needs_review(db, conversation, "reply_unconfirmed")
            add_agent_message(db, conversation, f"[Delivery not confirmed] {reply}")
    except Takeover:
        db.rollback()
    except ModelUnavailable:
        db.rollback()
        needs_review(db, conversation, "reply_failed")
    except Exception:
        db.rollback()
        needs_review(db, conversation, "reply_unconfirmed")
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


def ask_agent(messages: List[BaseMessage], business_id: UUID, customer_id: UUID, conversation_id: UUID) -> Tuple[str, List[dict]]:
    """The AI's reply, and the files to send with it."""
    result = agent_graph.invoke({
        "messages": messages,
        "business_id": str(business_id),
        "customer_id": str(customer_id),
        "conversation_id": str(conversation_id),
        "db_results": None,
        "vector_results": None,
        "next_action": None
    })
    return result["messages"][-1].content, sent_documents(result["messages"])
