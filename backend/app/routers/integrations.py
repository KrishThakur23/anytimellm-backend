from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field
from fastapi import HTTPException, Request
from sqlalchemy.exc import IntegrityError
from app.rate_limits import limiter
from app.config import settings
from app.models import MetaConnection, MetaInbox, Conversation
from app.services.pubsub import chat_pubsub
from app.services import meta_cloud
from sqlalchemy.orm import Session

from app.database import request_db
from app.models import User
from app.services.analytics import log_conversion_event
from app.services.security import get_current_user


def prevent_caching(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(
    prefix="/api/integrations/whatsapp",
    tags=["WhatsApp Linking"],
    dependencies=[Depends(prevent_caching)]
)


@router.get("")
def get_whatsapp_status(current_user: User = Depends(get_current_user), db: Session = request_db):
    link = db.get(MetaConnection, current_user.business_id)
    return meta_cloud.status(link) if link else {"status": "unlinked"}


def archive_chats(db, business_id):
    # Never reuse a previous number's threads for a newly connected number.
    db.query(Conversation).filter_by(business_id=business_id, channel="whatsapp").update(
        {"channel": "whatsapp_archived", "status": "closed", "pending_action": None}
    )


@router.delete("")
def unlink_whatsapp(current_user: User = Depends(get_current_user), db: Session = request_db):
    owner(current_user)
    link = db.get(MetaConnection, current_user.business_id, with_for_update=True)
    if link:
        if link.busy_until and link.busy_until > datetime.utcnow():
            raise HTTPException(409, "Signup is in progress. Try again shortly.")
        db.query(MetaInbox).filter_by(generation=link.generation).delete()
        business_id = link.business_id
        archive_chats(db, business_id)
        db.delete(link)
        db.commit()
        chat_pubsub.publish(str(business_id), "refresh")
    return {"status": "unlinked"}


class MetaSignup(BaseModel):
    code: str = Field(min_length=1, max_length=4096, repr=False)
    waba_id: str = Field(pattern=r"^[0-9]{1,32}$")
    phone_number_id: str = Field(pattern=r"^[0-9]{1,32}$")


def owner(user):
    if user.role != "owner":
        raise HTTPException(403, "Only the workspace owner can manage Meta connections.")


@router.get("/meta/config")
def meta_config(current_user: User = Depends(get_current_user)):
    if meta_cloud.staging() and (not meta_cloud.ready() or
            str(current_user.business_id) != settings.META_STAGING_BUSINESS_ID):
        return {"enabled": False, "staging": True}
    if not meta_cloud.ready() or current_user.role != "owner":
        return {"enabled": False}
    return {"enabled": True, "staging": meta_cloud.staging(), "appId": settings.META_APP_ID, "configId": settings.META_CONFIG_ID,
            "version": settings.META_GRAPH_VERSION, "signupVersion": settings.META_SIGNUP_VERSION}


@router.post("/meta")
@limiter.limit("10/minute")
async def finish_meta(request: Request, payload: MetaSignup, current_user: User = Depends(get_current_user),
                      db: Session = request_db):
    owner(current_user)
    if not meta_cloud.ready():
        raise HTTPException(503, "Meta signup is disabled.")
    business_id = current_user.business_id
    if not meta_cloud.permitted(business_id, payload.waba_id, payload.phone_number_id):
        raise HTTPException(403, "Only the designated test workspace and WhatsApp number can connect on staging.")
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
        db.flush()
        archive_chats(db, business_id)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "This workspace, account or phone number is already connected.") from None
    generation = link.generation
    db.rollback()
    try:
        await meta_cloud.subscribe(business_id, payload.waba_id, payload.phone_number_id, token)
        if not db.query(MetaConnection).filter_by(generation=generation).update({"active": True, "busy_until": None}):
            raise HTTPException(409, "Connection cancelled.")
        from app.services.permissions import check_subscription_expiry
        check_subscription_expiry(db, business_id)
        db.commit()
    except Exception:
        db.rollback()
        db.query(MetaConnection).filter_by(generation=generation).delete()
        db.commit()
        raise
    log_conversion_event(db, business_id, "WhatsApp Connected")
    return meta_cloud.status(db.get(MetaConnection, business_id))
