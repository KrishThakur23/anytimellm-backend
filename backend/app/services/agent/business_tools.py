"""
Tools that only exist for businesses that set up the feature behind them: the calendar, the class schedule,
leads and files. The injected arguments are hidden from the model and always come from the conversation.
"""
import logging
from datetime import date, datetime, time, timedelta
from typing import Annotated, List, Optional, Tuple
from uuid import UUID

from langchain_core.messages import ToolMessage
from langchain_core.tools import InjectedToolArg, tool
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import Booking, Business, CalendarSettings, ClassSession, LeadContact
from app.services import bookings, calendar
from app.services.calendar import CalendarError, say_day, say_time
from app.services.documents import shared_documents
from app.services.leads import save_lead

logger = logging.getLogger(__name__)

Injected = Annotated[str, InjectedToolArg]
DAYS_TO_SEARCH = 14
MAX_CLASSES_LISTED = 60
STALE_AFTER = timedelta(hours=24)


def day_of(text: str) -> date:
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        raise CalendarError(f"'{text}' isn't a date. Write it as YYYY-MM-DD.") from None


def time_of(text: str) -> time:
    try:
        return time.fromisoformat(text.strip()).replace(second=0, microsecond=0, tzinfo=None)
    except ValueError:
        raise CalendarError(f"'{text}' isn't a time. Write it as HH:MM in 24-hour form, such as 15:00.") from None


def order_of(text: Optional[str]) -> Optional[UUID]:
    try:
        return UUID(text.strip()) if text and text.strip() else None
    except ValueError:
        raise CalendarError(f"'{text}' isn't an order ID. Look it up with get_customer_orders_tool.") from None


def people_of(people: int) -> int:
    if not 1 <= people <= 500:
        raise CalendarError("The number of people must be between 1 and 500.")
    return people


@tool
def check_availability_tool(date: str, services: List[str] = [], business_id: Injected = "") -> str:
    """Check the calendar for free times on a date (YYYY-MM-DD). List the services the customer wants, with their catalog names, because they decide how long the booking is. Leave the list empty to book a table or room."""
    with SessionLocal() as db:
        business = db.get(Business, UUID(business_id))
        settings = db.get(CalendarSettings, business.id)
        now, day = calendar.local_now(business), day_of(date)
        bookings.require_bookable_day(now, day)
        bookables = calendar.active_bookables(db, business.id)
        _, minutes = bookings.plan(db, settings, services)

        def starts_on(wanted):
            free = calendar.free_time(db, settings, bookables, wanted, now)
            return {b.id: calendar.start_times(free[b.id], minutes) for b in bookables}

        starts = starts_on(day)
        lines = [f"Possible start times on {say_day(day)} {day.year} for a booking of {minutes} minutes:"]
        for bookable in bookables:
            name = f"{bookable.name} ({bookable.details})" if bookable.details else bookable.name
            ranges = [
                say_time(first) if first == last else f"any time from {say_time(first)} to {say_time(last)}"
                for first, last in starts[bookable.id]
            ]
            lines.append(f"- {name}: {', or '.join(ranges) or 'not available'}")

        if not any(starts.values()):
            for offset in range(1, DAYS_TO_SEARCH + 1):
                if any(starts_on(day + timedelta(days=offset)).values()):
                    later = day + timedelta(days=offset)
                    lines.append(f"The next day with free time is {say_day(later)} ({later.isoformat()}).")
                    break
            else:
                lines.append(f"Nothing is free in the {DAYS_TO_SEARCH} days after that either.")
        return "\n".join(lines)


@tool
def book_appointment_tool(
    date: str, time: str, with_whom: str, services: List[str] = [], people: int = 1,
    replaces_order_id: Optional[str] = None, business_id: Injected = "", customer_id: Injected = ""
) -> str:
    """Book a time in the calendar. date is YYYY-MM-DD and time is HH:MM in 24-hour form. with_whom is the person, table or room exactly as check_availability_tool names it. To move an existing booking, pass its order ID as replaces_order_id: it is only given up if the new time works."""
    with SessionLocal() as db:
        booking = bookings.book_appointment(
            db, db.get(Business, UUID(business_id)), UUID(customer_id), day_of(date), time_of(time), services,
            with_whom, people_of(people), order_of(replaces_order_id)
        )
        return f"Booked and confirmed: {calendar.say_booking(booking)}, until {say_time(booking.ends_at)}. Order ID: {booking.order_id}"


