from typing import Literal, Optional

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel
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
    status: Literal["unlinked", "starting", "scan", "linking", "linked", "reconnecting", "stopped"]
    reason: Optional[str] = None # why it is 'unlinked' or 'stopped', when there is something to explain
    qr: Optional[str] = None # image data URL, only while status is 'scan'
    phone: Optional[str] = None
    name: Optional[str] = None


@router.get("", response_model=WhatsAppStatus)
async def get_whatsapp_status(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Reports the link's state. Poll it while a QR code is on screen, because WhatsApp replaces the code every 20 seconds."""
    session = await whatsapp.get_session(current_user.business_id)
    if session["status"] == "linked":
        log_conversion_event(db, current_user.business_id, "WhatsApp Connected")
    return session


@router.post("/connect", response_model=WhatsAppStatus)
async def link_whatsapp(current_user: User = Depends(get_current_user)):
    """Asks WhatsApp for a QR code, or reconnects a phone that is already linked."""
    return await whatsapp.start_linking(current_user.business_id)


@router.delete("", response_model=WhatsAppStatus)
async def unlink_whatsapp(current_user: User = Depends(get_current_user)):
    """Logs out of WhatsApp and deletes the saved login. Also cancels a QR code that is waiting."""
    return await whatsapp.unlink(current_user.business_id)
