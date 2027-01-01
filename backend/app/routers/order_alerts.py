"""Durable order escalation. No customer data travels in push or email."""
import base64
import hashlib
import json
import logging
import re
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import requests
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal, request_db
from app.models import AlertDevice, Customer, Order, OrderAlert, User
from app.services.security import get_current_user

router = APIRouter(prefix="/api/order-alerts")
log = logging.getLogger(__name__)
ENDPOINT = re.compile(
    r"https://(?:fcm\.googleapis\.com|updates\.push\.services\.mozilla\.com|"
    r"(?:[a-z0-9-]+\.)?push\.apple\.com|[a-z0-9-]+\.notify\.windows\.com)/[a-zA-Z0-9_:/?=&%+.-]+"
)


def push_ready():
    return bool(settings.ORDER_VAPID_PUBLIC and settings.ORDER_VAPID_PRIVATE and
                settings.ORDER_VAPID_CONTACT and settings.META_TOKEN_KEY)


def mail_enabled(user):
    return bool(user.role == "owner" and settings.ORDER_SMTP_HOST and settings.ORDER_SMTP_FROM
                and settings.ORDER_SMTP_USER and settings.ORDER_SMTP_PASSWORD
                and user.email.casefold() in {x.strip().casefold() for x in settings.ORDER_EMAIL_RECIPIENTS.split(",")})


@router.get("")
def feed(response: Response, user: User = Depends(get_current_user), db: Session = request_db):
    response.headers["Cache-Control"] = "private, no-store"
    pending = db.query(Order).filter_by(business_id=user.business_id, status="pending")
    now = datetime.now(timezone.utc)
    rows = []
    for order, name in pending.add_columns(Customer.name).join(Customer, Customer.id == Order.customer_id).order_by(Order.created_at.desc(), Order.id.desc()).limit(20):
        age = int((now - order.created_at.replace(tzinfo=timezone.utc)).total_seconds())
        rows.append(dict(id=order.id, name=name, items=(order.details or {}).get("items", []),
                         minutes=max(0, age // 60), stage=2 if age >= 900 else int(age >= 300)))
    return dict(total=pending.count(), rows=rows, email=mail_enabled(user),
                key=settings.ORDER_VAPID_PUBLIC if push_ready() else None, business=str(user.business_id))


class Endpoint(BaseModel):
    endpoint: str = Field(max_length=2048)


class Subscription(Endpoint):
    keys: dict[str, str]


def decode(value):
    return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)


@router.post("")
def subscribe(body: Subscription, user: User = Depends(get_current_user), db: Session = request_db):
    if not ENDPOINT.fullmatch(body.endpoint):
        raise HTTPException(400, "Unsupported push provider.")
    try:
        if set(body.keys) != {"p256dh", "auth"} or any(len(v) > 100 for v in body.keys.values()):
            raise ValueError
        key = decode(body.keys["p256dh"])
        if len(key) != 65 or len(decode(body.keys["auth"])) != 16:
            raise ValueError
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), key)
    except (KeyError, ValueError):
        raise HTTPException(400, "Invalid push keys.")
    if not push_ready():
        raise HTTPException(503, "Browser push is not configured.")
    fingerprint = hashlib.sha256(body.endpoint.encode()).hexdigest()
    row = db.get(AlertDevice, fingerprint)
    if row and (row.user_id != user.id or row.business_id != user.business_id):
        raise HTTPException(409, "Reset notifications on this device first.")
    if not row:
        if db.query(AlertDevice).filter_by(user_id=user.id).count() >= 8:
            raise HTTPException(409, "Device limit reached.")
        row = AlertDevice(fingerprint=fingerprint, business_id=user.business_id, user_id=user.id)
        db.add(row)
    row.subscription = Fernet(settings.META_TOKEN_KEY).encrypt(body.model_dump_json().encode())
    db.commit()
    return {"enabled": True}


@router.post("/remove")
def remove(body: Endpoint, user: User = Depends(get_current_user), db: Session = request_db):
    db.query(AlertDevice).filter_by(user_id=user.id,
        fingerprint=hashlib.sha256(body.endpoint.encode()).hexdigest()).delete()
    db.commit()
    return {"enabled": False}


