"""Keeps a copy of the classes on a business's own calendar, read from that calendar's iCal link."""
import hashlib
import logging
import math
import re
import time as clock
from datetime import date, datetime, time, timedelta, timezone
from typing import Dict, Optional, Tuple, Union
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import icalendar
import recurring_ical_events
import requests
from bs4 import BeautifulSoup
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import Booking, Business, CalendarSettings, ClassSession
from app.services.calendar import DEFAULT_TIMEZONE, local_now, lock
from app.services.security import is_ssrf_safe_url

logger = logging.getLogger(__name__)

DAYS_AHEAD = 60
MAX_BYTES = 5 * 1024 * 1024
MAX_CLASSES = 2000
MAX_REDIRECTS = 5
MAX_SECONDS = 30


class FeedError(Exception):
    """A calendar link that can't be used. The message can be shown to the owner."""


def fetch(link: str) -> bytes:
    """
    Downloads a calendar. A private calendar link works like a password, so it must stay out of the logs.
    That is also why this doesn't use httpx, which logs every address it opens.
    """
    url = re.sub(r"^webcals?://", "https://", link.strip(), flags=re.IGNORECASE)
    deadline = clock.monotonic() + MAX_SECONDS
    for _ in range(MAX_REDIRECTS):
        if not is_ssrf_safe_url(url):
            raise FeedError("We can't open that link. Paste the full iCal link, starting with https://.")
        try:
            with requests.get(
                url, headers={"User-Agent": "Mozilla/5.0 AnytimeLLM Bot"}, timeout=15, stream=True, allow_redirects=False
            ) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers["location"])
                    continue
                if response.status_code != 200:
                    raise FeedError(
                        f"The calendar answered with an error ({response.status_code}). "
                        "Copy the link again from your calendar's settings."
                    )
                data = bytearray()
                for chunk in response.iter_content(64 * 1024):
                    data += chunk
                    if len(data) > MAX_BYTES:
                        raise FeedError("That calendar is too big. Link one that only has your classes.")
                    if clock.monotonic() > deadline:
                        raise FeedError("That calendar took too long to download. Try again in a few minutes.")
                return bytes(data)
        except requests.RequestException:
            raise FeedError("We couldn't reach that calendar. Check the link, or try again in a few minutes.") from None
    raise FeedError("That link keeps redirecting. Copy it again from your calendar's settings.")


def read_classes(data: bytes, zone: ZoneInfo, first_day: date) -> Tuple[Optional[str], Dict[str, dict]]:
    """The calendar's name, and its classes from `first_day` on by a key that outlives changes to a class."""
    if b"BEGIN:VCALENDAR" not in data[:1000]:
        raise FeedError("That link opens a web page, not a calendar. Copy the iCal link, which usually ends in .ics.")
    start = datetime.combine(first_day, time(), zone)
    try:
        calendar = icalendar.Calendar.from_ical(data)
        calendar.subcomponents = [
            part for part in calendar.subcomponents if part.name != "VEVENT" or is_usable(part)
        ]
        query = recurring_ical_events.of(calendar, skip_bad_series=True)
        occurrences = query.occurrences_between(start, start + timedelta(days=DAYS_AHEAD))
        name = str(calendar.get("X-WR-CALNAME", "")).strip()[:255] or None
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as e:
        logger.warning(f"Could not read a linked calendar: {type(e).__name__}")
        raise FeedError("We couldn't read that calendar. Check that the link is the iCal one.") from None
    if len(occurrences) > MAX_CLASSES:
        raise FeedError(f"That calendar has over {MAX_CLASSES} events in {DAYS_AHEAD} days. Link one that only has your classes.")

    classes = {}
    for occurrence in occurrences:
        event = occurrence.as_component(keep_recurrence_attributes=True)
        title = str(event.get("SUMMARY", "")).strip()[:255]
        if not title or event.get("STATUS") == "CANCELLED" or event.get("CLASS") in ("PRIVATE", "CONFIDENTIAL"):
            continue

        # A class in a series is known by the time it was first planned for, so moving it doesn't make it a new one.
        planned = ""
        if occurrence.recurrence_ids:
            planned = occurrence.recurrence_ids[0].isoformat()
        elif "RRULE" in event or "RDATE" in event:
            planned = on_clock(occurrence.start, timezone.utc).isoformat()
        key = hashlib.sha256(f"{occurrence.uid}\n{planned}".encode()).hexdigest()

        classes[key] = {
            "title": title,
            "location": plain_text(event.get("LOCATION"), 255),
            "description": plain_text(event.get("DESCRIPTION"), 500),
            "starts_at": on_clock(occurrence.start, zone),
            "ends_at": on_clock(occurrence.end, zone),
            "all_day": not isinstance(occurrence.start, datetime),
            "is_removed": False
        }
    return name, classes


