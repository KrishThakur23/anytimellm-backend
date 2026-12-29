"""Client for the WhatsApp gateway (whatsapp-gateway/), the service that holds each business's linked session."""
import logging
import re
from typing import Optional
from urllib.parse import quote
from uuid import UUID

import httpx
from fastapi import HTTPException

from app.config import settings
from app.services import meta_cloud
from app.database import SessionLocal
from app.models import WhatsAppAudience

logger = logging.getLogger(__name__)

# The gateway gives up on a send after 40 seconds, so this always leaves time to hear its answer.
TIMEOUT_SECONDS = 45
# Files have to be uploaded to WhatsApp first, so the gateway allows two minutes for them.
DOCUMENT_TIMEOUT_SECONDS = 135


class WhatsAppError(HTTPException):
    """A failed WhatsApp request. `detail` is written for the business and safe to show. `code` is the gateway's."""

    def __init__(self, status_code: int, detail: str, code: str = "offline"):
        super().__init__(status_code, detail)
        self.code = code


def whatsapp_contact(value: Optional[str]) -> Optional[str]:
    """`value` in the form the gateway uses (digits, or '<id>@lid' for hidden numbers), or None if it is neither."""
    cleaned = re.sub(r"^whatsapp:|[\s()+.-]", "", value or "")
    return cleaned if re.fullmatch(r"\d{7,15}|\d{5,20}@lid", cleaned) else None


async def get_session(business_id: UUID) -> dict:
    return await _call("GET", business_id)


async def start_linking(business_id: UUID) -> dict:
    return await _call("POST", business_id, "/connect")


async def unlink(business_id: UUID) -> dict:
    return await _call("DELETE", business_id)


def accepts_event(db, event):
    rule = db.get(WhatsAppAudience, event.business_id)
    return rule is None or (
        event.sent_at > rule.ignore_through and
        (rule.tester is None or event.contact == rule.tester)
    )


def restrict_recipient(business_id, to):
    with SessionLocal() as db:
        rule = db.get(WhatsAppAudience, business_id)
        if rule is None or rule.tester is None:
            return False
        if to != rule.tester:
            raise WhatsAppError(403, "Test mode only allows messages to the selected tester.", "test_mode")
        return True


async def _cloud_send(business_id, to, **kwargs):
    link = meta_cloud.connection(business_id)
    origin = meta_cloud.source.get()
    if origin is not None and origin != (link.generation if link else "qr"):
        raise WhatsAppError(409, "The WhatsApp connection changed.", "unconfirmed")
    if link:
        try:
            return await meta_cloud.send(link, to, **kwargs)
        except meta_cloud.GraphError as error:
            raise WhatsAppError(502, error.detail, "unconfirmed") from None


async def send_whatsapp_message(business_id: UUID, to: str, text: str, verify: bool = False) -> dict:
    """
    Sends `text` and returns {"id", "contact"} once WhatsApp has accepted it. Raises WhatsAppError otherwise.
    Set `verify` for numbers a person typed, to check that they are on WhatsApp first.
    """
    if restrict_recipient(business_id, to):
        # Gateway lookups may rewrite a number. Test mode always uses the exact recipient.
        verify = False
    cloud = await _cloud_send(business_id, to, text=text)
    if cloud:
        return cloud
    return await _call("POST", business_id, "/messages", json={"to": to, "text": text, "verify": verify})


async def send_whatsapp_document(business_id: UUID, to: str, name: str, mime_type: str, content: bytes) -> dict:
    """Like send_whatsapp_message, for a file. The details go in headers because addresses end up in logs."""
    restrict_recipient(business_id, to)
    cloud = await _cloud_send(business_id, to, document=(name, mime_type, content))
    if cloud:
        return cloud
    return await _call(
        "POST", business_id, "/documents",
        content=content, headers={"Content-Type": mime_type, "X-To": to, "X-File-Name": quote(name)},
        timeout=DOCUMENT_TIMEOUT_SECONDS
    )


async def _call(
    method: str, business_id: UUID, path: str = "", headers: Optional[dict] = None,
    timeout: int = TIMEOUT_SECONDS, **request
) -> dict:
    if not settings.WHATSAPP_GATEWAY_TOKEN:
        raise WhatsAppError(503, "WhatsApp linking isn't set up on this server yet.")

    url = f"{settings.WHATSAPP_GATEWAY_URL.rstrip('/')}/sessions/{business_id}{path}"
    headers = {**(headers or {}), "Authorization": f"Bearer {settings.WHATSAPP_GATEWAY_TOKEN}"}
    try:
        # trust_env=False keeps the token away from any proxy set in the environment.
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            response = await client.request(method, url, headers=headers, **request)
        result = response.json()
    except (httpx.HTTPError, ValueError) as e:
        logger.error(f"WhatsApp gateway request failed: {e!r}")
        raise WhatsAppError(503, "WhatsApp linking is offline right now. Try again in a minute.")

    if response.is_success:
        return result
    if response.status_code == 401:
        logger.error("The WhatsApp gateway refused our token. WHATSAPP_GATEWAY_TOKEN must match on both sides.")
        raise WhatsAppError(503, "WhatsApp linking isn't set up correctly on this server.")
    # Some hosts swap 502 and 504 responses for their own error page, which would hide the explanation.
    status = response.status_code if response.status_code < 500 else 503
    raise WhatsAppError(status, result["message"], result["code"])
