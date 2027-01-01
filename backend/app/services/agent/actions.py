"""An AI tool can propose a transaction. Only a subsequent customer message can commit it."""
from datetime import datetime, timezone
from app.models import OrderAlert
import json
import re
import secrets
import time
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func

from app.database import SessionLocal
from app.models import Business, Catalog, Conversation, Customer, Order
from app.services import bookings, calendar
from app.services.agent import business_tools as tools
from app.services.calendar import CalendarError

WRITES = {"place_order_tool", "cancel_order_tool", "book_class_tool", "book_appointment_tool"}
EXPIRED = "Nothing changed. Please request a new summary before confirming."


def locked_chat(db, state):
    return db.query(Conversation).join(Customer).filter(
        Conversation.id == UUID(state["conversation_id"]),
        Conversation.customer_id == UUID(state["customer_id"]),
        Conversation.business_id == UUID(state["business_id"]),
        Customer.business_id == Conversation.business_id,
        Conversation.channel == "whatsapp", Conversation.status == "active",
        Conversation.is_ai_paused.is_(False),
    ).with_for_update(of=Conversation).first()


def catalog_item(db, business, name):
    if not isinstance(name, str) or not name.strip():
        raise CalendarError("Please specify the exact catalog item.")
    matches = db.query(Catalog).filter(
        Catalog.business_id == business.id, Catalog.is_available.is_(True),
        func.lower(func.trim(Catalog.name)) == name.strip().lower(),
    ).limit(2).with_for_update().all()
    if len(matches) != 1:
        raise CalendarError("Please choose an unambiguous, available catalog item.")
    return matches[0]


def order_lines(db, business, raw):
    lines = json.loads(raw)
    if not isinstance(lines, list) or not 1 <= len(lines) <= 30:
        raise CalendarError("Please choose between 1 and 30 catalog items.")
    items, seen = [], set()
    calendar_enabled = tools.can_book_times(db, business.id)
    for line in lines:
        if not isinstance(line, dict) or set(line) - {"name", "quantity", "price", "color", "size", "date", "time_slot"}:
            raise CalendarError("Please check the order details.")
        qty = line.get("quantity")
        if type(qty) is not int or qty < 1 or qty > 2147483647:
            raise CalendarError("Quantity must be a positive whole number.")
        entry = catalog_item(db, business, line.get("name"))
        if entry.id in seen:
            raise CalendarError("Combine duplicate items before ordering.")
        seen.add(entry.id)
        attrs = entry.attributes or {}
        if attrs.get("stock_quantity") is not None and qty > int(attrs["stock_quantity"]):
            raise CalendarError("There is not enough stock for that quantity.")
        item = {"name": entry.name, "quantity": qty}
        if attrs.get("currency") in ("$", "€", "£"):
            item["currency"] = attrs["currency"]
        if entry.price is not None:
            item["price"] = float(entry.price)
        if (business.business_type or "").lower() == "clothing" or "size" in line or "color" in line:
            for key in ("size", "color"):
                value = line.get(key)
                if not isinstance(value, str) or not value.strip() or len(value) > 60 or not value.isprintable():
                    raise CalendarError("Specify size and color.")
                if attrs.get(key+"s") and value not in attrs[key+"s"]:
                    raise CalendarError("That option is unavailable.")
                item[key] = value
        timed = "time_slot" in line or "date" in line
        if timed and calendar_enabled:
            raise CalendarError("Nothing was booked. Check calendar availability first.")
        if timed or ((business.business_type or "").lower() == "salon" and not calendar_enabled):
            item["date"] = tools.day_of(line["date"]).isoformat()
            item["time_slot"] = tools.time_of(line["time_slot"]).strftime("%H:%M")
        items.append(item)
    if len({i.get("currency", "₹") for i in items}) > 1:
        raise CalendarError("Please place separate orders for different currencies.")
    return items


def describe(items):
    lines, total = [], Decimal(0)
    for item in items:
        qty = item.get("quantity", 1)
        label = " ".join(str(item.get(k, "")) for k in ("name", "size", "color", "date", "time_slot")).strip()
        if item.get("price") is None:
            lines.append(f"{qty} × {label} — price unconfirmed")
        else:
            amount = Decimal(str(item["price"])) * qty
            total += amount
            lines.append(f"{qty} × {label} — {item.get('currency', '₹')}{amount:.2f}")
    if items and all(i.get("price") is not None for i in items):
        lines.append(f"Subtotal {items[0].get('currency', '₹')}{total:.2f}")
    return "\n".join(lines)


def workspace_enabled(db, business_id):
    prefs = db.query(Business.api_settings).filter_by(id=business_id).scalar()
    return prefs is not None and prefs.get("ai_enabled") is not False