def is_usable(event) -> bool:
    """False for a malformed event, so that it doesn't cost the owner the rest of the calendar."""
    try:
        event["DTSTART"].dt
        rules = event.get("RRULE") or []
        rules = rules if isinstance(rules, list) else [rules]
        rates = [
            (str(rule["FREQ"][0]).upper(), math.prod(len(rule.get(part) or [1]) for part in ("BYHOUR", "BYMINUTE", "BYSECOND")))
            for rule in rules
        ]
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        return False
    # A rule such as "every second" would keep the server busy for hours.
    if any(every not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY") or times_a_day > 24 for every, times_a_day in rates):
        raise FeedError(
            f'"{str(event.get("SUMMARY", "An event"))[:80]}" repeats too many times a day. '
            "Add it to your calendar as separate events, then link it again."
        )
    return True


def on_clock(moment: Union[date, datetime], zone) -> datetime:
    """`moment` as a clock in `zone` shows it, without a zone. Times that never had one are kept as they are."""
    if not isinstance(moment, datetime):
        return datetime.combine(moment, time())
    return moment.astimezone(zone).replace(tzinfo=None) if moment.tzinfo else moment


def plain_text(value, limit: int) -> Optional[str]:
    """Google Calendar puts HTML in descriptions."""
    text = BeautifulSoup(str(value or ""), "html.parser").get_text(" ", strip=True)
    return text[:limit] or None


def sync(db: Session, business: Business, link: str):
    """Makes the stored classes match the calendar at `link`. If it can't be read, raises FeedError and changes nothing."""
    today = local_now(business).date()
    zone = ZoneInfo(business.timezone or DEFAULT_TIMEZONE)
    business_id = business.id
    db.commit() # gives the database connection back while the calendar downloads

    name, classes = read_classes(fetch(link), zone, today)

    lock(db, business_id)
    settings = db.get(CalendarSettings, business_id)
    settings.feed_url = link.strip()
    settings.feed_name = name
    settings.feed_synced_at = datetime.utcnow()
    settings.feed_error = None

    stored = {s.source_key: s for s in db.query(ClassSession).filter(ClassSession.business_id == business_id)}
    for key, details in classes.items():
        session = stored.pop(key, None)
        if not session:
            session = ClassSession(business_id=business_id, source_key=key)
            db.add(session)
        for field, value in details.items():
            setattr(session, field, value)
    drop_classes(db, business_id, list(stored.values()), today)
    db.commit()


def drop_classes(db: Session, business_id, sessions, today: date):
    """Forgets classes that are over or gone from the calendar, except those people booked."""
    booked = {
        session_id for (session_id,) in
        db.query(Booking.class_session_id).filter(Booking.business_id == business_id, Booking.class_session_id.isnot(None))
    }
    for session in sessions:
        if session.id not in booked:
            db.delete(session)
        elif session.ends_at.date() >= today:
            session.is_removed = True


def sync_all():
    """Background job. A calendar that can't be read keeps its last known classes, and the owner is shown why."""
    db = SessionLocal()
    try:
        linked = db.query(CalendarSettings.business_id).filter(CalendarSettings.feed_url.isnot(None)).all()
        for (business_id,) in linked:
            try:
                settings = db.get(CalendarSettings, business_id)
                try:
                    sync(db, db.get(Business, business_id), settings.feed_url)
                except FeedError as e:
                    db.rollback()
                    settings.feed_error = str(e)[:255]
                    db.commit()
            except Exception:
                db.rollback()
                logger.exception(f"Could not sync the class schedule of business {business_id}")
    finally:
        db.close()
