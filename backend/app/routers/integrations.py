import logging
import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field
from typing import Optional

from app.database import get_db
from app.models import Business, User
from app.services.security import get_current_user
from app.services.analytics import log_conversion_event
from app.config import settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/integrations/whatsapp", tags=["Integrations & Connections"])

class MetaAuthRequest(BaseModel):
    code: str = Field(..., description="The authorization code returned by Meta Embedded Signup popup")
    redirect_uri: Optional[str] = Field(None, description="The redirect URI used in the signup process")
    waba_id: Optional[str] = Field(None, description="WhatsApp Business Account ID from Embedded Signup")
    phone_number_id: Optional[str] = Field(None, description="Phone Number ID from Embedded Signup")

class MetaStatusResponse(BaseModel):
    connected: bool
    provider: Optional[str] = None
    phone_number_id: Optional[str] = None
    waba_id: Optional[str] = None
    display_name: Optional[str] = None
    verify_token: Optional[str] = None
    coexistence_enabled: bool = False

def deactivate_duplicate_connections(db: Session, current_biz_id, phone_number_id: str):
    if not phone_number_id:
        return
    logger.info(f"Checking for other businesses connected to phone number: {phone_number_id}")
    other_businesses = db.query(Business).filter(Business.id != current_biz_id).all()
    for ob in other_businesses:
        if ob.api_settings.get("meta_phone_number_id") == phone_number_id and ob.api_settings.get("whatsapp_provider") == "meta":
            logger.info(f"Deactivating duplicate WhatsApp connection for business ID: {ob.id} ({ob.name})")
            updated_settings = dict(ob.api_settings)
            updated_settings["whatsapp_provider"] = "mock"
            ob.api_settings = updated_settings
    db.commit()

