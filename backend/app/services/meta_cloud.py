"""Cloud API transport. Never put access tokens or signup codes in request URLs."""
import asyncio
import ssl
from functools import lru_cache

import certifi
import logging
from sqlalchemy.exc import SQLAlchemyError
import re
from contextvars import ContextVar
from uuid import UUID

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException

from app.config import settings
from app.database import SessionLocal
from app.models import MetaConnection

# Keep a reply from crossing to a replacement connection during a long AI call.
source = ContextVar("whatsapp_source", default=None)


def cipher():
    try:
        return Fernet(settings.META_TOKEN_KEY.encode())
    except (ValueError, TypeError):
        raise HTTPException(503, "Meta token encryption is unavailable.") from None


STAGING_CALLBACK = "https://anytimellm-staging.vercel.app/api/webhooks/meta"


def staging():
    return settings.APP_ENV.strip().lower() == "staging"


def permitted(business_id, waba, phone_id):
    if not staging():
        return True
    return (ready() and str(business_id) == settings.META_STAGING_BUSINESS_ID
            and waba == settings.META_STAGING_WABA_ID and phone_id == settings.META_STAGING_PHONE_ID)


def ready():
    if staging():
        if not all(re.fullmatch(r"[1-9][0-9]{0,31}", value) for value in
                   (settings.META_STAGING_WABA_ID, settings.META_STAGING_PHONE_ID)):
            return False
        try:
            UUID(settings.META_STAGING_BUSINESS_ID)
        except ValueError:
            return False
    elif any((settings.META_STAGING_WABA_ID, settings.META_STAGING_PHONE_ID, settings.META_STAGING_BUSINESS_ID)):
        return False
    if not settings.META_COEXISTENCE_ENABLED:
        return False
    try:
        cipher()
    except HTTPException:
        return False
    return (settings.META_APP_ID.isdigit()
            and settings.META_CONFIG_ID.isdigit() and bool(settings.META_APP_SECRET)
            and bool(settings.META_WEBHOOK_VERIFY_TOKEN) and bool(settings.META_TOKEN_KEY)
            and settings.META_SIGNUP_VERSION in ("v4", "v5")
            and bool(re.fullmatch(r"v[0-9]+\.0", settings.META_GRAPH_VERSION)))


class GraphError(HTTPException):
    def __init__(self, code):
        self.code = str(code) if str(code).isdigit() else "unconfirmed"
        hint = {
            "190": "Reconnect with Meta to renew access.",
            "100": "Check the selected account and number permissions.",
            "10": "Review your WhatsApp permissions in Meta.",
            "131047": "The 24-hour reply window has closed. An approved template is required.",
            "131031": "Check account restrictions in WhatsApp Manager.",
            "131042": "Check billing in WhatsApp Manager.",
        }.get(self.code, "Check WhatsApp Manager before retrying.")
        super().__init__(502, f"Meta request failed ({self.code}). {hint}")


@lru_cache(maxsize=1)
def _graph_tls():
    # Inbox workers run distinct event loops. Share only immutable TLS settings.
    return ssl.create_default_context(cafile=certifi.where())


async def graph(method, path, token=None, **kwargs):
    headers = {"Authorization": "Bearer " + token} if token else {}
    try:
        async with httpx.AsyncClient(timeout=25, trust_env=False, verify=_graph_tls()) as client:
            r = await client.request(method, f"https://graph.facebook.com/{settings.META_GRAPH_VERSION}/{path}",
                                     headers=headers, **kwargs)
            data = r.json()
    except (httpx.HTTPError, ValueError):
        raise GraphError(None) from None
    if not isinstance(data, dict):
        raise GraphError(None)
    if not r.is_success or "error" in data:
        raise GraphError((data.get("error") or {}).get("code"))
    return data


