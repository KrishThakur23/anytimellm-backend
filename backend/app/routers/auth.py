import logging
import asyncio
import time
from fastapi import APIRouter, Depends, HTTPException, status, Request, Query
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session, joinedload, selectinload
from uuid import UUID
from typing import List

from sqlalchemy import func, select, true, tuple_
from app.database import request_db
from app.models import MetaConnection, Booking, Business, CalendarSettings, Catalog, Order, Conversation, Message, Document
from app.schemas import BusinessPatch, BusinessOut, CatalogCreate, CatalogOut, OrderOut, ConversationOut, MessageOut, MessageCreate, PaginatedCatalog, PaginatedOrder, PaginatedConversation, InitiateChatRequest
from app.services import calendar
from app.services.leads import record_human_reply
from app.services.conversations import find_whatsapp_conversation, resume_ai, add_agent_message, notify_order_customer, open_whatsapp_conversation, pause_ai
from app.services.security import get_current_user, session_user, security_scheme
from fastapi.concurrency import run_in_threadpool
from app.services.pubsub import chat_pubsub
from app.services.whatsapp import WhatsAppError, send_whatsapp_message, whatsapp_contact

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/businesses", tags=["Businesses & Tenant Settings"])

@router.get("/{business_id}", response_model=BusinessOut)
def get_business_details(
    business_id: UUID,
    current_user = Depends(get_current_user),
    db: Session = request_db
):
    """Fetch details and current configuration settings for a business."""
    if current_user.business_id != business_id:
        raise HTTPException(status_code=403, detail="Not authorized to access this business.")
    biz = db.query(Business).filter(Business.id == business_id).first()
    if not biz:
        raise HTTPException(status_code=404, detail="Business not found.")
    return biz

def order_metrics(db, business_id, since):
    from decimal import Decimal, InvalidOperation
    orders = db.query(Order.details).filter(
        Order.business_id == business_id, Order.status.in_(("confirmed", "preparing", "ready", "completed")), Order.created_at >= since
    ).yield_per(200)
    totals = {}
    count = 0
    revenue = {}
    for (details,) in orders:
        count += 1
        items = details.get("items") if isinstance(details, dict) else None
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            currency = item.get("currency") or "₹"
            if currency not in ("₹", "$", "€", "£"):
                continue
            name = str(item.get("name") or item.get("product") or item.get("item") or "Other")
            try:
                price = Decimal(str(item.get("price", item.get("price_per_unit", item.get("amount")))))
                quantity = Decimal(str(item.get("quantity", item.get("qty", 1))))
            except (InvalidOperation, ValueError):
                continue
            if not (price.is_finite() and quantity.is_finite() and 0 <= price <= 10**12 and 0 < quantity <= 10**9):
                continue
            amount = price * quantity
            revenue[currency] = revenue.get(currency, Decimal(0)) + amount
            row = totals.setdefault((currency, name), {"currency": currency, "name": name, "quantity": 0, "revenue": Decimal(0)})
            row["quantity"] += quantity
            row["revenue"] += amount
    # Rank within each currency. Keep legacy INR fields for older clients.
    top = []
    for currency in sorted(revenue):
        rows = (row for row in totals.values() if row["currency"] == currency)
        top.extend(sorted(rows, key=lambda row: (-row["revenue"], row["name"]))[:5])
    return {"orderCount": count, "revenue": float(revenue.get("₹", 0)),
            "orderValues": {key: float(value) for key, value in revenue.items()}, "topItems": top}


@router.get("/{business_id}/analytics")
def analytics(business_id: UUID, current_user=Depends(get_current_user), db: Session = request_db):
    from datetime import datetime, timedelta, timezone
    if current_user.business_id != business_id:
        raise HTTPException(status_code=403, detail="Not authorized.")
    since = datetime.now(timezone.utc) - timedelta(days=30)
    total, paused = db.query(
        func.count(Conversation.id), func.count(Conversation.id).filter(Conversation.is_ai_paused.is_(True))
    ).filter(Conversation.business_id == business_id, Conversation.channel == "whatsapp",
             Conversation.status == "active").one()
    return {**order_metrics(db, business_id, since), "totalChats": total, "paused": paused}


