"""Meta webhook verification and durable delivery to the existing WhatsApp handlers."""
import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
from datetime import datetime, timedelta

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import tuple_
from sqlalchemy.orm import aliased
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.database import SessionLocal, engine
from app.models import MetaConnection, MetaInbox, Message
from app.routers import webhook
from app.services import meta_cloud

router = APIRouter(prefix="/api/webhooks/meta", tags=["Meta"])
logger = logging.getLogger(__name__)


@router.get("", response_class=PlainTextResponse)
def verify(request: Request):
    q = request.query_params
    if (not meta_cloud.ready() or q.get("hub.mode") != "subscribe" or not q.get("hub.challenge")
            or not hmac.compare_digest(q.get("hub.verify_token", "").encode(), settings.META_WEBHOOK_VERIFY_TOKEN.encode())):
        raise HTTPException(403, "Verification failed.")
    return PlainTextResponse(q["hub.challenge"], headers={"Cache-Control": "no-store"})


def normalize(business_id, value, outgoing):
    names = {c.get("wa_id"): (c.get("profile") or {}).get("name") for c in value.get("contacts", [])}
    messages = value.get("message_echoes", value.get("messages", [])) if outgoing else value.get("messages", [])
    for item in messages:
        contact = item.get("to" if outgoing else "from", "")
        kind = item.get("type")
        if kind in ("reaction", "system") or not re.fullmatch(r"[1-9][0-9]{6,14}", contact):
            continue
        text = (item.get("text") or {}).get("body") if kind == "text" else None
        if kind in ("image", "video", "document"):
            text = (item.get(kind) or {}).get("caption")
        sent = int(item["timestamp"])
        if not 0 < sent <= time.time() + 300:
            continue
        yield webhook.WhatsAppEvent(
            business_id=business_id, contact=contact, contact_name=names.get(contact),
            direction="outgoing" if outgoing else "incoming", message_id=item["id"],
            text=text or "[Attachment]", typed=bool(text), sent_at=sent
        )


def enqueue(db, data):
    directions = set()
    if data.get("object") != "whatsapp_business_account":
        return directions
    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            if change.get("field") not in ("messages", "smb_message_echoes"):
                continue
            value = change["value"]
            phone_id = (value.get("metadata") or {}).get("phone_number_id")
            link = db.query(MetaConnection).filter_by(
                waba=entry.get("id"), phone_id=phone_id, active=True
            ).first()
            if not link:
                continue
            for status in value.get("statuses", []):
                if status.get("status") == "failed":
                    code = (status.get("errors") or [{}])[0].get("code")
                    link.error_code = meta_cloud.GraphError(code).code
            for event in normalize(link.business_id, value, change["field"] == "smb_message_echoes"):
                key = webhook.external_id(event)
                if db.query(Message.id).filter_by(external_message_id=key).first():
                    continue
                try:
                    with db.begin_nested():
                        db.add(MetaInbox(id=key, outgoing=event.direction == "outgoing", generation=link.generation, payload=event.model_dump(mode="json")))
                        db.flush()
                    directions.add(event.direction == "outgoing")
                except IntegrityError:
                    if not db.get(MetaInbox, key):
                        raise


    return directions


def persist(raw):
    with SessionLocal() as db:
        directions = enqueue(db, json.loads(raw))
        db.commit()
        return directions


@router.post("")
async def incoming(request: Request, background: BackgroundTasks):
    if not meta_cloud.ready():
        raise HTTPException(503, "Meta integration disabled.")
    raw = await request.body()
    expected = "sha256=" + hmac.new(settings.META_APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode(), request.headers.get("x-hub-signature-256", "").encode()):
        raise HTTPException(403, "Invalid webhook signature.")
    try:
        directions = await asyncio.to_thread(persist, raw)
    except (KeyError, AttributeError, ValueError, TypeError, OverflowError):
        raise HTTPException(400, "Malformed event.") from None
    if directions:
        background.add_task(dispatch, directions)
    return {"ok": True}


def due_directions():
    with SessionLocal() as db:
        rows = db.query(MetaInbox.outgoing).filter(MetaInbox.available_at <= datetime.utcnow()).distinct()
        return {direction for direction, in rows}


async def recover_inbox():
    if meta_cloud.ready():
        await dispatch(await asyncio.to_thread(due_directions))


async def dispatch(directions):
    capacity = settings.DB_POOL_SIZE + settings.DB_MAX_OVERFLOW
    workers = min(settings.WHATSAPP_WORKERS, max(1, capacity - 1)) if engine.dialect.name == "postgresql" else 1
    await asyncio.gather(*(drain(direction, slot) for direction in directions
                           for slot in range(1 if direction else workers)))


# Only the server event loop touches this set. Separate workers let a phone
# reply pause the chat while the assistant is still generating its response.
_draining = set()


async def drain(outgoing=False, slot=0):
    worker = (outgoing, slot)
    if worker in _draining or not meta_cloud.ready():
        return
    _draining.add(worker)
    try:
        await asyncio.to_thread(run_batch, outgoing)
    finally:
        _draining.discard(worker)


def run_batch(outgoing):
    # Synchronous database calls and their sessions stay on this worker.
    asyncio.run(process_batch(outgoing))


def next_event(db, outgoing, now):
    # Include leased predecessors so a second worker cannot overtake a chat.
    # Phone replies use a separate lane so they can interrupt AI generation.
    older = aliased(MetaInbox)
    predecessor = db.query(older.id).filter(
        older.generation == MetaInbox.generation,
        older.outgoing == MetaInbox.outgoing,
        older.payload["contact"].as_string() == MetaInbox.payload["contact"].as_string(),
        tuple_(older.created_at, older.id) < tuple_(MetaInbox.created_at, MetaInbox.id),
    ).exists()
    return (db.query(MetaInbox)
            .filter(MetaInbox.outgoing == outgoing, MetaInbox.available_at <= now, ~predecessor)
            .order_by(MetaInbox.created_at, MetaInbox.id)
            .with_for_update(skip_locked=True).first())


async def process_batch(outgoing):
    for _ in range(50):
        with SessionLocal() as db:
            now = datetime.utcnow()
            row = next_event(db, outgoing, now)
            if row is None:
                return
            key, generation, payload = row.id, row.generation, row.payload
            attempt = row.attempts + 1
            claimed = db.query(MetaInbox).filter(
                MetaInbox.id == key, MetaInbox.generation == generation, MetaInbox.attempts == attempt - 1,
                MetaInbox.available_at <= now
            ).update({"available_at": now + timedelta(minutes=3), "attempts": MetaInbox.attempts + 1},
                     synchronize_session=False)
            db.commit()
            if not claimed:
                continue
            ctx = meta_cloud.source.set(generation)
            try:
                event = webhook.WhatsAppEvent.model_validate(payload)
                link = db.get(MetaConnection, event.business_id)
                if link and link.active and link.generation == generation:
                    db.info["inbox_claim"] = (key, generation, attempt)
                    db.info["reply_stage"] = payload.get("_reply_stage")
                    tasks = BackgroundTasks()
                    await webhook.process_event(event, tasks, db)
                    await tasks()
                db.query(MetaInbox).filter_by(id=key, generation=generation, attempts=attempt).delete()
                db.commit()
            except Exception as exc:
                db.rollback()
                logger.error("Meta inbox processing failed (%s)", type(exc).__name__)
            finally:
                meta_cloud.source.reset(ctx)
