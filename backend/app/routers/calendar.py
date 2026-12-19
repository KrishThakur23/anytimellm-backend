from datetime import date, datetime, time, timedelta
from typing import Annotated, Dict, List, Optional
from uuid import UUID
from zoneinfo import available_timezones

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import AfterValidator, BaseModel, Field, StringConstraints
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.database import get_db
from app.models import Bookable, Booking, Business, CalendarSettings, Catalog, ClassSession, Order, User
from app.services import calendar, class_schedule
from app.services.calendar import DEFAULT_TIMEZONE, MAX_MINUTES, WEEKDAYS, CalendarError
from app.services.class_schedule import FeedError
from app.services.security import get_current_user

router = APIRouter(prefix="/api/calendar", tags=["Calendar"])

MAX_BOOKABLES = 100
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
ClockTime = Annotated[str, StringConstraints(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]
Places = Annotated[int, Field(ge=0, le=10000)]


def check_hours(hours: Dict[str, list]) -> Dict[str, list]:
    """Refuses days that don't exist and opening times that overlap."""
    for day, spans in hours.items():
        if day not in WEEKDAYS:
            raise ValueError("Unknown day.")
        times = calendar.opening_spans({day: spans}, [], date(2024, 1, 1) + timedelta(days=WEEKDAYS.index(day)))
        times.sort()
        if any(later[0] < earlier[1] for earlier, later in zip(times, times[1:])):
            raise ValueError("Two opening times on the same day overlap.")
    return {day: sorted(hours[day]) for day in WEEKDAYS if hours.get(day)}


Hours = Annotated[
    Dict[str, Annotated[List[Annotated[List[ClockTime], Field(min_length=2, max_length=2)]], Field(max_length=6)]],
    AfterValidator(check_hours)
]


class BookableIn(BaseModel):
    name: Name
    details: Optional[Annotated[str, StringConstraints(strip_whitespace=True, max_length=255)]] = None
    hours: Optional[Hours] = None # None means the business's hours


class BookableOut(BookableIn):
    id: UUID


class ServiceOut(BaseModel):
    id: UUID
    name: str
    minutes: Optional[int]


class FeedOut(BaseModel):
    """Everything about the linked calendar except its link, which works like a password."""
    linked: bool
    name: Optional[str]
    synced_at: Optional[datetime]
    error: Optional[str]
    default_places: Optional[int]
    class_places: Dict[str, int]
    classes: List[str] # the titles on the schedule


class SettingsIn(BaseModel):
    timezone: str
    hours: Hours
    closed_dates: List[date] = Field(max_length=366)
    appointment_minutes: int = Field(ge=5, le=MAX_MINUTES)


class SettingsOut(BaseModel):
    timezone: str
    hours: Dict[str, list]
    closed_dates: List[date]
    appointment_minutes: int
    bookables: List[BookableOut]
    services: List[ServiceOut]
    feed: FeedOut


class ServiceIn(BaseModel):
    minutes: Optional[int] = Field(default=None, ge=5, le=MAX_MINUTES) # None goes back to the usual length


class BookingIn(BaseModel):
    bookable_id: UUID
    starts_at: datetime
    ends_at: datetime
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=255)] = ""


class BookingOut(BaseModel):
    id: UUID
    order_id: Optional[UUID] # None for time the owner took
    bookable_id: Optional[UUID]
    starts_at: datetime
    ends_at: datetime
    people: int
    title: str
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None


class SpanOut(BaseModel):
    starts_at: datetime
    ends_at: datetime


class BookableDay(BaseModel):
    id: UUID
    name: str
    details: Optional[str]
    open: List[SpanOut]
    bookings: List[BookingOut]


class ClassDay(BaseModel):
    id: UUID
    title: str
    location: Optional[str]
    starts_at: datetime
    ends_at: datetime
    all_day: bool
    is_removed: bool
    places: Optional[int]
    taken: int
    bookings: List[BookingOut]


class DayOut(BaseModel):
    date: date
    today: date
    closed: bool
    bookables: List[BookableDay]
    classes: List[ClassDay]


class FeedIn(BaseModel):
    link: str = Field(min_length=1, max_length=2000)