@router.get("/{business_id}/stats")
def get_business_stats(
    business_id: UUID,
    current_user = Depends(get_current_user),
    db: Session = request_db
):
    """Fetch real database aggregates and metrics for the dashboard overview tab."""
    if current_user.business_id != business_id:
        raise HTTPException(status_code=403, detail="Not authorized to access this business.")
        
    unread_conversations = (
        db.query(func.count(Conversation.id))
        .filter(
            Conversation.business_id == business_id,
            Conversation.status == "active",
            Conversation.is_ai_paused == True
        )
        .scalar() or 0
    )
    
    pending_orders = (
        db.query(func.count(Order.id))
        .filter(Order.business_id == business_id, Order.status == "pending")
        .scalar() or 0
    )
    
    failed_responses = (
        db.query(func.count(Document.id))
        .filter(Document.business_id == business_id, Document.status == "failed")
        .scalar() or 0
    )
    
    from datetime import datetime, timedelta, timezone
    cutoff_24h = datetime.now(timezone.utc) - timedelta(hours=24)
    followups_due = db.query(func.count(Conversation.id)).filter(
        Conversation.business_id == business_id, Conversation.status == "active",
        Conversation.messages.any(Message.sender == "customer"),
        ~Conversation.messages.any((Message.sender == "agent") & (Message.created_at >= cutoff_24h)),
    ).scalar()

    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    today = order_metrics(db, business_id, today_start)

    orders_count = (
        db.query(func.count(Order.id))
        .filter(Order.business_id == business_id)
        .scalar() or 0
    )
    
    chats_count = (
        db.query(func.count(Conversation.id))
        .filter(Conversation.business_id == business_id, Conversation.status == "active")
        .scalar() or 0
    )
    
    total_closed = db.query(func.count(Conversation.id)).filter(Conversation.business_id == business_id, Conversation.status == "closed").scalar() or 0
    autonomous_closed = db.query(func.count(Conversation.id)).filter(
        Conversation.business_id == business_id,
        Conversation.status == "closed",
        Conversation.is_ai_paused == False
    ).scalar() or 0
    ai_resolution_rate = None
    if total_closed > 0:
        ai_resolution_rate = round((autonomous_closed / total_closed) * 100.0, 1)
        
    return {
        "unread_conversations": unread_conversations,
        "pending_orders": pending_orders,
        "failed_responses": failed_responses,
        "followups_due": followups_due,
        "revenue_today": today["revenue"],
        "order_values_today": today["orderValues"],
        "orders_count": orders_count,
        "chats_count": chats_count,
        "ai_resolution_rate": ai_resolution_rate
    }


@router.patch("/{business_id}/settings", response_model=BusinessOut)
def update_business_settings(
    business_id: UUID,
    changes: BusinessPatch,
    current_user = Depends(get_current_user),
    db: Session = request_db
):
    if current_user.role not in ("owner", "admin"):
        raise HTTPException(status_code=403, detail="Only owners and admins can change settings.")
    payload = changes.model_dump(exclude_unset=True)
    if current_user.business_id != business_id:
        raise HTTPException(status_code=403, detail="Not authorized to access this business.")
    biz = db.query(Business).filter(Business.id == business_id).with_for_update().first()
    if not biz:
        raise HTTPException(status_code=404, detail="Business not found.")
    
    try:
        # Handle direct business field updates
        if "name" in payload:
            name_val = payload.pop("name")
            if not name_val or not name_val.strip():
                raise ValueError("Business name cannot be empty.")
            biz.name = name_val.strip()
        if "onboarding_status" in payload:
            biz.onboarding_status = payload.pop("onboarding_status")
        if "business_type" in payload:
            biz.business_type = payload.pop("business_type")
        
        # Handle API settings updates
        if payload:  # If there are remaining fields to update in api_settings
            settings_data = dict(biz.api_settings or {})
            for k, v in payload.items():
                if v is None:
                    settings_data.pop(k, None)
                else:
                    settings_data[k] = v
            biz.api_settings = settings_data
            from sqlalchemy.orm.attributes import flag_modified
            flag_modified(biz, "api_settings")
        
        db.commit()
        db.refresh(biz)
        return biz
    except ValueError as ve:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        db.rollback()
        logger.error(f"Error updating settings: {e}")
        raise HTTPException(status_code=500, detail="Could not update business settings.")



