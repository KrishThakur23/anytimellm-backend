"""Meta webhook verification and durable delivery to the existing WhatsApp handlers."""
import hashlib
import hmac
import json
import logging
import re
import time
from datetime import datetime, timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db, SessionLocal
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
    if data.get("object") != "whatsapp_business_account":
        return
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
                if not webhook.accepts_event(db, event):
                    continue
                key = webhook.external_id(event)
                if db.query(Message.id).filter_by(external_message_id=key).first():
                    continue
                try:
                    with db.begin_nested():
                        db.add(MetaInbox(id=key, outgoing=event.direction == "outgoing", generation=link.generation, payload=event.model_dump(mode="json")))
                        db.flush()
                except IntegrityError:
                    if not db.get(MetaInbox, key):
                        raise


@router.post("")
async def incoming(request: Request, background: BackgroundTasks, db: Session = Depends(get_db)):
    if not meta_cloud.ready():
        raise HTTPException(503, "Meta integration disabled.")
    raw = await request.body()
    expected = "sha256=" + hmac.new(settings.META_APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode(), request.headers.get("x-hub-signature-256", "").encode()):
        raise HTTPException(403, "Invalid webhook signature.")
    try:
        enqueue(db, json.loads(raw))
    except (KeyError, AttributeError, ValueError, TypeError, OverflowError):
        db.rollback()
        raise HTTPException(400, "Malformed event.") from None
    db.commit()
    background.add_task(drain, True)
    background.add_task(drain)
    return {"ok": True}


# Claim in SQL before processing. A crashed worker's lease expires on its own.
# Phone replies must pause conversations even while an AI request is running.
_draining = set()


async def drain(outgoing=False):
    if outgoing in _draining or not meta_cloud.ready():
        return
    _draining.add(outgoing)
    try:
        for _ in range(50):
            with SessionLocal() as db:
                now = datetime.utcnow()
                row = db.query(MetaInbox).filter_by(outgoing=outgoing).filter(MetaInbox.available_at <= now).order_by(MetaInbox.created_at).first()
                if row is None:
                    return
                key, generation, payload = row.id, row.generation, row.payload
                claimed = db.query(MetaInbox).filter(
                    MetaInbox.id == key, MetaInbox.available_at <= now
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
                        tasks = BackgroundTasks()
                        await webhook.process_event(event, tasks, db)
                        await tasks()
                    db.query(MetaInbox).filter_by(id=key, generation=generation).delete()
                    db.commit()
                except Exception as exc:
                    db.rollback()
                    logger.error("Meta inbox processing failed (%s)", type(exc).__name__)
                finally:
                    meta_cloud.source.reset(ctx)
    finally:
        _draining.discard(outgoing)