class PushSession(requests.Session):
    def post(self, url, **kwargs):
        if not ENDPOINT.fullmatch(url):
            raise ValueError("Unsupported provider")
        return super().post(url, allow_redirects=False, **kwargs)


def send_push(blob, oid, stage):
    from pywebpush import webpush
    info = json.loads(Fernet(settings.META_TOKEN_KEY).decrypt(blob))
    with PushSession() as client:
        result = webpush(info, data=json.dumps(dict(id=str(oid), stage=stage)),
                         vapid_private_key=settings.ORDER_VAPID_PRIVATE,
                         vapid_claims={"sub": settings.ORDER_VAPID_CONTACT},
                         requests_session=client, timeout=5, ttl=120)
        if not 200 <= result.status_code < 300:
            raise ValueError("Push rejected")


def send_email(address, oid):
    message = EmailMessage()
    message["From"] = settings.ORDER_SMTP_FROM
    message["To"] = address
    message["Subject"] = "AnytimeLLM order awaiting a decision"
    message.set_content(f"Order #{str(oid)[:6]} has waited at least 15 minutes. Open Orders to review it.")
    port = settings.ORDER_SMTP_PORT
    ctx = ssl.create_default_context()
    with (smtplib.SMTP_SSL(settings.ORDER_SMTP_HOST, port, timeout=6, context=ctx) if port == 465
          else smtplib.SMTP(settings.ORDER_SMTP_HOST, port, timeout=6)) as smtp:
        if port != 465:
            smtp.starttls(context=ctx)
        smtp.login(settings.ORDER_SMTP_USER, settings.ORDER_SMTP_PASSWORD)
        smtp.send_message(message)


def dispatch():
    for _ in range(30):
        now = datetime.now(timezone.utc)
        with SessionLocal() as db:
            job = db.query(OrderAlert).filter(OrderAlert.due <= now).order_by(
                OrderAlert.due).with_for_update(skip_locked=True).first()
            if not job:
                return
            order = db.get(Order, job.order_id)
            if not order or order.status != "pending":
                job.due = None
                db.commit()
                continue
            oid, bid = order.id, order.business_id
            start = order.created_at.replace(tzinfo=timezone.utc)
            age = (now - start).total_seconds()
            stage = max(job.stage, 2 if age >= 900 else int(age >= 300))
            devices = db.query(AlertDevice.fingerprint, AlertDevice.subscription).join(User).filter(
                AlertDevice.business_id == bid, User.business_id == bid).all() if push_ready() else []
            owners = [u.email for u in db.query(User).filter_by(business_id=bid, role="owner")
                      if mail_enabled(u)] if stage == 2 else []
            # Lease without holding a DB connection across external network calls.
            lease = now + timedelta(minutes=3)
            job.due = lease
            db.commit()
        failed = False
        for fingerprint, blob in devices:
            try:
                send_push(blob, oid, stage)
            except Exception as exc:
                if getattr(getattr(exc, "response", None), "status_code", None) in (404, 410):
                    with SessionLocal() as db:
                        db.query(AlertDevice).filter_by(fingerprint=fingerprint, subscription=blob).delete()
                        db.commit()
                else:
                    log.warning("Order push failed (%s)", type(exc).__name__)
                    failed = True
        for address in owners:
            try:
                send_email(address, oid)
            except Exception as exc:
                log.warning("Order email failed (%s)", type(exc).__name__)
                failed = True
        with SessionLocal() as db:
            job = db.get(OrderAlert, oid)
            if not job or not job.due or job.due.replace(tzinfo=timezone.utc) != lease:
                continue
            if failed and job.attempts < 2 and len(devices) + len(owners) == 1:
                job.attempts += 1
                job.due = now + timedelta(seconds=30 * job.attempts)
            else:
                job.stage, job.attempts = stage + 1, 0
                job.due = start + timedelta(minutes=(5, 15)[stage]) if stage < 2 else None
            db.commit()
