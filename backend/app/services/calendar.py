"""The booking calendar: opening hours, free times, and bookings that can't overlap."""
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from typing import Dict, Iterable, List, Optional, Tuple
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, update
from sqlalchemy.orm import Query, Session

from app.models import Bookable, Booking, Business, CalendarSettings, Catalog, ClassSession, Order

DEFAULT_TIMEZONE = "Asia/Kolkata"
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MAX_DAYS_AHEAD = 365
MAX_MINUTES = 24 * 60

Span = Tuple[datetime, datetime]


class CalendarError(Exception):
    """A booking that can't be made. The message says why and can be shown as it is."""


def local_now(business: Business) -> datetime:
    """The time on the business's own clock, without a zone, like every time in the calendar."""
    return datetime.now(ZoneInfo(business.timezone or DEFAULT_TIMEZONE)).replace(tzinfo=None)


def say_time(moment: datetime) -> str:
    return moment.strftime("%I:%M %p").lstrip("0")


def say_day(day: date) -> str:
    return f"{day:%A} {day.day} {day:%B}"


def say_booking(booking: Booking) -> str:
    when = f"{say_day(booking.starts_at)}, {say_time(booking.starts_at)}"
    if booking.class_session:
        return f"{booking.class_session.title}, {when}"
    return f"{when} ({booking.bookable.name})"


# --- Opening hours and free time ---

def opening_spans(hours: Dict[str, list], closed_dates: Iterable[str], day: date) -> List[Span]:
    """When `hours` say to open on `day`. Closing at or before the opening time means closing the next day."""
    if day.isoformat() in closed_dates:
        return []
    spans = []
    for opens, closes in hours.get(WEEKDAYS[day.weekday()], []):
        start = datetime.combine(day, time.fromisoformat(opens))
        end = datetime.combine(day, time.fromisoformat(closes))
        spans.append((start, end if end > start else end + timedelta(days=1)))
    return spans


def merge(spans: Iterable[Span]) -> List[Span]:
    merged: List[Span] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def subtract(spans: Iterable[Span], taken: Iterable[Span]) -> List[Span]:
    """The parts of `spans` that `taken` doesn't cover."""
    left = list(spans)
    for taken_from, taken_to in taken:
        left = [
            (start, end)
            for a, b in left
            for start, end in ((a, min(b, taken_from)), (max(a, taken_to), b))
            if start < end
        ]
    return left


def active_bookables(db: Session, business_id: UUID) -> List[Bookable]:
    return (
        db.query(Bookable)
        .filter(Bookable.business_id == business_id, Bookable.is_active == True)
        .order_by(Bookable.created_at)
        .all()
    )


def standing(db: Session, business_id: UUID) -> Query:
    """Bookings that count. One made for a customer does for as long as its order isn't cancelled."""
    return (
        db.query(Booking)
        .outerjoin(Order, Booking.order_id == Order.id)
        .filter(Booking.business_id == business_id, or_(Booking.order_id.is_(None), Order.status != "cancelled"))
    )


def free_time(
    db: Session, settings: CalendarSettings, bookables: List[Bookable], day: date, now: datetime
) -> Dict[UUID, List[Span]]:
    """When each of `bookables` is free, for bookings that start on `day`. A span can run past midnight."""
    midnight = datetime.combine(day, time())
    # Bookings start on a five-minute mark, and not in the past.
    soonest = now.replace(second=0, microsecond=0) + timedelta(minutes=-now.minute % 5)
    earliest = max(midnight, soonest)

    taken = defaultdict(list)
    nearby = standing(db, settings.business_id).filter(
        Booking.ends_at > midnight, Booking.starts_at < midnight + timedelta(days=2)
    )
    for bookable_id, start, end in nearby.with_entities(Booking.bookable_id, Booking.starts_at, Booking.ends_at):
        taken[bookable_id].append((start, end))

    free = {}
    for bookable in bookables:
        hours = settings.hours if bookable.hours is None else bookable.hours
        # The days on either side matter to anyone who is open past midnight.
        open_spans = merge(
            span
            for offset in (-1, 0, 1)
            for span in opening_spans(hours, settings.closed_dates, day + timedelta(days=offset))
        )
        spans = [
            (max(start, earliest), end)
            for start, end in subtract(open_spans, taken[bookable.id])
            if end > earliest
        ]
        free[bookable.id] = [(start, end) for start, end in spans if start.date() == day]
    return free