async def identify(code, account, phone_id):
    auth = await graph("POST", "oauth/access_token", data={
        "client_id": settings.META_APP_ID, "client_secret": settings.META_APP_SECRET, "code": code
    })
    token = auth.get("access_token")
    if not token:
        raise GraphError(None)
    # Never accept workspace ownership or a display number asserted by the browser.
    params = {"fields": "id,display_phone_number,verified_name,is_on_biz_app,platform_type", "limit": 100}
    for _ in range(10):
        result = await graph("GET", f"{account}/phone_numbers", token, params=params)
        # A callback override affects the entire WABA, including other numbers.
        if staging() and (len(result.get("data", [])) != 1 or result.get("paging", {}).get("next")):
            raise HTTPException(409, "Use a dedicated test account with exactly one number.")
        for item in result.get("data", []):
            if item.get("id") != phone_id:
                continue
            if item.get("is_on_biz_app") is not True or item.get("platform_type") != "CLOUD_API":
                raise HTTPException(409, "Select an existing WhatsApp Business app number with Coexistence enabled.")
            number = re.sub(r"[^0-9]", "", item.get("display_phone_number") or "")
            if not re.fullmatch(r"[1-9][0-9]{6,14}", number):
                raise GraphError(None)
            return token, number, item.get("verified_name")
        paging = result.get("paging", {})
        if not paging.get("next") or not paging.get("cursors", {}).get("after"):
            break
        params["after"] = paging["cursors"]["after"]
    raise HTTPException(403, "Meta did not confirm this phone number for the selected account.")


async def subscribe(business_id, waba, phone_id, token):
    path = f"{waba}/subscribed_apps"
    if not staging():
        result = await graph("POST", path, token)
        if result.get("success") is not True:
            raise GraphError(None)
        return
    if not permitted(business_id, waba, phone_id):
        raise HTTPException(403, "This account is outside the staging workspace.")

    async def current():
        response = await graph("GET", path, token)
        rows = response.get("data")
        if not isinstance(rows, list) or response.get("paging", {}).get("next"):
            raise GraphError(None)
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("whatsapp_business_api_data"), dict):
                raise GraphError(None)
            app_id = row["whatsapp_business_api_data"].get("id")
            if not app_id:
                raise GraphError(None)
            if str(app_id) == settings.META_APP_ID:
                if row.get("override_callback_uri") != STAGING_CALLBACK:
                    raise HTTPException(409, "This app already routes that account elsewhere. Use a separate test account.")
                return True
        return False

    if await current():
        return
    result = await graph("POST", path, token, json={
        "override_callback_uri": STAGING_CALLBACK,
        "verify_token": settings.META_WEBHOOK_VERIFY_TOKEN,
    })
    if result.get("success") is not True or not await current():
        raise HTTPException(502, "Meta did not confirm the staging callback. Check the test account subscription.")


def connection(business_id: UUID):
    with SessionLocal() as db:
        return db.get(MetaConnection, business_id)


def record_error(generation, code):
    with SessionLocal() as db:
        db.query(MetaConnection).filter_by(generation=generation).update({"error_code": code})
        db.commit()


async def save_diagnostic(generation, code):
    # A failed status update must not turn an accepted send into a failed send.
    try:
        await asyncio.to_thread(record_error, generation, code)
    except SQLAlchemyError:
        logging.getLogger(__name__).warning("Could not update WhatsApp connection status")


async def send(link, to, text=None, document=None):
    if not ready() or not link.active or not permitted(link.business_id, link.waba, link.phone_id):
        raise GraphError(None)
    if not re.fullmatch(r"[1-9][0-9]{6,14}", to):
        raise GraphError(100)
    try:
        token = cipher().decrypt(link.encrypted_token.encode()).decode()
    except (InvalidToken, HTTPException):
        raise GraphError(190) from None
    body = {"messaging_product": "whatsapp", "to": to}
    try:
        if document:
            name, mime, content = document
            media = await graph("POST", f"{link.phone_id}/media", token,
                                data={"messaging_product": "whatsapp", "type": mime},
                                files={"file": (name, content, mime)})
            if not media.get("id"):
                raise GraphError(None)
            body.update(type="document", document={"id": media["id"], "filename": name})
        else:
            body.update(type="text", text={"body": text})
        result = await graph("POST", f"{link.phone_id}/messages", token, json=body)
        sent = (result.get("messages") or [{}])[0].get("id")
        if not sent:
            raise GraphError(None)
    except GraphError as error:
        await save_diagnostic(link.generation, error.code)
        raise
    if link.error_code:
        await save_diagnostic(link.generation, None)
    return {"id": sent, "contact": to}


def status(link):
    code = link.error_code
    active = link.active and ready() and permitted(link.business_id, link.waba, link.phone_id) and code not in ("190", "131031")
    return {"provider": "meta", "phone": link.phone, "name": link.name,
            "status": "linked" if active else "stopped",
            "diagnostic": GraphError(code).detail if code else None}