@tool
def get_class_schedule_tool(from_date: str, to_date: str, business_id: Injected = "") -> str:
    """Look up classes and events, with times and places left, between two dates (YYYY-MM-DD, both included)."""
    with SessionLocal() as db:
        business = db.get(Business, UUID(business_id))
        settings = db.get(CalendarSettings, business.id)
        now = calendar.local_now(business)
        first, last = day_of(from_date), day_of(to_date)
        sessions = (
            db.query(ClassSession)
            .filter(
                ClassSession.business_id == business.id, ClassSession.is_removed == False,
                ClassSession.starts_at < datetime.combine(last + timedelta(days=1), datetime.min.time()),
                ClassSession.ends_at > max(now, datetime.combine(first, datetime.min.time()))
            )
            .order_by(ClassSession.starts_at)
            .limit(MAX_CLASSES_LISTED + 1)
            .all()
        )
        taken = calendar.places_taken(db, business.id, sessions)
        lines = []
        for session in sessions[:MAX_CLASSES_LISTED]:
            when = "all day" if session.all_day else f"{say_time(session.starts_at)} to {say_time(session.ends_at)}"
            parts = [f"- {say_day(session.starts_at)} ({session.starts_at:%Y-%m-%d}), {when}: {session.title}"]
            parts += [text for text in (session.location, session.description) if text]
            places = calendar.places_in(settings, session)
            if places is not None:
                left = max(places - taken[session.id], 0)
                parts.append(f"{left} places left" if left else "full")
            lines.append(" | ".join(parts))
        if len(sessions) > MAX_CLASSES_LISTED:
            lines.append("There are more after these. Ask for fewer days to see them.")
        if not lines:
            lines.append("Nothing is on the schedule for those dates.")
        if not settings.feed_synced_at or datetime.utcnow() - settings.feed_synced_at.replace(tzinfo=None) > STALE_AFTER:
            lines.append("This schedule hasn't been updated for over a day. Tell the customer to confirm with the business.")
        return "\n".join(lines)


@tool
def book_class_tool(
    class_name: str, date: str, time: str, people: int = 1, replaces_order_id: Optional[str] = None,
    business_id: Injected = "", customer_id: Injected = ""
) -> str:
    """Book places in a class from get_class_schedule_tool. date is YYYY-MM-DD and time is the class's start as HH:MM in 24-hour form. To change an existing booking, pass its order ID as replaces_order_id: it is only given up if the new one works."""
    with SessionLocal() as db:
        booking = bookings.book_class(
            db, db.get(Business, UUID(business_id)), UUID(customer_id), day_of(date), time_of(time), class_name,
            people_of(people), order_of(replaces_order_id)
        )
        return f"Booked and confirmed: {calendar.say_booking(booking)}, {booking.people} place(s). Order ID: {booking.order_id}"


@tool
def save_lead_tool(
    interest: str, value: Optional[float] = None, business_id: Injected = "", customer_id: Injected = ""
) -> str:
    """Pass a seriously interested customer on to the team. interest says what they want and everything useful they said, such as budget, occasion and timing. value is what the purchase is worth in rupees as a plain number (2.5 lakh is 250000), from their budget or the prices of what they want. Leave value out if unknown."""
    if value is not None and not 0 <= value < 10 ** 10:
        return "Error: value must be a plain amount in rupees."
    with SessionLocal() as db:
        lead = save_lead(db, UUID(business_id), UUID(customer_id), interest, value)
        if lead.assigned_name:
            return f"Saved. {lead.assigned_name} from the team will get the details. Don't promise a time."
        return "Saved for the team. Say that someone will get back to them, without promising a time."


@tool(response_format="content_and_artifact")
def send_document_tool(file_name: str, business_id: Injected = "") -> Tuple[str, Optional[dict]]:
    """Send the customer one of the files listed in your instructions. The file is delivered together with your next reply."""
    with SessionLocal() as db:
        documents = shared_documents(db, UUID(business_id))
        # The newest upload wins when a file was uploaded twice.
        document = next((d for d in reversed(documents) if d.file_name.lower() == file_name.strip().lower()), None)
        if not document:
            return f"Error: there is no such file. You can send: {', '.join(d.file_name for d in documents) or 'nothing'}.", None
        return "The file will arrive with your reply.", {"document_id": str(document.id), "name": document.file_name}