@router.post("/{business_id}/catalog", response_model=CatalogOut, status_code=status.HTTP_201_CREATED)
def add_catalog_item(
    business_id: UUID,
    payload: CatalogCreate,
    current_user = Depends(get_current_user),
    db: Session = request_db
):
    """Add a menu item, subscription, or catalog asset to the business's relational data store."""
    if current_user.business_id != business_id:
        raise HTTPException(status_code=403, detail="Not authorized to access this business.")
    # Verify business exists
    biz = db.query(Business).filter(Business.id == business_id).first()
    if not biz:
        raise HTTPException(status_code=404, detail="Business not found.")
        
    try:
        item = Catalog(
            business_id=business_id,
            category=payload.category,
            name=payload.name,
            description=payload.description,
            price=payload.price,
            attributes=payload.attributes,
            is_available=payload.is_available
        )
        db.add(item)
        db.commit()
        db.refresh(item)
        return item
    except Exception as e:
        db.rollback()
        logger.error(f"Error adding catalog item: {e}")
        raise HTTPException(status_code=500, detail="Could not create catalog item.")


@router.get("/{business_id}/catalog", response_model=PaginatedCatalog)
def get_business_catalog(
    business_id: UUID,
    page: int = Query(1, ge=1),
    limit: int = Query(10, ge=1, le=100),
    current_user = Depends(get_current_user),
    db: Session = request_db
):
    """Retrieve catalog list representing items owned by this business tenant."""
    if current_user.business_id != business_id:
        raise HTTPException(status_code=403, detail="Not authorized to access this business.")
    
    total = db.query(Catalog).filter(Catalog.business_id == business_id).count()
    items = (
        db.query(Catalog)
        .filter(Catalog.business_id == business_id)
        .order_by(Catalog.created_at.desc(), Catalog.id)
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )
    return {
        "items": items,
        "total": total,
        "page": page,
        "limit": limit
    }


@router.get("/{business_id}/orders", response_model=PaginatedOrder)
def get_business_orders(
    business_id: UUID,
    page: int = Query(1, ge=1),
    limit: int = Query(10, ge=1, le=100),
    current_user = Depends(get_current_user),
    db: Session = request_db
):
    """Retrieve all orders placed by customers for this business tenant."""
    if current_user.business_id != business_id:
        raise HTTPException(status_code=403, detail="Not authorized to access this business.")
    # Verify business exists
    biz = db.query(Business).filter(Business.id == business_id).first()
    if not biz:
        raise HTTPException(status_code=404, detail="Business not found.")
        
    total = db.query(Order).filter(Order.business_id == business_id).count()
    orders = (
        db.query(Order)
        .filter(Order.business_id == business_id)
        .options(
            joinedload(Order.customer),
            selectinload(Order.booking).options(joinedload(Booking.bookable), joinedload(Booking.class_session))
        )
        .order_by(Order.created_at.desc())
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )
    out = []
    for o in orders:
        out.append(OrderOut(
            id=o.id,
            business_id=o.business_id,
            customer_id=o.customer_id,
            details=o.details,
            status=o.status,
            created_at=o.created_at,
            customer_name=o.customer.name if o.customer else "Unknown Customer",
            customer_phone=o.customer.phone_number if o.customer else "Unknown Phone",
            booked_for=calendar.say_booking(o.booking) if o.booking else None
        ))
    return {
        "items": out,
        "total": total,
        "page": page,
        "limit": limit
    }