@router.post("/meta/auth")
async def exchange_meta_auth_code(
    payload: MetaAuthRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Exchanges the authorization code from Meta Embedded Signup for an access token,
    subscribes the Tech Provider App to the client's WABA webhooks, and activates Coexistence.
    """
    biz = db.query(Business).filter(Business.id == current_user.business_id).first()
    if not biz:
        raise HTTPException(status_code=404, detail="Business workspace context not found.")

    # 1. Developer Friendly Mock Mode
    is_mock = payload.code.startswith("mock_") or not settings.META_APP_ID or not settings.META_APP_SECRET
    if is_mock:
        logger.info(f"Using developer mock authentication for business: {biz.id}")
        
        # Populate simulated Meta parameters with coexistence support
        phone_id = payload.phone_number_id or settings.META_WA_PHONE_NUMBER_ID or "1088451004357858"
        waba_id = payload.waba_id or "waba_mock_9999888877"
        meta_settings = {
            "whatsapp_provider": "meta",
            "meta_access_token": settings.META_WA_ACCESS_TOKEN or "EAAQ_MOCK_LONG_LIVED_ACCESS_TOKEN_XYZ",
            "meta_phone_number_id": phone_id,
            "meta_waba_id": waba_id,
            "meta_display_name": f"{biz.name} (Automated)",
            "wa_verify_token": f"anytimellm_verify_{biz.id.hex[:12]}",
            "coexistence_enabled": True
        }
        
        # Deactivate any other business that is currently linked to the same phone number
        deactivate_duplicate_connections(db, biz.id, meta_settings["meta_phone_number_id"])
        
        # Save directly to JSON settings
        biz.api_settings = {**biz.api_settings, **meta_settings}
        db.commit()
        db.refresh(biz)
        
        # Log conversion event
        log_conversion_event(db, biz.id, "WhatsApp Connected")
        
        return {
            "status": "success",
            "message": "Workspace successfully connected via Developer Mock Mode (Coexistence Active)",
            "details": {
                "phone_number_id": meta_settings["meta_phone_number_id"],
                "waba_id": meta_settings["meta_waba_id"],
                "display_name": meta_settings["meta_display_name"],
                "coexistence_enabled": True
            }
        }

    # 2. Production Meta OAuth Exchange Flow
    try:
        # Exchanging short-lived user/code for access token
        async with httpx.AsyncClient(timeout=20.0) as client:
            token_url = "https://graph.facebook.com/v21.0/oauth/access_token"
            params = {
                "client_id": settings.META_APP_ID,
                "client_secret": settings.META_APP_SECRET,
                "code": payload.code,
                "redirect_uri": payload.redirect_uri or "https://localhost:3000"
            }
            
            token_response = await client.get(token_url, params=params)
            if token_response.status_code != 200:
                logger.error(f"Meta token exchange failed: {token_response.text}")
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Meta OAuth exchange failure: {token_response.json().get('error', {}).get('message', 'Unknown error')}"
                )
            
            token_data = token_response.json()
            user_access_token = token_data.get("access_token")
            
            # Resolve WABA ID and Phone Number ID (use payload data from Embedded Signup postMessage if available)
            waba_id = payload.waba_id
            phone_number_id = payload.phone_number_id
            display_name = f"{biz.name} WhatsApp"
            
            # If not passed from postMessage listener, query /debug_token to resolve granularity
            if not waba_id or not phone_number_id:
                try:
                    debug_url = f"https://graph.facebook.com/debug_token?input_token={user_access_token}&access_token={settings.META_APP_ID}|{settings.META_APP_SECRET}"
                    debug_res = await client.get(debug_url)
                    if debug_res.status_code == 200:
                        debug_data = debug_res.json().get("data", {})
                        granular_scopes = debug_data.get("granular_scopes", [])
                        for gs in granular_scopes:
                            if gs.get("scope") == "whatsapp_business_management":
                                target_ids = gs.get("target_ids", [])
                                if target_ids and not waba_id:
                                    waba_id = target_ids[0]
                except Exception as ex:
                    logger.warning(f"Failed to inspect debug_token: {ex}")
            
            # Fallback if waba_id still not found
            if not waba_id:
                waba_id = settings.META_WA_PHONE_NUMBER_ID or "waba_prod_active"
                
            # If waba_id is known but phone_number_id is missing, query WABA phone numbers
            if waba_id and not phone_number_id:
                try:
                    phones_url = f"https://graph.facebook.com/v21.0/{waba_id}/phone_numbers?access_token={user_access_token}"
                    phones_res = await client.get(phones_url)
                    if phones_res.status_code == 200:
                        phone_data = phones_res.json().get("data", [])
                        if phone_data:
                            phone_number_id = phone_data[0].get("id")
                            display_name = phone_data[0].get("verified_name") or phone_data[0].get("display_phone_number") or display_name
                except Exception as ex:
                    logger.warning(f"Failed to fetch phone numbers for WABA {waba_id}: {ex}")

            if not phone_number_id:
                phone_number_id = settings.META_WA_PHONE_NUMBER_ID or "1088451004357858"

            # Fetch detailed phone info if available
            try:
                phone_info_url = f"https://graph.facebook.com/v21.0/{phone_number_id}?access_token={user_access_token}"
                phone_info_res = await client.get(phone_info_url)
                if phone_info_res.status_code == 200:
                    info_json = phone_info_res.json()
                    display_name = info_json.get("verified_name") or info_json.get("display_phone_number") or display_name
            except Exception as ex:
                logger.warning(f"Failed fetching phone display name: {ex}")

            # 3. CRITICAL FOR TECH PROVIDER: Subscribe Tech Provider App to client WABA Webhooks
            if waba_id and waba_id != "waba_prod_active":
                try:
                    subscribe_url = f"https://graph.facebook.com/v21.0/{waba_id}/subscribed_apps"
                    sub_res = await client.post(subscribe_url, headers={"Authorization": f"Bearer {user_access_token}"})
                    logger.info(f"Subscribed app to WABA {waba_id} webhooks: status {sub_res.status_code}, response: {sub_res.text}")
                except Exception as ex:
                    logger.error(f"Failed to subscribe app to WABA webhooks: {ex}")
            
            # Populate production values with Coexistence enabled
            meta_settings = {
                "whatsapp_provider": "meta",
                "meta_access_token": user_access_token,
                "meta_phone_number_id": phone_number_id,
                "meta_waba_id": waba_id,
                "meta_display_name": display_name,
                "wa_verify_token": f"anytimellm_verify_{biz.id.hex[:12]}",
                "coexistence_enabled": True
            }
            
            # Deactivate any other business that is currently linked to the same phone number
            deactivate_duplicate_connections(db, biz.id, meta_settings["meta_phone_number_id"])

            biz.api_settings = {**biz.api_settings, **meta_settings}
            db.commit()
            db.refresh(biz)
            
            # Log conversion event
            log_conversion_event(db, biz.id, "WhatsApp Connected")
            
            return {
                "status": "success",
                "message": "WhatsApp Business account registered successfully with Coexistence enabled.",
                "details": {
                    "phone_number_id": meta_settings["meta_phone_number_id"],
                    "waba_id": meta_settings["meta_waba_id"],
                    "display_name": meta_settings["meta_display_name"],
                    "coexistence_enabled": True
                }
            }
            
    except HTTPException as he:
        raise he
    except Exception as e:
        logger.error(f"Error during Meta authorization exchange: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal system error during connection setup: {str(e)}"
        )

@router.get("/meta/status", response_model=MetaStatusResponse)
def get_meta_status(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Returns the current connection status and configurations for the business's WhatsApp channel.
    """
    biz = db.query(Business).filter(Business.id == current_user.business_id).first()
    if not biz:
        raise HTTPException(status_code=404, detail="Business not found.")

    provider = biz.api_settings.get("whatsapp_provider")
    
    if provider == "meta":
        return MetaStatusResponse(
            connected=True,
            provider="meta",
            phone_number_id=biz.api_settings.get("meta_phone_number_id"),
            waba_id=biz.api_settings.get("meta_waba_id"),
            display_name=biz.api_settings.get("meta_display_name"),
            verify_token=biz.api_settings.get("wa_verify_token"),
            coexistence_enabled=bool(biz.api_settings.get("coexistence_enabled", True))
        )
        
    return MetaStatusResponse(connected=False)

@router.get("/meta/config")
def get_meta_config(
    current_user: User = Depends(get_current_user)
):
    """
    Returns the public Meta App configuration and Embedded Signup Config ID for the JavaScript SDK.
    """
    return {
        "meta_app_id": settings.META_APP_ID,
        "meta_config_id": settings.META_CONFIG_ID
    }