class PlacesIn(BaseModel):
    default_places: Optional[Places] = None
    class_places: Dict[Annotated[str, StringConstraints(max_length=255)], Places] = Field(max_length=500)


def get_settings(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> CalendarSettings:
    """The calendar of the business that is logged in. It is created on first use, because bookings lock its row."""
    settings = db.get(CalendarSettings, user.business_id)
    if not settings:
        try:
            db.add(CalendarSettings(business_id=user.business_id, hours={}, closed_dates=[], class_places={}))
            db.commit()
        except IntegrityError: # another request created it first
            db.rollback()
        settings = db.get(CalendarSettings, user.business_id)
    return settings


def describe(db: Session, settings: CalendarSettings) -> dict:
    business = db.get(Business, settings.business_id)
    titles = (
        db.query(ClassSession.title)
        .filter(ClassSession.business_id == business.id, ClassSession.is_removed == False, ClassSession.all_day == False)
        .distinct().order_by(ClassSession.title)
    )
    services = db.query(Catalog).filter(Catalog.business_id == business.id, Catalog.is_available == True).order_by(Catalog.name)
    return {
        "timezone": business.timezone or DEFAULT_TIMEZONE,
        "hours": settings.hours,
        "closed_dates": settings.closed_dates,
        "appointment_minutes": settings.appointment_minutes,
        "bookables": [describe_bookable(b) for b in calendar.active_bookables(db, business.id)],
        "services": [{"id": s.id, "name": s.name, "minutes": calendar.service_minutes(s)} for s in services],
        "feed": {
            "linked": settings.feed_url is not None,
            "name": settings.feed_name,
            "synced_at": settings.feed_synced_at,
            "error": settings.feed_error,
            "default_places": settings.default_places,
            "class_places": settings.class_places,
            "classes": [title for (title,) in titles]
        }
    }


def describe_bookable(bookable: Bookable) -> dict:
    return {"id": bookable.id, "name": bookable.name, "details": bookable.details, "hours": bookable.hours}


@router.get("/settings", response_model=SettingsOut)
def read_settings(settings: CalendarSettings = Depends(get_settings), db: Session = Depends(get_db)):
    return describe(db, settings)


@router.put("/settings", response_model=SettingsOut)
def change_settings(payload: SettingsIn, settings: CalendarSettings = Depends(get_settings), db: Session = Depends(get_db)):
    if payload.timezone not in available_timezones():
        raise HTTPException(400, "Choose a time zone from the list.")
    business = db.get(Business, settings.business_id)
    zone_changed = payload.timezone != (business.timezone or DEFAULT_TIMEZONE)
    business.timezone = payload.timezone
    settings.hours = payload.hours
    settings.closed_dates = sorted({day.isoformat() for day in payload.closed_dates})
    settings.appointment_minutes = payload.appointment_minutes
    db.commit()
    if zone_changed and settings.feed_url:
        sync_or_explain(db, business, settings) # class times are stored in the business's own time
    return describe(db, settings)


@router.post("/bookables", response_model=BookableOut, status_code=201)
def add_bookable(payload: BookableIn, settings: CalendarSettings = Depends(get_settings), db: Session = Depends(get_db)):
    """Adds a person, table or room that customers can book."""
    if len(require_free_name(db, settings.business_id, payload.name)) >= MAX_BOOKABLES:
        raise HTTPException(400, f"You can add up to {MAX_BOOKABLES}.")
    bookable = Bookable(business_id=settings.business_id, **payload.model_dump())
    db.add(bookable)
    db.commit()
    return describe_bookable(bookable)


@router.put("/bookables/{bookable_id}", response_model=BookableOut)
def change_bookable(
    bookable_id: UUID, payload: BookableIn,
    settings: CalendarSettings = Depends(get_settings), db: Session = Depends(get_db)
):
    bookable = find_bookable(db, settings.business_id, bookable_id)
    require_free_name(db, settings.business_id, payload.name, bookable_id)
    for field, value in payload.model_dump().items():
        setattr(bookable, field, value)
    db.commit()
    return describe_bookable(bookable)


@router.delete("/bookables/{bookable_id}", status_code=204)
def remove_bookable(bookable_id: UUID, settings: CalendarSettings = Depends(get_settings), db: Session = Depends(get_db)):
    """Stops new bookings. The ones already made stay in the calendar."""
    calendar.lock(db, settings.business_id)
    find_bookable(db, settings.business_id, bookable_id).is_active = False
    db.commit()


def find_bookable(db: Session, business_id: UUID, bookable_id: UUID) -> Bookable:
    bookable = db.query(Bookable).filter(
        Bookable.id == bookable_id, Bookable.business_id == business_id, Bookable.is_active == True
    ).first()
    if not bookable:
        raise HTTPException(404, "This person, table or room is no longer in your calendar.")
    return bookable


def require_free_name(db: Session, business_id: UUID, name: str, own_id: Optional[UUID] = None) -> List[Bookable]:
    """The AI books by name, so each has to be different."""
    bookables = calendar.active_bookables(db, business_id)
    if any(b.name.lower() == name.lower() and b.id != own_id for b in bookables):
        raise HTTPException(400, f"You already have {name}. Use a different name.")
    return bookables


@router.put("/services/{catalog_id}", response_model=ServiceOut)
def change_service_length(
    catalog_id: UUID, payload: ServiceIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    item = db.query(Catalog).filter(Catalog.id == catalog_id, Catalog.business_id == user.business_id).first()
    if not item:
        raise HTTPException(404, "This service is no longer in your catalog.")
    attributes = {key: value for key, value in (item.attributes or {}).items() if key != "duration"}
    item.attributes = {**attributes, "duration": payload.minutes} if payload.minutes else attributes
    db.commit()
    return {"id": item.id, "name": item.name, "minutes": payload.minutes}


@router.get("/day", response_model=DayOut)
def read_day(
    day: Optional[date] = Query(None, alias="date"),
    settings: CalendarSettings = Depends(get_settings), db: Session = Depends(get_db)
):
    """Everything that happens on one day, which is today unless `date` says otherwise."""
    business_id = settings.business_id
    today = calendar.local_now(db.get(Business, business_id)).date()
    day = day or today
    start = datetime.combine(day, time())
    end = start + timedelta(days=1)

    sessions = (
        db.query(ClassSession)
        .filter(ClassSession.business_id == business_id, ClassSession.starts_at < end, ClassSession.ends_at > start)
        .order_by(ClassSession.starts_at, ClassSession.title)
        .all()
    )
    loaded = calendar.standing(db, business_id).options(joinedload(Booking.order).joinedload(Order.customer))
    timed = loaded.filter(
        Booking.bookable_id.isnot(None), Booking.starts_at < end, Booking.ends_at > start
    ).order_by(Booking.starts_at).all()
    in_classes = loaded.filter(
        Booking.class_session_id.in_([s.id for s in sessions])
    ).order_by(Booking.created_at).all()

    bookables = calendar.active_bookables(db, business_id)
    # Someone who was removed still shows up on the days they have bookings.
    removed = {b.bookable_id for b in timed} - {b.id for b in bookables}
    bookables += db.query(Bookable).filter(Bookable.id.in_(removed)).all()

    def open_on(bookable: Bookable) -> list:
        hours = settings.hours if bookable.hours is None else bookable.hours
        return calendar.opening_spans(hours, settings.closed_dates, day) if bookable.is_active else []

    return {
        "date": day,
        "today": today,
        "closed": day.isoformat() in settings.closed_dates,
        "bookables": [
            {
                "id": b.id, "name": b.name, "details": b.details,
                "open": [{"starts_at": opens, "ends_at": closes} for opens, closes in open_on(b)],
                "bookings": [describe_booking(booking) for booking in timed if booking.bookable_id == b.id]
            }
            for b in bookables
        ],
        "classes": [
            {
                "id": s.id, "title": s.title, "location": s.location, "starts_at": s.starts_at, "ends_at": s.ends_at,
                "all_day": s.all_day, "is_removed": s.is_removed, "places": calendar.places_in(settings, s),
                "taken": sum(booking.people for booking in in_classes if booking.class_session_id == s.id),
                "bookings": [describe_booking(booking) for booking in in_classes if booking.class_session_id == s.id]
            }
            for s in sessions
        ]
    }


def describe_booking(booking: Booking) -> dict:
    order = booking.order
    items = (order.details or {}).get("items", []) if order else []
    return {
        "id": booking.id, "order_id": booking.order_id, "bookable_id": booking.bookable_id,
        "starts_at": booking.starts_at, "ends_at": booking.ends_at, "people": booking.people,
        "title": ", ".join(str(item.get("name")) for item in items) if order else booking.note or "Not available",
        "customer_name": order.customer.name if order else None,
        "customer_phone": order.customer.phone_number if order else None
    }


@router.post("/bookings", response_model=BookingOut, status_code=201)
def take_time(payload: BookingIn, settings: CalendarSettings = Depends(get_settings), db: Session = Depends(get_db)):
    """Takes time for a walk-in, a phone booking or a break. The owner may do that outside opening hours too."""
    start, end = payload.starts_at.replace(tzinfo=None), payload.ends_at.replace(tzinfo=None)
    if not timedelta(0) < end - start <= timedelta(days=31):
        raise HTTPException(400, "The end has to be after the start, and at most 31 days later.")
    calendar.lock(db, settings.business_id)
    bookable = find_bookable(db, settings.business_id, payload.bookable_id)
    try:
        calendar.require_no_clash(db, bookable, start, end)
    except CalendarError as e:
        raise HTTPException(409, str(e))
    booking = Booking(
        business_id=settings.business_id, bookable_id=bookable.id, starts_at=start, ends_at=end, note=payload.note or None
    )
    db.add(booking)
    db.commit()
    return describe_booking(booking)


@router.delete("/bookings/{booking_id}", status_code=204)
def free_up_time(booking_id: UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    booking = db.query(Booking).filter(Booking.id == booking_id, Booking.business_id == user.business_id).first()
    if not booking:
        raise HTTPException(404, "This is no longer in your calendar.")
    if booking.order_id:
        raise HTTPException(400, "A customer made this booking. Cancel it as an order, so that they are told.")
    db.delete(booking)
    db.commit()


@router.put("/feed", response_model=SettingsOut)
def link_feed(payload: FeedIn, settings: CalendarSettings = Depends(get_settings), db: Session = Depends(get_db)):
    """Copies classes from the owner's own calendar, and keeps them up to date from then on."""
    try:
        class_schedule.sync(db, db.get(Business, settings.business_id), payload.link)
    except FeedError as e:
        db.rollback()
        raise HTTPException(400, str(e))
    return describe(db, settings)


@router.post("/feed/sync", response_model=SettingsOut)
def sync_feed(settings: CalendarSettings = Depends(get_settings), db: Session = Depends(get_db)):
    if not settings.feed_url:
        raise HTTPException(400, "Link a calendar first.")
    sync_or_explain(db, db.get(Business, settings.business_id), settings)
    return describe(db, settings)


def sync_or_explain(db: Session, business: Business, settings: CalendarSettings):
    try:
        class_schedule.sync(db, business, settings.feed_url)
    except FeedError as e:
        db.rollback()
        settings.feed_error = str(e)[:255]
        db.commit()


@router.put("/feed/places", response_model=SettingsOut)
def change_places(payload: PlacesIn, settings: CalendarSettings = Depends(get_settings), db: Session = Depends(get_db)):
    """How many people fit in a class. Classes without a number can't be booked by customers."""
    settings.default_places = payload.default_places
    settings.class_places = payload.class_places
    db.commit()
    return describe(db, settings)


@router.delete("/feed", response_model=SettingsOut)
def unlink_feed(settings: CalendarSettings = Depends(get_settings), db: Session = Depends(get_db)):
    """Forgets the link and the classes. Ones that customers booked stay visible, marked as removed."""
    calendar.lock(db, settings.business_id)
    settings.feed_url = settings.feed_name = settings.feed_synced_at = settings.feed_error = None
    sessions = db.query(ClassSession).filter(ClassSession.business_id == settings.business_id).all()
    today = calendar.local_now(db.get(Business, settings.business_id)).date()
    class_schedule.drop_classes(db, settings.business_id, sessions, today)
    db.commit()
    return describe(db, settings)