@router.patch("/{business_id}/orders/{order_id}", response_model=OrderOut)
async def update_order_status(
    business_id: UUID,
    order_id: UUID,
    payload: dict,
    current_user = Depends(get_current_user),
    db: Session = request_db
):
    if current_user.business_id != business_id:
        raise HTTPException(status_code=403, detail="Not authorized to access this business.")
    # Verify business exists
    biz = db.query(Business).filter(Business.id == business_id).first()
    if not biz:
        raise HTTPException(status_code=404, detail="Business not found.")
        
    order = db.query(Order).filter(Order.id == order_id, Order.business_id == business_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found for this business.")
        
    new_status = payload.get("status")
    transitions = {
        "pending": ("confirmed", "rejected", "cancelled"),
        "confirmed": ("preparing", "cancelled"),
        "preparing": ("ready", "cancelled"),
        "ready": ("completed", "cancelled"),
        "completed": (), "cancelled": (), "rejected": (),
    }
    if not isinstance(new_status, str) or new_status not in transitions:
        raise HTTPException(400, "Invalid order status.")
    if order.booking and new_status not in ("pending", "confirmed", "cancelled"):
        raise HTTPException(409, "Use calendar actions for bookings.")
    if not order.booking:
        db.refresh(order, with_for_update=True)
        if new_status != order.status and new_status not in transitions.get(order.status, ()):
            raise HTTPException(409, f"Order is already {order.status}. Refresh before updating.")

    try:
        if order.booking:
            # Cancelling gave the time away, so it can only be taken back if it is still free.
            calendar.lock(db, business_id)
            db.refresh(order)
            if order.status == "cancelled" and new_status != "cancelled":
                calendar.require_reinstatable(db, db.get(CalendarSettings, business_id), order.booking)
        old_status = order.status
        order.status = new_status
        db.commit()
    except calendar.CalendarError as e:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        db.rollback()
        logger.error(f"Error updating order status: {e}")
        raise HTTPException(status_code=500, detail="Could not update order status.")

    # The new status is saved by now, so a failed notification is reported with it instead of raised.
    notification_error = None
    if new_status != old_status and new_status != "pending" and order.customer:
        short_id = str(order.id)[:8]
        if order.booking:
            text = f"Your booking for {calendar.say_booking(order.booking)} has been {new_status}."
        elif new_status == "confirmed":
            text = f"Your order (ID: {short_id}) has been confirmed! Thank you for ordering with us."
        else:
            description = {
                "preparing": "is being prepared",
                "ready": "is ready",
                "completed": "is complete. Thank you for shopping with us",
                "rejected": "could not be accepted. Please contact us for alternatives",
                "cancelled": "has been cancelled",
            }
            text = f"Your order (ID: {short_id}) {description[new_status]}."
        notification_error = await notify_order_customer(db, order, text)

    return OrderOut(
        id=order.id,
        business_id=order.business_id,
        customer_id=order.customer_id,
        details=order.details,
        status=order.status,
        created_at=order.created_at,
        customer_name=order.customer.name if order.customer else "Unknown Customer",
        customer_phone=order.customer.phone_number if order.customer else "Unknown Phone",
        booked_for=calendar.say_booking(order.booking) if order.booking else None,
        notification_error=notification_error
    )


CHAT_BATCH = 30


def recent_messages(db, conversation_ids):
    """Limit each thread before combining results. Never fetch the entire transcript."""
    if not conversation_ids:
        return {}
    columns = (Message.id, Message.conversation_id, Message.sender, Message.content, Message.created_at, Message.delivery_failed)
    newest = (Message.created_at.desc(), Message.id.desc())
    if db.get_bind().dialect.name == "postgresql":
        # One bounded index scan per chat, including one extra row for has_older.
        recent = (
            select(*columns).where(Message.conversation_id == Conversation.id)
            .order_by(*newest).limit(CHAT_BATCH + 1).correlate(Conversation).lateral()
        )
        query = (
            select(recent).select_from(Conversation).join(recent, true())
            .where(Conversation.id.in_(conversation_ids))
            .order_by(recent.c.created_at, recent.c.id)
        )
    else:
        rank = func.row_number().over(partition_by=Message.conversation_id, order_by=newest).label("position")
        rows = select(*columns, rank).where(Message.conversation_id.in_(conversation_ids)).subquery()
        query = select(rows).where(rows.c.position <= CHAT_BATCH + 1).order_by(rows.c.position.desc())
    result = {cid: [] for cid in conversation_ids}
    for row in db.execute(query):
        result[row.conversation_id].append(MessageOut.model_validate(row))
    return result


@router.get("/{business_id}/chats/{conversation_id}/history")
def chat_history(business_id: UUID, conversation_id: UUID, before: UUID,
                 current_user=Depends(get_current_user), db: Session = request_db):
    if current_user.business_id != business_id:
        raise HTTPException(status_code=403, detail="Not authorized.")
    if not db.query(MetaConnection.business_id).filter_by(business_id=business_id, active=True).first():
        raise HTTPException(404, "Message not found.")
    cursor = db.query(Message).join(Conversation).filter(
        Conversation.business_id == business_id, Conversation.channel == "whatsapp",
        Message.conversation_id == conversation_id, Message.id == before,
    ).first()
    if not cursor:
        raise HTTPException(status_code=404, detail="Message not found.")
    rows = db.query(Message).filter(
        Message.conversation_id == conversation_id,
        tuple_(Message.created_at, Message.id) < tuple_(cursor.created_at, cursor.id),
    ).order_by(Message.created_at.desc(), Message.id.desc()).limit(CHAT_BATCH + 1).all()
    return {"messages": [MessageOut.model_validate(m) for m in reversed(rows[:CHAT_BATCH])],
            "has_older": len(rows) > CHAT_BATCH}


@router.get("/{business_id}/chats", response_model=PaginatedConversation)
def get_business_chats(
    request: Request,
    business_id: UUID,
    page: int = Query(1, ge=1),
    limit: int = Query(10, ge=1, le=100),
    credentials: HTTPAuthorizationCredentials = Depends(security_scheme),
    db: Session = request_db,
):
    # Keep authentication, reads and connection release in one worker. Otherwise
    # workers waiting for a checkout can starve authenticated requests holding one.
    with db:
        current_user = get_current_user(request, credentials, db)
        return _chat_page(db, current_user, business_id, page, limit)


def _chat_page(db, current_user, business_id, page, limit):
    if current_user.business_id != business_id:
        raise HTTPException(status_code=403, detail="Not authorized to access this business.")
    if not db.query(MetaConnection.business_id).filter_by(business_id=business_id, active=True).first():
        return {"items": [], "total": 0, "page": page, "limit": limit}
    total = db.scalar(
        select(func.count(Conversation.id)).select_from(Business)
        .outerjoin(Conversation, (Conversation.business_id == Business.id) & (Conversation.channel == "whatsapp"))
        .where(Business.id == business_id).group_by(Business.id)
    )
    if total is None:
        raise HTTPException(status_code=404, detail="Business not found.")

    conversations = (
        db.query(Conversation)
        .filter(Conversation.business_id == business_id, Conversation.channel == "whatsapp")
        .options(joinedload(Conversation.customer))
        .order_by(Conversation.created_at.desc(), Conversation.id.desc())
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )
    
    histories = recent_messages(db, [conv.id for conv in conversations])
    out = []
    for conv in conversations:
        msgs = histories[conv.id]
        mapped_msgs = msgs[-CHAT_BATCH:]
        last_msg = mapped_msgs[-1].content if mapped_msgs else "No messages"
        
        out.append(ConversationOut(
            id=conv.id,
            business_id=conv.business_id,
            customer_id=conv.customer_id,
            channel=conv.channel,
            status=conv.status,
            created_at=conv.created_at,
            customer_name=conv.customer.name if conv.customer else "WhatsApp User",
            customer_phone=conv.customer.phone_number if conv.customer else "Unknown Phone",
            last_message_content=last_msg,
            messages=mapped_msgs,
            has_older=len(msgs) > CHAT_BATCH,
            is_ai_paused=conv.is_ai_paused,
            ai_pause_reason=conv.ai_pause_reason,
            ai_paused_at=conv.ai_paused_at
        ))
    return {
        "items": out,
        "total": total,
        "page": page,
        "limit": limit
    }


@router.get("/{business_id}/chats/stream")
async def chat_stream(
    business_id: UUID,
    request: Request,
    current_user = Depends(get_current_user),
    db: Session = request_db,
):
    if current_user.business_id != business_id:
        raise HTTPException(status_code=403, detail="Not authorized.")
    payload = request.state.access_claims
    # Release the connection before streaming, even on FastAPI versions with late dependency cleanup.
    db.close()

    def revoked():
        from app.database import SessionLocal
        with SessionLocal() as session:
            from app.services.permissions import trial_locked
            return session_user(session, payload) is None or trial_locked(session, business_id)

    async def event_generator():
        from app.services.pubsub import chat_pubsub
        
        # Subscribe a queue for this business
        queue = chat_pubsub.subscribe(str(business_id))
        
        try:
            while True:
                remaining = payload["exp"] - time.time()
                if remaining <= 0:
                    break
                # If the client disconnected, clean up immediately
                if await request.is_disconnected():
                    break
                
                try:
                    # Wait for a publish signal (suspends execution, 0% CPU/DB load)
                    msg = await asyncio.wait_for(queue.get(), timeout=min(remaining, 25.0))
                    if time.time() >= payload["exp"] or await run_in_threadpool(revoked):
                        break
                    yield f"data: {msg}\n\n"
                except asyncio.TimeoutError:
                    # Send a heartbeat comment to keep EventSource connection alive
                    yield ": keepalive\n\n"
        except Exception as e:
            logger.error(f"Error in SSE event stream: {e}")
        finally:
            # Always clean up listener queue on disconnect
            chat_pubsub.unsubscribe(str(business_id), queue)
            
    return StreamingResponse(event_generator(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


async def operator_send(db, business_id, conv, contact, content):
    # Commit the takeover before network I/O so an in-flight agent sees it.
    # Only undo our own pause on a definite rejection.
    from datetime import datetime
    reserved = False
    if conv is not None:
        stamp = datetime.utcnow()
        chat_id = conv.id
        reserved = db.query(Conversation).filter_by(
            id=chat_id, business_id=business_id, is_ai_paused=False
        ).update(dict(is_ai_paused=True, ai_pause_reason="human_sending", ai_paused_at=stamp),
                 synchronize_session=False)
    db.commit()
    if reserved:
        chat_pubsub.publish(str(business_id), "refresh")
    try:
        return await send_whatsapp_message(business_id, contact, content)
    except WhatsAppError as error:
        if reserved:
            changes = (dict(ai_pause_reason="reply_unconfirmed") if error.code == "unconfirmed"
                       else dict(is_ai_paused=False, ai_pause_reason=None, ai_paused_at=None))
            db.query(Conversation).filter_by(
                id=chat_id, business_id=business_id, ai_pause_reason="human_sending", ai_paused_at=stamp
            ).update(changes, synchronize_session=False)
            db.commit()
            chat_pubsub.publish(str(business_id), "refresh")
        raise


@router.post("/{business_id}/chats/{conversation_id}/messages", response_model=MessageOut)
async def send_manual_chat_reply(
    business_id: UUID,
    conversation_id: UUID,
    payload: MessageCreate,
    current_user = Depends(get_current_user),
    db: Session = request_db
):
    """Save a manual agent message response and transmit it back to the customer's WhatsApp number."""
    if current_user.business_id != business_id:
        raise HTTPException(status_code=403, detail="Not authorized to access this business.")
    # Verify business exists
    biz = db.query(Business).filter(Business.id == business_id).first()
    if not biz:
        raise HTTPException(status_code=404, detail="Business not found.")
        
    conv = db.query(Conversation).filter(
        Conversation.id == conversation_id,
        Conversation.business_id == business_id
    ).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")
        
    if conv.channel != "whatsapp":
        raise HTTPException(status_code=400, detail="This chat isn't on WhatsApp, so a reply can't be delivered.")
    contact = whatsapp_contact(conv.customer.phone_number if conv.customer else None)
    if not contact:
        raise HTTPException(status_code=400, detail="Customer phone number not configured.")

    sent = await operator_send(db, business_id, conv, contact, payload.content)
    record_human_reply(db, conv)
    pause_ai(conv, "human_takeover")
    return add_agent_message(db, conv, payload.content, sent["id"])


@router.patch("/{business_id}/chats/{conversation_id}", response_model=ConversationOut)
def update_conversation_status(
    business_id: UUID,
    conversation_id: UUID,
    payload: dict,
    current_user = Depends(get_current_user),
    db: Session = request_db
):
    """Toggle the AI Agent pause flag or update the conversation status."""
    if current_user.business_id != business_id:
        raise HTTPException(status_code=403, detail="Not authorized to access this business.")
    biz = db.query(Business).filter(Business.id == business_id).first()
    if not biz:
        raise HTTPException(status_code=404, detail="Business not found.")
        
    if not db.query(MetaConnection.business_id).filter_by(business_id=business_id, active=True).first():
        raise HTTPException(404, detail="Conversation not found.")
    conv = db.query(Conversation).filter(
        Conversation.id == conversation_id,
        Conversation.business_id == business_id, Conversation.channel == "whatsapp"
    ).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")
        
    if "is_ai_paused" in payload:
        if not isinstance(payload["is_ai_paused"], bool):
            raise HTTPException(422, "Choose whether to pause the assistant.")
        if payload["is_ai_paused"]:
            pause_ai(conv, "human_takeover")
        else:
            resume_ai(conv)
            
    if "status" in payload:
        conv.status = payload["status"]
        
    try:
        db.commit()
        db.refresh(conv)
        chat_pubsub.publish(str(business_id), "refresh")
        
        msgs = recent_messages(db, [conv.id])[conv.id]
        mapped_msgs = msgs[-CHAT_BATCH:]
        last_msg = mapped_msgs[-1].content if mapped_msgs else "No messages"
        
        return ConversationOut(
            id=conv.id,
            business_id=conv.business_id,
            customer_id=conv.customer_id,
            channel=conv.channel,
            status=conv.status,
            created_at=conv.created_at,
            customer_name=conv.customer.name if conv.customer else "WhatsApp User",
            customer_phone=conv.customer.phone_number if conv.customer else "Unknown Phone",
            last_message_content=last_msg,
            messages=mapped_msgs,
            has_older=len(msgs) > CHAT_BATCH,
            is_ai_paused=conv.is_ai_paused,
            ai_pause_reason=conv.ai_pause_reason,
            ai_paused_at=conv.ai_paused_at,
        )
    except Exception as e:
        db.rollback()
        logger.error(f"Error updating conversation settings: {e}")
        raise HTTPException(status_code=500, detail="Could not update conversation settings.")


@router.post("/{business_id}/chats/initiate", response_model=ConversationOut)
async def initiate_new_chat(
    business_id: UUID,
    payload: InitiateChatRequest,
    current_user = Depends(get_current_user),
    db: Session = request_db
):
    """Manually initiate a new conversation with a customer by sending the first message."""
    if current_user.business_id != business_id:
        raise HTTPException(status_code=403, detail="Not authorized to access this business.")
        
    biz = db.query(Business).filter(Business.id == business_id).first()
    if not biz:
        raise HTTPException(status_code=404, detail="Business not found.")
        
    contact = whatsapp_contact(payload.phone_number)
    if not contact:
        raise HTTPException(status_code=400, detail="Enter the full phone number, including the country code.")

    # Send first, so a number that isn't on WhatsApp doesn't leave an empty chat behind.
    existing = find_whatsapp_conversation(db, business_id, contact)
    sent = await operator_send(db, business_id, existing, contact, payload.message)
    conv, is_new = open_whatsapp_conversation(db, business_id, sent["contact"], payload.customer_name or "Customer")
    pause_ai(conv, "human_initiated" if is_new else "human_takeover")
    record_human_reply(db, conv)
    add_agent_message(db, conv, payload.message, sent["id"])
    
    # Query conversation with loaded relationships
    conv_out = (
        db.query(Conversation)
        .filter(Conversation.id == conv.id)
        .options(joinedload(Conversation.customer))
        .first()
    )
    
    msgs = recent_messages(db, [conv_out.id])[conv_out.id]
    mapped_msgs = msgs[-CHAT_BATCH:]
    return ConversationOut(
        id=conv_out.id,
        business_id=conv_out.business_id,
        customer_id=conv_out.customer_id,
        channel=conv_out.channel,
        status=conv_out.status,
        created_at=conv_out.created_at,
        customer_name=conv_out.customer.name if conv_out.customer else "WhatsApp User",
        customer_phone=conv_out.customer.phone_number if conv_out.customer else "Unknown Phone",
        last_message_content=payload.message,
        messages=mapped_msgs,
        has_older=len(msgs) > CHAT_BATCH,
        is_ai_paused=conv_out.is_ai_paused,
        ai_pause_reason=conv_out.ai_pause_reason,
        ai_paused_at=conv_out.ai_paused_at
    )