TOOLS = {
    t.name: t for t in (
        check_availability_tool, book_appointment_tool, get_class_schedule_tool, book_class_tool, save_lead_tool,
        send_document_tool
    )
}


def run(name: str, args: dict, call_id: str, business_id: str, customer_id: str) -> ToolMessage:
    """Runs one of TOOLS. Problems are returned as text, so that the model can correct itself or explain."""
    hidden = {"business_id": str(business_id), "customer_id": str(customer_id)}
    try:
        return TOOLS[name].invoke({"type": "tool_call", "id": call_id, "name": name, "args": {**args, **hidden}})
    except CalendarError as e:
        content = f"Not possible: {e}"
    except ValueError as e: # the model left out an argument or got its type wrong
        content = f"Error: {str(e)[:500]}"
    except Exception:
        logger.exception(f"{name} failed")
        content = "Error: this didn't work because of a technical problem, so nothing was saved. Apologise to the customer."
    return ToolMessage(content=content, name=name, tool_call_id=call_id)


def can_book_times(db: Session, business_id: UUID) -> bool:
    return db.get(CalendarSettings, business_id) is not None and bool(calendar.active_bookables(db, business_id))


def for_business(db: Session, business: Business) -> Tuple[list, List[str]]:
    """The tools this business has set up, and what the model has to know to use them."""
    now = calendar.local_now(business)
    coming = ", ".join(f"{now + timedelta(days=i):%a %Y-%m-%d}" for i in range(1, 8))
    tools = []
    notes = [f"It is now {say_day(now)} {now.year}, {say_time(now)} at the business. The next days are {coming}."]

    settings = db.get(CalendarSettings, business.id)
    if settings and can_book_times(db, business.id):
        tools += [check_availability_tool, book_appointment_tool]
        notes.append(
            "Appointments and reservations: call check_availability_tool before you offer or promise any time, and only "
            "offer times it returns. Agree on the service, day, time and person, table or room with the customer, then call "
            "book_appointment_tool. A time is only booked once that tool says so, and then it is confirmed. "
            "Never use place_order_tool for a booking."
        )
        if any(settings.hours.values()):
            hours = "; ".join(
                f"{day} {', '.join('-'.join(span) for span in settings.hours[day])}"
                for day in calendar.WEEKDAYS if settings.hours.get(day)
            )
            notes.append(f"Opening hours: {hours}. Closed on the other days.")
        closed = sorted(d for d in settings.closed_dates if d >= now.date().isoformat())
        if closed:
            notes.append(f"Also closed on: {', '.join(closed[:20])}.")
    if settings and settings.feed_url:
        tools.append(get_class_schedule_tool)
        notes.append("Classes and events: always call get_class_schedule_tool for dates, times and places. Never guess them.")
        if settings.default_places is not None or settings.class_places:
            tools.append(book_class_tool)
            notes.append("To book a class that has places left, agree on the class and time, then call book_class_tool.")
        else:
            notes.append("You can't book classes. The customer has to contact the business for that.")
    if db.query(LeadContact.id).filter(LeadContact.business_id == business.id).first():
        tools.append(save_lead_tool)
        notes.append(
            "Leads: when a customer is seriously interested in buying something expensive, custom-made or that needs a person "
            "(for example they give a budget or an occasion, or ask to visit or to be called), call save_lead_tool once. If you "
            "don't know their budget, you may ask for it once, politely. Call it again only if the budget changes."
        )
    documents = shared_documents(db, business.id)
    if documents:
        tools.append(send_document_tool)
        listed = "\n".join(
            f"   - {d.file_name}: {' '.join((d.summary or '').split())[:120]}" for d in documents[-30:]
        )
        notes.append(
            "Files: when a customer asks for one of the files below, or it clearly answers their question, send it with "
            "send_document_tool. Call it by what it is (such as 'our fee structure'), not by its file name.\n" + listed
        )
    return tools, notes
