import time
from datetime import datetime, timedelta
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field
from fastapi import HTTPException, Request
from sqlalchemy.exc import IntegrityError
from app.rate_limits import limiter
from app.config import settings
from app.models import MetaConnection, MetaInbox, WhatsAppAudience
from app.services import meta_cloud
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User
from app.services import whatsapp
from app.services.analytics import log_conversion_event
from app.services.security import get_current_user


def prevent_caching(response: Response):
    """Anyone holding a live QR code can link to the workspace, so it must not be stored along the way."""
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(
    prefix="/api/integrations/whatsapp",
    tags=["WhatsApp Linking"],
    dependencies=[Depends(prevent_caching)]
)


class WhatsAppStatus(BaseModel):
    provider: Optional[str] = None
    diagnostic: Optional[str] = None
    status: Literal["unlinked", "starting", "scan", "linking", "linked", "reconnecting", "stopped"]
    reason: Optional[str] = None # why it is 'unlinked' or 'stopped', when there is something to explain
    qr: Optional[str] = None # image data URL, only while status is 'scan'
    phone: Optional[str] = None
    name: Optional[str] = None


@router.get("", response_model=WhatsAppStatus, response_model_exclude_unset=True)
async def get_whatsapp_status(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Reports the link's state. Poll it while a QR code is on screen, because WhatsApp replaces the code every 20 seconds."""
    link = db.get(MetaConnection, current_user.business_id)
    if link:
        return meta_cloud.status(link)
    session = await whatsapp.get_session(current_user.business_id)
    if session["status"] == "linked":
        log_conversion_event(db, current_user.business_id, "WhatsApp Connected")
    return session


@router.post("/connect", response_model=WhatsAppStatus, response_model_exclude_unset=True)
async def link_whatsapp(current_user: User = Depends(get_current_user)):
    """Asks WhatsApp for a QR code, or reconnects a phone that is already linked."""
    if meta_cloud.connection(current_user.business_id):
        raise HTTPException(409, "Disconnect Meta first.")
    return await whatsapp.start_linking(current_user.business_id)


@router.delete("", response_model=WhatsAppStatus, response_model_exclude_unset=True)
async def unlink_whatsapp(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Logs out of WhatsApp and deletes the saved login. Also cancels a QR code that is waiting."""
    business_id = current_user.business_id
    link = db.get(MetaConnection, business_id)
    if link:
        owner(current_user)
        phone, generation = link.phone, link.generation
        now = datetime.utcnow()
        claimed = db.query(MetaConnection).filter(
            MetaConnection.generation == generation,
            (MetaConnection.busy_until.is_(None) | (MetaConnection.busy_until < now))
        ).update({"active": False, "busy_until": now + timedelta(minutes=1)}, synchronize_session=False)
        if not claimed:
            raise HTTPException(409, "This connection is being updated. Try again shortly.")
        db.commit()
        await reserve(business_id, phone, remove=True)
        db.query(MetaInbox).filter_by(generation=generation).delete()
        db.query(MetaConnection).filter_by(generation=generation).delete()
        db.commit()
        return {"status": "unlinked", "phone": None, "reason": None, "name": None, "qr": None}
    return await whatsapp.unlink(business_id)


class MetaSignup(BaseModel):
    code: str = Field(min_length=1, max_length=4096, repr=False)
    waba_id: str = Field(pattern=r"^[0-9]{1,32}$")
    phone_number_id: str = Field(pattern=r"^[0-9]{1,32}$")


def owner(user):
    if user.role != "owner":
        raise HTTPException(403, "Only the workspace owner can manage Meta connections.")


@router.get("/meta/config")
def meta_config(current_user: User = Depends(get_current_user)):
    if not meta_cloud.ready() or current_user.role != "owner":
        return {"enabled": False}
    return {"enabled": True, "appId": settings.META_APP_ID, "configId": settings.META_CONFIG_ID,
            "version": settings.META_GRAPH_VERSION, "signupVersion": settings.META_SIGNUP_VERSION}


async def reserve(business_id, phone, remove=False):
    result = await whatsapp._call("DELETE" if remove else "PUT", business_id, "/cloud", json={"phone": phone})
    if result.get("ok") is not True:
        raise HTTPException(503, "Update the WhatsApp gateway before connecting Meta.")


@router.post("/meta")
@limiter.limit("10/minute")
async def finish_meta(request: Request, payload: MetaSignup, current_user: User = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    owner(current_user)
    if not meta_cloud.ready():
        raise HTTPException(503, "Meta signup is disabled.")
    business_id = current_user.business_id
    if db.get(MetaConnection, business_id):
        raise HTTPException(409, "Disconnect the previous Meta connection first.")
    db.rollback()
    key = meta_cloud.cipher()
    token, phone, name = await meta_cloud.identify(payload.code, payload.waba_id, payload.phone_number_id)
    link = MetaConnection(busy_until=datetime.utcnow() + timedelta(minutes=3),
                          business_id=business_id, phone=phone, name=name, phone_id=payload.phone_number_id,
                          waba=payload.waba_id, encrypted_token=key.encrypt(token.encode()).decode())
    db.add(link)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "This workspace, account or phone number is already connected.") from None
    generation = link.generation
    db.rollback()
    reserved = False
    try:
        await reserve(business_id, phone)
        reserved = True
        result = await meta_cloud.graph("POST", f"{payload.waba_id}/subscribed_apps", token)
        if result.get("success") is not True:
            raise meta_cloud.GraphError(None)
        if not db.query(MetaConnection).filter_by(generation=generation).update({"active": True, "busy_until": None}):
            raise HTTPException(409, "Connection cancelled.")
        db.commit()
    except Exception:
        db.rollback()
        if reserved:
            await reserve(business_id, phone, remove=True)
        db.query(MetaConnection).filter_by(generation=generation).delete()
        db.commit()
        raise
    return meta_cloud.status(db.get(MetaConnection, business_id))


class AudienceChoice(BaseModel):
    mode: Literal["test", "live"]
    tester: Optional[str] = Field(default=None, pattern=r"^\+[1-9][0-9]{6,14}$")
    confirm_live: bool = False


@router.get("/audience")
def audience(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rule = db.get(WhatsAppAudience, current_user.business_id)
    tester = rule.tester if rule else None
    can_edit = current_user.role == "owner"
    return {"mode": "test" if tester else "live", "canEdit": can_edit,
            "tester": "+" + tester if tester and can_edit else None}


@router.put("/audience")
def change_audience(payload: AudienceChoice, current_user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    owner(current_user)
    if payload.mode == "test" and not payload.tester:
        raise HTTPException(422, "Enter the tester's WhatsApp number with its country code.")
    if payload.mode == "live" and (not payload.confirm_live or payload.tester):
        raise HTTPException(422, "Confirm that all customers can receive replies.")
    rule = db.get(WhatsAppAudience, current_user.business_id, with_for_update=True)
    if not rule:
        rule = WhatsAppAudience(business_id=current_user.business_id)
        db.add(rule)
    tester = payload.tester[1:] if payload.mode == "test" else None
    if rule.tester and rule.tester != tester:
        rule.ignore_through = int(time.time())
    rule.tester = tester
    db.commit()
    return audience(current_user, db)
