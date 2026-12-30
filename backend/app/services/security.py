import ipaddress
import socket
import jwt
import bcrypt
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlparse
from fastapi import Request, Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session
from uuid import UUID
import uuid

from app.config import settings
from app.database import request_db
from app.models import User, RevokedToken

def is_token_revoked(db: Session, jti: str) -> bool:
    return db.get(RevokedToken, jti) is not None


# Using HTTPBearer to support standard Authorization: Bearer <token> headers
security_scheme = HTTPBearer()

def hash_password(password: str) -> str:
    """Hash a password using bcrypt with 12 rounds as per OWASP recommendation."""
    salt = bcrypt.gensalt(rounds=12)
    hashed = bcrypt.hashpw(password.encode("utf-8"), salt)
    return hashed.decode("utf-8")

def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a plain password against its hashed value using bcrypt."""
    try:
        return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))
    except Exception:
        return False

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """Generate a signed JWT token containing user and tenant session information."""
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        # Respect configured session timeout
        expire = datetime.now(timezone.utc) + timedelta(minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire, "jti": str(uuid.uuid4()), "type": "access"})
    encoded_jwt = jwt.encode(to_encode, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
    return encoded_jwt

def issue_session(data: dict):
    """Use the refresh token ID to revoke all access tokens from one login."""
    sid = str(uuid.uuid4())
    end = int((datetime.now(timezone.utc) + timedelta(days=7)).timestamp())
    refresh = jwt.encode(dict(data, jti=sid, exp=end, type="refresh"),
                         settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
    return session_access(data, sid, end), refresh


def session_access(data, sid, end):
    remaining = datetime.fromtimestamp(end, timezone.utc) - datetime.now(timezone.utc)
    if remaining.total_seconds() <= 0:
        raise HTTPException(401, "Session expired.")
    ttl = min(remaining, timedelta(minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES))
    return create_access_token(dict(data, sid=sid, session_exp=end), ttl)


def session_user(db, claims):
    """Recheck membership and both revocation scopes in one query."""
    ids = [claims["jti"]]
    if "sid" in claims:
        ids.append(claims["sid"])
    if not all(isinstance(key, str) and 0 < len(key) <= 64 for key in ids):
        return None
    return db.query(User).filter(
        User.id == UUID(str(claims["user_id"])),
        User.business_id == UUID(str(claims["business_id"])),
        ~db.query(RevokedToken).filter(RevokedToken.jti.in_(ids)).exists(),
    ).first()


def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(security_scheme),
    db: Session = request_db
) -> User:
    """FastAPI dependency to extract and validate the JWT bearer token, resolving the authenticated User."""
    token = credentials.credentials
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM],
                             options={"require": ["exp", "jti", "type", "user_id", "business_id"]})
        if payload["type"] != "access":
            raise credentials_exception
        user = session_user(db, payload)
    except (jwt.PyJWTError, ValueError, TypeError):
        raise credentials_exception from None
    if user is None:
        raise credentials_exception
    # Match the registered route, including when called directly by chat pagination.
    route = getattr(request.scope.get("route"), "path", "")
    if route not in ("/api/auth/me", "/api/billing/subscription/{business_id}",
                     "/api/billing/payu", "/api/billing/payu/checkout") and not (
            route == "/api/integrations/whatsapp" and request.method == "DELETE"):
        from app.services.permissions import trial_locked
        if trial_locked(db, user.business_id):
            raise HTTPException(402, "Your trial has ended. Choose a plan to reopen your workspace.")
    request.state.access_claims = payload
    return user

def is_ssrf_safe_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        if not parsed.scheme or parsed.scheme not in ("http", "https"):
            return False
        hostname = parsed.hostname
        if not hostname:
            return False
        
        # Resolve all IP addresses for host
        addr_info = socket.getaddrinfo(hostname, None)
        for family, _, _, _, sockaddr in addr_info:
            ip_str = sockaddr[0]
            ip = ipaddress.ip_address(ip_str)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
                return False
        return True
    except Exception:
        return False