def start_times(free: List[Span], minutes: int) -> List[Span]:
    """The first and last moment that a booking of `minutes` can start, for each free span it fits in."""
    length = timedelta(minutes=minutes)
    ranges = []
    for start, end in free:
        if end - start >= length:
            last_of_day = datetime.combine(start.date(), time(23, 55))
            ranges.append((start, max(start, min(end - length, last_of_day))))
    return ranges


# --- Making bookings ---

def lock(db: Session, business_id: UUID):
    """
    Makes every other change to this business's calendar wait until this transaction ends, so that a time
    found free is still free when it is booked. Rewriting a row takes that lock on both Postgres and SQLite.
    """
    db.execute(
        update(CalendarSettings)
        .where(CalendarSettings.business_id == business_id)
        .values(business_id=business_id)
        .execution_options(synchronize_session=False)
    )


def require_no_clash(db: Session, bookable: Bookable, start: datetime, end: datetime):
    clash = (
        standing(db, bookable.business_id)
        .filter(Booking.bookable_id == bookable.id, Booking.starts_at < end, Booking.ends_at > start)
        .order_by(Booking.starts_at)
        .first()
    )
    if clash:
        raise CalendarError(
            f"{bookable.name} is already booked from {say_time(clash.starts_at)} to {say_time(clash.ends_at)} "
            f"on {say_day(clash.starts_at)}."
        )


def places_taken(db: Session, business_id: UUID, sessions: List[ClassSession]) -> Dict[UUID, int]:
    rows = (
        standing(db, business_id)
        .filter(Booking.class_session_id.in_([session.id for session in sessions]))
        .with_entities(Booking.class_session_id, func.sum(Booking.people))
        .group_by(Booking.class_session_id)
    )
    return defaultdict(int, {session_id: int(people) for session_id, people in rows})


def places_in(settings: CalendarSettings, session: ClassSession) -> Optional[int]:
    """How many people fit in a class, or None if customers can't book it."""
    if session.all_day or session.is_removed:
        return None
    return settings.class_places.get(session.title, settings.default_places)


def places_left(db: Session, settings: CalendarSettings, session: ClassSession) -> Optional[int]:
    places = places_in(settings, session)
    if places is None:
        return None
    return max(places - places_taken(db, settings.business_id, [session])[session.id], 0)


def require_reinstatable(db: Session, settings: CalendarSettings, booking: Booking):
    """Raises CalendarError if the time of a cancelled booking can't be given back. Call `lock` first."""
    if booking.bookable:
        require_no_clash(db, booking.bookable, booking.starts_at, booking.ends_at)
    elif booking.class_session.is_removed:
        raise CalendarError(f"{booking.class_session.title} is no longer on your class schedule.")
    else:
        left = places_left(db, settings, booking.class_session)
        if left is not None and left < booking.people:
            raise CalendarError(f"{booking.class_session.title} has no places left for this booking.")


# --- Services and how long they take ---

def find_service(db: Session, business_id: UUID, name: str) -> Optional[Catalog]:
    """The price list entry for a service: an exact name, or else the only entry that contains it."""
    matches = (
        db.query(Catalog)
        .filter(
            Catalog.business_id == business_id,
            Catalog.is_available == True,
            Catalog.name.icontains(name.strip(), autoescape=True)
        )
        .all()
    )
    exact = [item for item in matches if item.name.strip().lower() == name.strip().lower()]
    if exact:
        return exact[0]
    return matches[0] if len(matches) == 1 else None


def service_minutes(item: Optional[Catalog]) -> Optional[int]:
    """How long a service takes, if the owner has said so."""
    try:
        minutes = int((item.attributes or {}).get("duration")) if item else 0
    except (TypeError, ValueError):
        return None
    return minutes if 0 < minutes <= MAX_MINUTES else None
