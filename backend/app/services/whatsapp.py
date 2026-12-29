"""WhatsApp Cloud API delivery for messages, documents and notifications."""
import asyncio
import re
from typing import Optional
from uuid import UUID

from fastapi import HTTPException

from app.services import meta_cloud


class WhatsAppError(HTTPException):
    """A failed WhatsApp request. `detail` is written for the business and safe to show. `code` is a stable error category."""

    def __init__(self, status_code: int, detail: str, code: str = "offline"):
        super().__init__(status_code, detail)
        self.code = code


def whatsapp_contact(value: Optional[str]) -> Optional[str]:
    """`value` in normalized form (digits with country code), or None if it is neither."""
    cleaned = re.sub(r"^whatsapp:|[\s()+.-]", "", value or "")
    return cleaned if re.fullmatch(r"[1-9][0-9]{6,14}", cleaned) else None


async def _cloud_send(business_id: UUID, to: str, **kwargs):
    link = await asyncio.to_thread(meta_cloud.connection, business_id)
    if not link or not link.active:
        raise WhatsAppError(409, "Connect WhatsApp with Meta before sending messages.", "not_linked")
    origin = meta_cloud.source.get()
    if origin is not None and origin != link.generation:
        raise WhatsAppError(409, "The WhatsApp connection changed.", "unconfirmed")
    try:
        return await meta_cloud.send(link, to, **kwargs)
    except meta_cloud.GraphError as error:
        raise WhatsAppError(502, error.detail, "unconfirmed") from None


async def send_whatsapp_message(business_id: UUID, to: str, text: str) -> dict:
    return await _cloud_send(business_id, to, text=text)


async def send_whatsapp_document(business_id: UUID, to: str, name: str, mime_type: str, content: bytes) -> dict:
    return await _cloud_send(business_id, to, document=(name, mime_type, content))