def prepare(db, chat, name, args):
    """Stage changes in the caller's transaction. Return the terms and receipt."""
    biz = db.get(Business, chat.business_id)
    if not biz or (biz.api_settings or {}).get("ai_enabled") is False:
        raise CalendarError("Automatic replies are paused.")
    if name == "place_order_tool":
        if (biz.api_settings or {}).get("accept_orders") is False:
            raise CalendarError("New catalog orders require help from the team.")
        if (biz.business_type or "").strip().lower() in {"real estate", "property", "real_estate", "realestate"}:
            raise CalendarError("Offer a viewing or a call with an advisor instead of placing a property order.")
        items = order_lines(db, biz, args["order_items_json"])
        order = Order(business_id=biz.id, customer_id=chat.customer_id, details={"items": items}, status="pending")
        db.add(order)
        db.flush()
        db.add(OrderAlert(order_id=order.id, due=datetime.now(timezone.utc)))
        notice = "Request sent, not booked yet." if any("time_slot" in i for i in items) else "Order request sent."
        return "Order request\n"+describe(items), f"{notice} Await business confirmation. Order ID {order.id}"
    if name == "cancel_order_tool":
        order = db.query(Order).filter_by(id=UUID(args["order_id"]), business_id=biz.id,
                                          customer_id=chat.customer_id).with_for_update().first()
        if not order or order.status not in ("pending", "confirmed"):
            raise CalendarError("No cancellable order was found for this account.")
        summary = f"Cancel {order.status} order {order.id}\n"+describe(order.details.get("items", []))
        if order.booking:
            summary += "\n"+calendar.say_booking(order.booking)
        order.status = "cancelled"
        return summary, f"Order {order.id} cancelled."

    enabled, _ = tools.for_business(db, biz)
    if name not in {"book_class_tool", "book_appointment_tool"} or name not in {t.name for t in enabled}:
        raise CalendarError("This booking option is unavailable.")
    data = tools.TOOLS[name].args_schema.model_validate(args, strict=True)
    if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", data.time):
        raise CalendarError("Please use HH:MM for the time.")
    day, at = tools.day_of(data.date), tools.time_of(data.time)
    people = tools.people_of(data.people)
    replaces = tools.order_of(data.replaces_order_id)
    if name == "book_class_tool":
        if not data.class_name.strip():
            raise CalendarError("Please choose a class.")
        booking = bookings.book_class(db, biz, chat.customer_id, day, at, data.class_name, people, replaces, commit=False)
    else:
        if data.services and len(data.services) != len({s.strip().lower() for s in data.services}):
            raise CalendarError("Please choose each service only once.")
        services = [catalog_item(db, biz, s).name for s in data.services]
        booking = bookings.book_appointment(db, biz, chat.customer_id, day, at, services,
                                            data.with_whom, people, replaces, commit=False)
    if name == "book_class_tool" and booking.class_session.title.lower() != data.class_name.strip().lower():
        raise CalendarError("Please use the full class name.")
    when = calendar.say_booking(booking)
    summary = (f"Booking {when} ({day.year}), until {calendar.say_time(booking.ends_at)}, {people} place(s)\n"
               + describe(booking.order.details["items"]))
    if replaces:
        summary += f"\nThis replaces booking {replaces}."
    return summary, f"Booked and confirmed: {when}, until {calendar.say_time(booking.ends_at)}. Order ID: {booking.order_id}"


def propose(state, name, args):
    if not state.get("conversation_id"):
        return "Preview only. No order or booking was changed."
    with SessionLocal() as db:
        chat = locked_chat(db, state)
        if not chat:
            return EXPIRED
        if "business_id" in args or "customer_id" in args:
            raise CalendarError("Invalid request context.")
        # Use the same availability, ownership and pricing rules for both passes.
        with db.begin_nested() as preview:
            summary, _ = prepare(db, chat, name, args)
            preview.rollback()
        if len(summary) > 3000:
            raise CalendarError("Please split the request into smaller parts.")
        code = secrets.token_hex(4).upper()
        chat.pending_action = dict(name=name, args=args, summary=summary, code=code, expires=time.time()+600)
        db.commit()
        return f"{summary}\n\nNothing has changed yet. To proceed within 10 minutes, reply exactly\nCONFIRM {code}"


def customer_turn(state, text):
    if not state.get("conversation_id"):
        return None
    command = re.fullmatch(r"CONFIRM ([A-F0-9]{8})", text.strip().upper())
    with SessionLocal() as db:
        if command and db.get_bind().dialect.name == "sqlite":
            # SQLite ignores FOR UPDATE. Serialize confirmations before reading.
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        chat = locked_chat(db, state)
        pending = chat.pending_action if chat else None
        if not pending:
            return EXPIRED if command else None
        # Invalidate on edits, refusals and wrong codes. Commit consumption and
        # the business change together so two confirmations can't both succeed.
        chat.pending_action = None
        if not command or command[1] != pending["code"] or time.time() >= pending["expires"]:
            db.commit()
            return EXPIRED if command else None
        try:
            with db.begin_nested() as transaction:
                summary, receipt = prepare(db, chat, pending["name"], pending["args"])
                if summary != pending["summary"]:
                    transaction.rollback()
                    receipt = "The details changed. "+EXPIRED
        except (CalendarError, ValueError, TypeError, KeyError):
            receipt = EXPIRED
        db.commit()
        return receipt
