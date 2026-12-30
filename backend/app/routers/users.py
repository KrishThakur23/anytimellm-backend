import logging
from fastapi import APIRouter, Depends, HTTPException, status, Response, Request
from sqlalchemy.orm import Session
from uuid import UUID
import jwt

from app.config import settings
from app.database import request_db
from app.rate_limits import limiter
from app.services.permissions import start_signup_trial
from app.models import Business, User, RevokedToken
from app.schemas import UserRegister, UserLogin, TokenOut, UserOut, BusinessOut, GoogleAuthPayload, GoogleAuthResponse
from app.services.security import hash_password, verify_password, issue_session, session_access, is_token_revoked, get_current_user


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["User Authentication"])

@router.post("/register", response_model=TokenOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("6/minute")
def register_user(request: Request, payload: UserRegister, response: Response, db: Session = request_db):
    """Register a new business tenant and its primary administrator account."""
    # Check if user email already exists
    existing_user = db.query(User).filter(User.email == payload.email.lower().strip()).first()
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A user with this email address already exists."
        )

    try:
        db.rollback()
        password_hash = hash_password(payload.password)
        # Create Business
        new_biz = Business(
            name=payload.business_name,
            api_settings={
                "system_prompt": f"You are a helpful virtual assistant for {payload.business_name}. You can answer customer questions about our products, check availability in our database, or help place an order."
            }
        )
        db.add(new_biz)
        db.flush()
        start_signup_trial(db, new_biz.id)

        # Create Admin User linked to Business
        new_user = User(
            business_id=new_biz.id,
            email=payload.email.lower().strip(),
            hashed_password=password_hash
        )
        db.add(new_user)
        db.commit()
        db.refresh(new_user)

        # Generate JWT Token
        token_data = {
            "user_id": str(new_user.id),
            "business_id": str(new_biz.id)
        }
        access_token, refresh_token = issue_session(token_data)

        # Set secure HttpOnly cookie
        response.set_cookie(key="refresh_token", value=refresh_token, httponly=True, secure=True, samesite="lax")

        return TokenOut(
            access_token=access_token,
            token_type="bearer",
            business_id=new_biz.id
        )

    except Exception as e:
        db.rollback()
        logger.error(f"Error registering user: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to register workspace."
        )

@router.post("/login", response_model=TokenOut)
@limiter.limit("15/minute")
def login_user(request: Request, payload: UserLogin, response: Response, db: Session = request_db):
    """Log in as an administrator to retrieve access tokens for console management."""
    user = db.query(User).filter(User.email == payload.email.lower().strip()).first()
    db.close()  # Use the loaded credentials without a checkout during bcrypt.
    if not user or not verify_password(payload.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password."
        )

    token_data = {
        "user_id": str(user.id),
        "business_id": str(user.business_id)
    }
    access_token, refresh_token = issue_session(token_data)

    response.set_cookie(key="refresh_token", value=refresh_token, httponly=True, secure=True, samesite="lax")

    return TokenOut(
        access_token=access_token,
        token_type="bearer",
        business_id=user.business_id
    )

@router.get("/me", response_model=UserOut)
def get_user_profile(current_user: User = Depends(get_current_user), db: Session = request_db):
    """Retrieve details of the currently authenticated admin user."""
    from app.services.permissions import check_subscription_expiry
    check_subscription_expiry(db, current_user.business_id)
    db.commit()
    return current_user

@router.post("/refresh", response_model=TokenOut)
def refresh_token(request: Request, db: Session = request_db):
    """Refresh the access token using the HttpOnly refresh token cookie."""
    refresh_token_cookie = request.cookies.get("refresh_token")
    if not refresh_token_cookie:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token missing.")
    
    try:
        payload = jwt.decode(refresh_token_cookie, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM],
                             options={"require": ["exp", "jti", "type", "user_id", "business_id"]})
        if payload.get("type") != "refresh":
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token type.")
        
        jti = payload.get("jti")
        if not jti or is_token_revoked(db, jti):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token has been revoked.")
        
        user_id_str = payload.get("user_id")
        business_id_str = payload.get("business_id")
        if not user_id_str or not business_id_str or not db.query(User.id).filter(
            User.id == UUID(user_id_str), User.business_id == UUID(business_id_str)
        ).first():
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token payload.")
            
        token_data = {
            "user_id": user_id_str,
            "business_id": business_id_str
        }
        access_token = session_access(token_data, jti, payload["exp"])
        
        return TokenOut(
            access_token=access_token,
            token_type="bearer",
            business_id=UUID(business_id_str)
        )
    except (jwt.PyJWTError, ValueError, TypeError, AttributeError, OverflowError):
        raise HTTPException(status_code=401, detail="Invalid or expired refresh token.") from None

