"""Booking appointments and class places for customers. Every booking is an order, so cancelling the order frees the time."""
from datetime import date, datetime, time, timedelta
from typing import List, Optional
from uuid import UUID

from sqlalchemy.orm import Session

from app.models import Bookable, Booking, Business, CalendarSettings, ClassSession, Order
from app.services import calendar
from app.services.calendar import CalendarError, say_day, say_time


def plan(db: Session, settings: CalendarSettings, services: List[str]):
    """The order lines for `services`, and how many minutes they take together."""
    items, minutes = [], 0
    for name in services:
        item = calendar.find_service(db, settings.business_id, name)
        items.append({
            "name": item.name if item else name.strip(),
            "quantity": 1,
            **({"price": float(item.price)} if item and item.price is not None else {})
        })
        minutes += calendar.service_minutes(item) or settings.appointment_minutes
    return items, minutes or settings.appointment_minutes


def find_bookable(bookables: List[Bookable], name: str) -> Bookable:
    wanted = name.strip().lower()
    matches = [b for b in bookables if b.name.lower() == wanted] or [b for b in bookables if wanted and wanted in b.name.lower()]
    if len(matches) != 1:
        raise CalendarError(f"'{name}' can't be booked. Choose one of: {', '.join(b.name for b in bookables)}.")
    return matches[0]


def require_bookable_day(now: datetime, day: date):
    if day < now.date():
        raise CalendarError(f"{say_day(day)} {day.year} is in the past.")
    if day > now.date() + timedelta(days=calendar.MAX_DAYS_AHEAD):
        raise CalendarError("That is more than a year ahead, which is too far to book.")


def book_appointment(
    db: Session, business: Business, customer_id: UUID, day: date, at: time, services: List[str],
    with_whom: str, people: int = 1, replaces: Optional[UUID] = None, *, commit: bool = True
) -> Booking:
    """Books one person, table or room. `replaces` is the order of an earlier booking to give up, if this one succeeds."""
    now = calendar.local_now(business)
    require_bookable_day(now, day)
    calendar.lock(db, business.id)
    settings = db.get(CalendarSettings, business.id)
    bookable = find_bookable(calendar.active_bookables(db, business.id), with_whom)
    items, minutes = plan(db, settings, services)
    start = datetime.combine(day, at)
    end = start + timedelta(minutes=minutes)

    same = booked_before(db, business.id, customer_id, start).filter(Booking.bookable_id == bookable.id).first()
    if same and same.ends_at == end and same.order_id != replaces:
        if same.people != people or (services and same.order.details.get("items") != items):
            raise CalendarError("That slot already has a different booking. Request a change instead.")
        return same
    if replaces:
        give_up(db, business.id, customer_id, replaces)

    calendar.require_no_clash(db, bookable, start, end)
    if start < now:
        raise CalendarError(f"{say_time(start)} on {say_day(day)} has already passed.")
    free = calendar.free_time(db, settings, [bookable], day, now)[bookable.id]
    if not any(opens <= start and end <= closes for opens, closes in free):
        raise CalendarError(f"{bookable.name} isn't available from {say_time(start)} to {say_time(end)} on {say_day(day)}.")

    return save(
        db, business.id, customer_id, items or [{"name": bookable.name, "quantity": 1}],
        Booking(bookable_id=bookable.id, starts_at=start, ends_at=end, people=people), commit=commit
    )


def book_class(
    db: Session, business: Business, customer_id: UUID, day: date, at: time, class_name: str,
    people: int = 1, replaces: Optional[UUID] = None, *, commit: bool = True
) -> Booking:
    now = calendar.local_now(business)
    start = datetime.combine(day, at)
    calendar.lock(db, business.id)
    settings = db.get(CalendarSettings, business.id)

    sessions = (
        db.query(ClassSession)
        .filter(
            ClassSession.business_id == business.id, ClassSession.starts_at == start,
            ClassSession.is_removed == False, ClassSession.title.icontains(class_name.strip(), autoescape=True)
        )
        .all()
    )
    sessions = [s for s in sessions if s.title.lower() == class_name.strip().lower()] or sessions
    if len(sessions) != 1:
        raise CalendarError(f"There is no single class called '{class_name}' at {say_time(start)} on {say_day(day)}.")
    session = sessions[0]
    if start <= now:
        raise CalendarError(f"{session.title} on {say_day(day)} has already started.")

    same = booked_before(db, business.id, customer_id, start).filter(Booking.class_session_id == session.id).first()
    if same and same.people == people and same.order_id != replaces:
        return same
    if same and same.order_id != replaces:
        raise CalendarError(
            f"This customer already has {same.people} place(s) in this class. To change that, replace order {same.order_id}."
        )
    if replaces:
        give_up(db, business.id, customer_id, replaces)

    left = calendar.places_left(db, settings, session)
    if left is None:
        raise CalendarError(f"Places in {session.title} can't be booked here. The customer should contact the business.")
    if left < people:
        raise CalendarError(f"{session.title} on {say_day(day)} has {left or 'no'} place(s) left.")

    item = calendar.find_service(db, business.id, session.title)
    price = {"price": float(item.price)} if item and item.price is not None else {}
    return save(
        db, business.id, customer_id, [{"name": session.title, "quantity": people, **price}],
        Booking(class_session_id=session.id, starts_at=session.starts_at, ends_at=session.ends_at, people=people), commit=commit
    )


def booked_before(db: Session, business_id: UUID, customer_id: UUID, start: datetime):
    """The customer's own bookings at `start`. Someone who asks twice should still end up with one."""
    return calendar.standing(db, business_id).filter(Order.customer_id == customer_id, Booking.starts_at == start)


def give_up(db: Session, business_id: UUID, customer_id: UUID, order_id: UUID):
    order = (
        db.query(Order)
        .filter(Order.id == order_id, Order.business_id == business_id, Order.customer_id == customer_id)
        .first()
    )
    if not order or not order.booking or order.status == "cancelled":
        raise CalendarError("The booking to replace wasn't found. Look up the customer's orders for its ID.")
    order.status = "cancelled"
    db.flush()


def save(db: Session, business_id: UUID, customer_id: UUID, items: List[dict], booking: Booking, *, commit: bool = True) -> Booking:
    """Nobody has to confirm a booking: the time was checked, and it is taken from this moment on."""
    booking.business_id = business_id
    booking.order = Order(business_id=business_id, customer_id=customer_id, details={"items": items}, status="confirmed")
    db.add(booking)
    if commit:
        db.commit()
    else:
        db.flush()
    return booking
