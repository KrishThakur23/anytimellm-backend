"""Provision the dedicated Cloud API test sender via a private terminal only."""
import asyncio
import getpass
import re
import sys
from uuid import UUID

from fastapi import HTTPException
from app.config import settings
from app.database import SessionLocal
from app.models import Business, MetaConnection
from app.services import meta_cloud as meta


async def provision(token):
    if not meta.staging() or not meta.ready() or not token:
        raise HTTPException(400, "Configure the staging workspace and test credentials first.")
    bid = UUID(settings.META_STAGING_BUSINESS_ID)
    waba, pid = settings.META_STAGING_WABA_ID, settings.META_STAGING_PHONE_ID
    result = await meta.graph("GET", f"{waba}/phone_numbers", token, params={
        "fields": "id,display_phone_number,is_on_biz_app,platform_type", "limit": 100})
    rows = result.get("data", [])
    if len(rows) != 1 or result.get("paging", {}).get("next"):
        raise HTTPException(409, "A single-number test account is required.")
    device = rows[0]
    phone = re.sub("[^0-9]", "", device.get("display_phone_number") or "")
    if (device.get("id") != pid or device.get("is_on_biz_app") is not False
            or device.get("platform_type") != "CLOUD_API" or not re.fullmatch("1555[0-9]{7}", phone)):
        raise HTTPException(409, "Expected the designated Meta test sender.")
    with SessionLocal() as db:
        if not db.get(Business, bid):
            raise HTTPException(404, "Missing test workspace.")
        link = db.get(MetaConnection, bid)
        if link and (link.waba != waba or link.phone_id != pid or link.phone != phone or link.busy_until):
            raise HTTPException(409, "Another connection exists.")
        generation = link.generation if link else None
    await meta.subscribe(bid, waba, pid, token)
    with SessionLocal() as db:
        link = db.get(MetaConnection, bid, with_for_update=True)
        if (link.generation if link else None) != generation:
            raise HTTPException(409, "Connection changed, check staging before retrying.")
        if not link:
            link = MetaConnection(business_id=bid, waba=waba, phone_id=pid, phone=phone, name="Meta test number")
            db.add(link)
        link.encrypted_token = meta.cipher().encrypt(token.encode()).decode()
        link.active = True
        link.error_code = None
        db.commit()


if __name__ == "__main__":
    try:
        token = getpass.getpass("Meta test access token (hidden): ") if sys.stdin.isatty() else sys.stdin.readline()
        asyncio.run(provision(token.strip()))
    except HTTPException as exc:
        sys.exit(exc.detail)
    except Exception as exc:
        sys.exit(f"Test number setup failed ({type(exc).__name__}). Check subscription before retrying.")
    print("Test number linked. No messages sent.")