@router.post("/logout")
def logout(request: Request, response: Response, db: Session = request_db):
    from datetime import datetime, timezone

    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
    cookie = request.cookies.get("refresh_token")
    tokens = [(bearer if scheme.lower() == "bearer" else None, "access"), (cookie, "refresh")]
    revoked = {}
    clear_cookie = True
    session_id = None
    for token, kind in tokens:
        if not token:
            continue
        try:
            claims = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM],
                                options={"require": ["exp", "jti", "type"]})
        except jwt.PyJWTError:
            continue
        if claims["type"] != kind:
            continue
        key = claims.get("sid", claims["jti"])
        if kind == "refresh" and session_id and session_id != key:
            # Another tab has already signed in to a different session.
            clear_cookie = False
            continue
        if kind == "access":
            session_id = claims.get("sid")
        revoked[key] = datetime.fromtimestamp(claims.get("session_exp", claims["exp"]), timezone.utc)
    if revoked:
        insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
        db.execute(insert(RevokedToken).values([
            dict(jti=key, expires_at=end) for key, end in revoked.items()
        ]).on_conflict_do_nothing(index_elements=[RevokedToken.jti]))
        db.commit()
    if clear_cookie:
        response.delete_cookie("refresh_token", secure=True, httponly=True, samesite="lax")
    return {"detail": "Logged out successfully."}

@router.get("/business", response_model=BusinessOut)
def get_user_business(current_user: User = Depends(get_current_user), db: Session = request_db):
    """Retrieve business tenant settings for the currently authenticated admin user."""
    biz = db.query(Business).filter(Business.id == current_user.business_id).first()
    if not biz:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Business not found.")
    return biz


def verify_google_token(token: str, client_id: str):
    from google.oauth2 import id_token
    from google.auth.transport import requests as google_requests
    
    idinfo = id_token.verify_oauth2_token(
        token,
        google_requests.Request(),
        client_id,
        clock_skew_in_seconds=60
    )
    if idinfo.get("email_verified") is not True:
        raise ValueError("Unverified email")
    return idinfo


@router.post("/google", response_model=GoogleAuthResponse)
@limiter.limit("15/minute")
def google_auth(request: Request, payload: GoogleAuthPayload, response: Response, db: Session = request_db):
    """Authenticate via Google Sign-In. Registers user and business if registration is not yet completed."""
    from app.config import settings
    
    if not settings.GOOGLE_CLIENT_ID.strip():
        raise HTTPException(status_code=503, detail="Google sign-in is not configured.")
    try:
        idinfo = verify_google_token(payload.credential, settings.GOOGLE_CLIENT_ID)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Google authentication failed."
        )
        
    email = idinfo.get("email", "").lower().strip()
    name = idinfo.get("name", "Google User")
    
    if not email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Google token does not contain an email address."
        )
        
    user = db.query(User).filter(User.email == email).first()
    
    if user:
        token_data = {
            "user_id": str(user.id),
            "business_id": str(user.business_id)
        }
        access_token, refresh_token = issue_session(token_data)
        response.set_cookie(key="refresh_token", value=refresh_token, httponly=True, secure=True, samesite="lax")
        
        return GoogleAuthResponse(
            is_registered=True,
            access_token=access_token,
            business_id=user.business_id
        )
        
    if not payload.business_name:
        return GoogleAuthResponse(
            is_registered=False
        )
        
    try:
        import secrets
        db.rollback()
        password_hash = hash_password(secrets.token_urlsafe(32))
        new_biz = Business(
            name=payload.business_name,
            api_settings={
                "system_prompt": f"You are a helpful virtual assistant for {payload.business_name}. You can answer customer questions about our products, check availability in our database, or help place an order."
            }
        )
        db.add(new_biz)
        db.flush()
        start_signup_trial(db, new_biz.id)
        
        new_user = User(
            business_id=new_biz.id,
            email=email,
            hashed_password=password_hash
        )
        db.add(new_user)
        db.commit()
        db.refresh(new_user)
        
        token_data = {
            "user_id": str(new_user.id),
            "business_id": str(new_biz.id)
        }
        access_token, refresh_token = issue_session(token_data)
        response.set_cookie(key="refresh_token", value=refresh_token, httponly=True, secure=True, samesite="lax")
        
        return GoogleAuthResponse(
            is_registered=True,
            access_token=access_token,
            business_id=new_biz.id
        )
    except Exception as e:
        db.rollback()
        logger.error(f"Error creating Google user/business: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to register Google workspace tenant."
        )

