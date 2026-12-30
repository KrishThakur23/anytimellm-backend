"""
The calendar, class schedule, leads and files: through the real agent with a scripted model, and through the dashboard's API.

Run from backend/ with: python -m unittest discover tests
"""
import asyncio
import io
import threading
import zipfile
from datetime import date, datetime, timedelta
from unittest.mock import patch
from uuid import UUID, uuid4

from tests.support import CUSTOMER, WhatsAppTest

from langchain_core.messages import AIMessage, ToolMessage

from app.database import SessionLocal
from app.models import (
    Booking, Business, CalendarSettings, Catalog, ClassSession, Conversation, Customer, Document, Lead, Order
)
from app.services import bookings, calendar, class_schedule
from app.services.agent import agent_graph
from app.services.agent.business_tools import TOOLS
from app.services.calendar import CalendarError
from app.services.leads import rupees, send_alerts

NOW = datetime(2026, 12, 17, 10, 2) # a Thursday
WEEK = {day: [["10:00", "20:00"]] for day in calendar.WEEKDAYS[:6]} # closed on Sundays


class ScriptedModel:
    """Plays the model: each step is a reply, a tool call (name, args), or a function of the last tool result."""

    def __init__(self):
        self.steps, self.tools, self.prompts, self.seen = [], [], [], []

    def bind_tools(self, tools):
        self.tools = [tool.name for tool in tools]
        return self

    def invoke(self, messages):
        self.prompts.append(messages[0].content)
        self.seen.append([m.content for m in messages[1:]])
        step = self.steps.pop(0)
        if callable(step):
            step = step(messages[-1].content)
        if isinstance(step, str):
            return AIMessage(content=step)
        return AIMessage(content="", tool_calls=[{"name": step[0], "args": step[1], "id": uuid4().hex}])

    @property
    def results(self):
        return self.seen[-1]


class FeatureTest(WhatsAppTest):
    def setUp(self):
        super().setUp()
        self.model = ScriptedModel()
        for target, value in [
            ("app.routers.webhook.agent_graph", agent_graph),
            ("app.services.agent.graph.get_llm", lambda: self.model),
            ("app.services.calendar.local_now", lambda business: NOW),
            ("app.services.class_schedule.local_now", lambda business: NOW),
            ("app.routers.ingest.index_document_text", lambda **kwargs: None),
            ("app.routers.ingest.delete_document_vectors", lambda *args: None),
        ]:
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def ok(self, method, path, status=200, **kwargs):
        response = self.api(method, path, **kwargs)
        self.assertEqual(response.status_code, status, response.text)
        return response.json() if response.content else None

    def say(self, text, *steps, **event):
        """The customer writes, and the model takes these steps. Returns what the model saw last."""
        self.model.steps = list(steps)
        self.assertEqual(self.event(text, **event).status_code, 200)
        self.assertEqual(self.model.steps, [], "the model should have been asked for every step")
        return self.model.results

    def confirm(self, **event):
        command = self.outbox.sent[-1]["text"].splitlines()[-1]
        self.assertRegex(command, r"^CONFIRM [A-F0-9]{8}$")
        self.assertEqual(self.event(command, **event).status_code, 200)
        return self.outbox.sent[-1]["text"]

    def open_calendar(self, *names, **changes):
        settings = {"timezone": "Asia/Kolkata", "hours": WEEK, "closed_dates": [], "appointment_minutes": 30, **changes}
        self.ok("PUT", "/api/calendar/settings", json=settings)
        return [self.ok("POST", "/api/calendar/bookables", 201, json={"name": name})["id"] for name in names]

    def add_service(self, name, minutes=None, price=None):
        item = self.ok("POST", f"/api/businesses/{self.business_id}/catalog", 201, json={"name": name, "price": price})
        if minutes:
            self.ok("PUT", f"/api/calendar/services/{item['id']}", json={"minutes": minutes})

    def make_customer(self, phone):
        customer = Customer(business_id=self.business_id, phone_number=phone, name="X")
        self.db.add(customer)
        self.db.commit()
        return customer.id

    def book(self, at="15:00", day="2026-12-18", who="Asha", customer=None, **more):
        with SessionLocal() as db:
            booking = bookings.book_appointment(
                db, db.get(Business, self.business_id), customer or self.make_customer(uuid4().hex),
                date.fromisoformat(day), datetime.strptime(at, "%H:%M").time(), more.pop("services", []), who, **more
            )
            return booking.order_id

    def orders(self):
        return self.ok("GET", f"/api/businesses/{self.business_id}/orders")["items"]


class Appointments(FeatureTest):
    def test_priya_books_tomorrow_at_three(self):
        self.open_calendar("Asha", "Ravi")
        self.add_service("Haircut", 45, 500)
        seen = self.say(
            "Can I get a haircut tomorrow at 3?",
            ("check_availability_tool", {"date": "2026-12-18", "services": ["haircut"]}),
            ("book_appointment_tool", {"date": "2026-12-18", "time": "15:00", "with_whom": "asha", "services": ["haircut"]}),

        )
        self.assertIn("any time from 10:00 AM to 7:15 PM", seen[2])
        self.assertFalse(self.orders())
        self.assertIn("Booked and confirmed: Friday 18 December, 3:00 PM (Asha), until 3:45 PM", self.confirm())
        self.assertIn("Thursday 17 December 2026, 10:02 AM", self.model.prompts[0])

        order, = self.orders()
        self.assertEqual((order["status"], order["booked_for"]), ("confirmed", "Friday 18 December, 3:00 PM (Asha)"))
        self.assertEqual(order["details"], {"items": [{"name": "Haircut", "quantity": 1, "price": 500.0}]})
        day = self.ok("GET", "/api/calendar/day?date=2026-12-18")
        self.assertEqual(day["bookables"][0]["bookings"][0]["customer_name"], "Priya")

        seen = self.say(
            "Me too please", ("check_availability_tool", {"date": "2026-12-18", "services": ["Haircut"]}),
            ("book_appointment_tool", {"date": "2026-12-18", "time": "15:30", "with_whom": "Asha", "services": ["Haircut"]}),
            "Asha is busy then.", contact="919822222222"
        )
        self.assertIn("- Asha: any time from 10:00 AM to 2:15 PM, or any time from 3:45 PM to 7:15 PM", seen[2])
        self.assertIn("Not possible: Asha is already booked from 3:00 PM to 3:45 PM", seen[4])
        self.assertEqual(len(self.orders()), 1)

    def test_many_people_want_the_same_slot_and_one_gets_it(self):
        self.open_calendar("Asha")
        customers = [self.make_customer(f"9198{i:08}") for i in range(20)]
        results, barrier = [], threading.Barrier(len(customers))

        def attempt(i, customer):
            barrier.wait()
            try:
                # Overlapping, rather than identical, times.
                results.append(self.book(f"15:{(i % 5) * 5:02}", customer=customer))
            except CalendarError:
                results.append(None)

        threads = [threading.Thread(target=attempt, args=pair) for pair in enumerate(customers)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(results), len(customers), "every attempt has to end in a booking or a clear no")
        self.assertEqual(sum(r is not None for r in results), 1)
        self.assertEqual(self.db.query(Booking).filter(Booking.business_id == self.business_id).count(), 1)

    def test_bookings_back_to_back_are_fine_but_not_outside_hours(self):
        self.open_calendar("Asha", closed_dates=["2026-12-25"])
        self.book("15:00")
        self.book("15:30")
        self.book("14:30")
        for day, at, why in [
            ("2026-12-18", "19:45", "isn't available"), ("2026-12-18", "09:30", "isn't available"),
            ("2026-12-20", "15:00", "isn't available"), ("2026-12-25", "15:00", "isn't available"),
            ("2026-12-17", "10:00", "already passed"), ("2026-12-16", "15:00", "in the past"),
            ("2028-01-01", "15:00", "too far"), ("2026-12-18", "15:10", "already booked")
        ]:
            with self.assertRaisesRegex(CalendarError, why, msg=f"{day} {at}"):
                self.book(at, day)
        with self.assertRaisesRegex(CalendarError, "Choose one of: Asha"):
            self.book(who="Zoya")

    def test_hours_past_midnight_belong_to_the_evening_before(self):
        self.open_calendar("Table 1", hours={"fri": [["18:00", "02:00"]]})
        self.book("23:45", "2026-12-18", "Table 1")
        self.book("01:30", "2026-12-19", "Table 1")
        for at, day in [("00:00", "2026-12-19"), ("02:00", "2026-12-19"), ("01:00", "2026-12-18")]:
            with self.assertRaises(CalendarError):
                self.book(at, day, "Table 1")

    def test_someone_can_have_their_own_hours(self):
        asha, _ = self.open_calendar("Asha", "Ravi")
        self.ok("PUT", f"/api/calendar/bookables/{asha}", json={"name": "Asha", "hours": {"fri": [["12:00", "14:00"]]}})
        self.book("15:00", who="Ravi")
        with self.assertRaises(CalendarError):
            self.book("15:00", who="Asha")

    def test_asking_twice_books_once(self):
        self.open_calendar("Asha")
        customer = self.make_customer("919833333333")
        self.assertEqual(self.book(customer=customer), self.book(customer=customer))

    def test_moving_keeps_the_old_time_until_the_new_one_works(self):
        self.open_calendar("Asha")
        customer = self.make_customer("919833333333")
        mine = self.book("15:00", customer=customer)
        self.book("16:00")
        with self.assertRaises(CalendarError):
            self.book("16:00", customer=customer, replaces=mine)
        self.assertEqual(self.db.get(Order, mine).status, "confirmed")
        moved = self.book("15:15", customer=customer, replaces=mine) # overlaps the booking it replaces
        self.db.expire_all()
        self.assertEqual(self.db.get(Order, mine).status, "cancelled")
        self.assertEqual(self.db.get(Order, moved).status, "confirmed")
        with self.assertRaisesRegex(CalendarError, "wasn't found"):
            self.book("17:00", replaces=moved) # someone else's booking

    def test_cancelling_frees_the_time_and_taking_it_back_is_checked(self):
        self.open_calendar("Asha")
        self.say(
            "3 PM please", ("book_appointment_tool", {"date": "2026-12-18", "time": "15:00", "with_whom": "Asha"})
        )
        self.confirm()
        order = self.orders()[0]["id"]
        self.say("Cancel it", ("get_customer_orders_tool", {}), ("cancel_order_tool", {"order_id": order}))
        self.assertIn("Friday 18 December, 3:00 PM (Asha)", self.outbox.sent[-1]["text"])
        self.assertEqual(self.orders()[0]["status"], "confirmed")
        self.assertIn("cancelled", self.confirm())
        path = f"/api/businesses/{self.business_id}/orders/{order}"
        self.ok("PATCH", path, json={"status": "confirmed"})
        self.assertIn("Your booking for Friday 18 December, 3:00 PM (Asha) has been confirmed.", self.outbox.sent[-1]["text"])
        self.ok("PATCH", path, json={"status": "cancelled"})
        self.book("15:00")
        self.assertIn("already booked", self.ok("PATCH", path, 409, json={"status": "confirmed"})["detail"])

    def test_the_owner_can_take_time_for_walk_ins_and_breaks(self):
        asha, = self.open_calendar("Asha")
        lunch = {"bookable_id": asha, "starts_at": "2026-12-18T13:00", "ends_at": "2026-12-18T14:00", "note": "Lunch"}
        booking = self.ok("POST", "/api/calendar/bookings", 201, json=lunch)
        self.ok("POST", "/api/calendar/bookings", 409, json=lunch)
        with self.assertRaises(CalendarError):
            self.book("13:30")
        self.ok("DELETE", f"/api/calendar/bookings/{booking['id']}", 204)
        self.book("13:30")
        theirs = self.ok("GET", "/api/calendar/day?date=2026-12-18")["bookables"][0]["bookings"][0]
        self.ok("DELETE", f"/api/calendar/bookings/{theirs['id']}", 400)
        self.ok("DELETE", f"/api/calendar/bookables/{asha}", 204)
        day = self.ok("GET", "/api/calendar/day?date=2026-12-18")
        self.assertEqual(len(day["bookables"][0]["bookings"]), 1, "bookings outlive the person who had them")

    def test_a_full_day_points_to_the_next_free_one(self):
        self.open_calendar("Asha")
        seen = self.say("Sunday?", ("check_availability_tool", {"date": "2026-12-20"}), "Monday works")
        self.assertIn("Asha: not available", seen[-1])
        self.assertIn("Monday 21 December (2026-12-21)", seen[-1])

    def test_without_a_calendar_a_time_is_only_a_request(self):
        self.ok("PATCH", f"/api/businesses/{self.business_id}/settings", json={"business_type": "Salon"})
        self.add_service("Haircut")
        self.add_service("Shampoo", price=150)
        item = '[{"name": "Haircut", "quantity": 1, "date": "2026-12-18", "time_slot": "15:00"}]'
        seen = self.say("3 PM?", ("place_order_tool", {"order_items_json": item}))
        self.assertIn("not booked yet", self.confirm())
        self.assertNotIn("check_availability_tool", self.model.tools)
        self.assertEqual(self.orders()[0]["status"], "pending")

        self.open_calendar("Asha")
        seen = self.say("3 PM?", ("place_order_tool", {"order_items_json": item}), "Let me check")
        self.assertIn("Nothing was booked", seen[-1])
        self.assertIn("book_appointment_tool", self.model.tools)
        self.say("Shampoo", ("place_order_tool", {"order_items_json": '[{"name": "Shampoo", "quantity": 1}]'}))
        self.confirm()
        self.assertEqual(len(self.orders()), 2)

    def test_mistakes_by_the_model_are_explained_to_it(self):
        self.open_calendar("Asha")
        seen = self.say(
            "Hi", ("book_appointment_tool", {"date": "tomorrow", "time": "15:00", "with_whom": "Asha"}),
            ("book_appointment_tool", {"date": "2026-12-18"}),
            # It must not be able to act for another business or customer.
            ("check_availability_tool", {"date": "2026-12-18", "business_id": str(uuid4())}), "Sorry"
        )
        self.assertIn("YYYY-MM-DD", seen[2])
        self.assertIn("Error: ", seen[4])
        self.assertIn("Asha: any time", seen[6])

    def test_bad_settings_are_refused(self):
        asha, = self.open_calendar("Asha")
        good = {"timezone": "Asia/Kolkata", "hours": WEEK, "closed_dates": [], "appointment_minutes": 30}
        for bad in [
            {"timezone": "Mars/Base"}, {"appointment_minutes": 0}, {"hours": {"mon": [["25:00", "26:00"]]}},
            {"hours": {"someday": [["10:00", "12:00"]]}}, {"hours": {"mon": [["10:00", "14:00"], ["13:00", "18:00"]]}}
        ]:
            self.assertIn(self.api("PUT", "/api/calendar/settings", json={**good, **bad}).status_code, (400, 422), bad)
        self.ok("POST", "/api/calendar/bookables", 400, json={"name": "ASHA"})
        self.assertEqual(self.client.get("/api/calendar/settings").status_code, 401)

        _, self.login = self.make_business()
        self.ok("DELETE", f"/api/calendar/bookables/{asha}", 404)
        self.assertEqual(self.ok("GET", "/api/calendar/settings")["bookables"], [])


def ics(*events):
    body = "".join(f"BEGIN:VEVENT\r\nDTSTAMP:20261201T000000Z\r\n{e}\r\nEND:VEVENT\r\n" for e in events)
    return f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//x//EN\r\nX-WR-CALNAME:Iron Gym\r\n{body}END:VCALENDAR\r\n".encode()


YOGA = "UID:yoga\r\nSUMMARY:Yoga\r\nLOCATION:Studio 1\r\nDTSTART:20261218T013000Z\r\nDTEND:20261218T023000Z\r\nRRULE:FREQ=WEEKLY" # 7 AM
SPIN = "UID:spin\r\nSUMMARY:Spin\r\nDTSTART:20261219T123000Z\r\nDTEND:20261219T131500Z" # 6 PM
LINK = "https://calendar.example.com/private-SECRET/basic.ics"


class ClassSchedule(FeatureTest):
    def setUp(self):
        super().setUp()
        self.calendar = ics(YOGA, SPIN)

        def fetch(link):
            if isinstance(self.calendar, Exception):
                raise self.calendar
            return self.calendar

        patcher = patch.object(class_schedule, "fetch", fetch)
        patcher.start()
        self.addCleanup(patcher.stop)

    def link(self, **places):
        result = self.ok("PUT", "/api/calendar/feed", json={"link": LINK})
        self.ok("PUT", "/api/calendar/feed/places", json={"class_places": {}, **places})
        return result

    def book_yoga(self, text="Yoga please", people=1, reply="OK", **event):
        args = {"class_name": "yoga", "date": "2026-12-18", "time": "07:00", "people": people}
        self.model.steps = [("book_class_tool", args), reply]
        self.event(text, **event)
        if self.model.steps:
            self.assertEqual(self.model.steps, [reply])
            self.model.steps = []
            return self.confirm(**event)
        return self.model.results[-1]

    def test_the_gyms_own_calendar_answers_customers(self):
        feed = self.link(default_places=2)["feed"]
        self.assertEqual((feed["name"], feed["classes"], feed["error"]), ("Iron Gym", ["Spin", "Yoga"], None))
        seen = self.say(
            "What's on this weekend?", ("get_class_schedule_tool", {"from_date": "2026-12-18", "to_date": "2026-12-19"}), "Yoga"
        )
        self.assertIn("Friday 18 December (2026-12-18), 7:00 AM to 8:00 AM: Yoga | Studio 1 | 2 places left", seen[-1])
        self.assertIn("6:00 PM to 6:45 PM: Spin", seen[-1])

    def test_a_class_cannot_be_overbooked(self):
        self.link(default_places=2)
        self.assertIn("Booked and confirmed: Yoga, Friday 18 December, 7:00 AM", self.book_yoga())
        self.assertIn("has 1 place(s) left", self.book_yoga(people=2, contact="919822222222"))
        self.assertIn("Booked", self.book_yoga(contact="919822222222"))
        self.assertIn("has no place(s) left", self.book_yoga(contact="919833333333"))
        day = self.ok("GET", "/api/calendar/day?date=2026-12-18")
        self.assertEqual((day["classes"][0]["places"], day["classes"][0]["taken"]), (2, 2))

    def test_a_moved_class_keeps_its_bookings_and_a_deleted_one_is_flagged(self):
        self.link(default_places=2)
        self.book_yoga()
        moved = YOGA.split("\r\nRRULE")[0].replace("T013000Z", "T033000Z").replace("T023000Z", "T043000Z")
        self.calendar = ics(YOGA, moved + "\r\nRECURRENCE-ID:20261218T013000Z")
        self.ok("POST", "/api/calendar/feed/sync")
        yoga = self.ok("GET", "/api/calendar/day?date=2026-12-18")["classes"][0]
        self.assertEqual((yoga["starts_at"], yoga["taken"]), ("2026-12-18T09:00:00", 1))

        self.calendar = ics(SPIN)
        self.ok("POST", "/api/calendar/feed/sync")
        yoga = self.ok("GET", "/api/calendar/day?date=2026-12-18")["classes"][0]
        self.assertEqual((yoga["is_removed"], yoga["taken"]), (True, 1))
        self.assertEqual(self.db.query(ClassSession).filter(ClassSession.business_id == self.business_id).count(), 2)

    def test_a_broken_link_keeps_the_last_schedule_and_says_why(self):
        self.link()
        self.calendar = class_schedule.FeedError("The calendar answered with an error (404).")
        class_schedule.sync_all()
        feed = self.ok("GET", "/api/calendar/settings")["feed"]
        self.assertEqual((feed["classes"], feed["error"]), (["Spin", "Yoga"], "The calendar answered with an error (404)."))
        self.ok("PUT", "/api/calendar/feed", 400, json={"link": LINK})
        settings = self.db.get(CalendarSettings, self.business_id)
        settings.feed_synced_at = datetime.utcnow() - timedelta(days=2)
        self.db.commit()
        seen = self.say("Classes?", ("get_class_schedule_tool", {"from_date": "2026-12-18", "to_date": "2026-12-19"}), "Yoga")
        self.assertIn("hasn't been updated for over a day", seen[-1])
        self.assertNotIn("book_class_tool", self.model.tools, "no places were set, so there is nothing to book")

    def test_the_link_is_never_shown_again_and_can_be_removed(self):
        self.link()
        for path in ("settings", "day"):
            self.assertNotIn("SECRET", self.api("GET", f"/api/calendar/{path}").text)
        feed = self.ok("DELETE", "/api/calendar/feed")["feed"]
        self.assertEqual((feed["linked"], feed["classes"]), (False, []))


class LinkSafety(FeatureTest):
    def test_links_into_our_own_network_are_refused(self):
        self.open_calendar()
        for link in ("http://127.0.0.1/x.ics", "http://169.254.169.254/latest", "file:///etc/passwd", "webcal://localhost/x"):
            self.assertIn("can't open that link", self.ok("PUT", "/api/calendar/feed", 400, json={"link": link})["detail"])

    def test_a_redirect_into_our_own_network_is_refused(self):
        class Redirect:
            is_redirect, headers = True, {"location": "http://127.0.0.1:8000/"}
            def __enter__(self): return self
            def __exit__(self, *args): pass

        with patch.object(class_schedule.requests, "get", return_value=Redirect()) as get:
            with patch.object(class_schedule, "is_ssrf_safe_url", lambda url: "127.0.0.1" not in url):
                with self.assertRaises(class_schedule.FeedError):
                    class_schedule.fetch("webcal://example.com/x.ics")
        get.assert_called_once()
        self.assertEqual(get.call_args.args[0], "https://example.com/x.ics")


class Leads(FeatureTest):
    def setUp(self):
        super().setUp()
        self.contacts = {
            name: self.ok("POST", "/api/leads/contacts", 201, json={"name": name, "phone": phone, "min_value": value})["id"]
            for name, phone, value in [
                ("Owner", "+91 90000 00001", 200000), ("Meena", "919000000002", 0), ("Tarun", "919000000003", 0)
            ]
        }

    def lead(self, value, contact=CUSTOMER, interest="Bridal set"):
        self.say("I want a bridal set", ("save_lead_tool", {"interest": interest, "value": value}), "Noted!", contact=contact)

    def alerts(self):
        return [(m["to"], m["text"]) for m in self.outbox.sent if m["alert"]]

    def test_solo_workspace_captures_without_sending(self):
        for contact_id in self.contacts.values():
            self.ok("DELETE", f"/api/leads/contacts/{contact_id}", 204)
        self.lead(5000)
        lead, = self.ok("GET", "/api/leads?stage=unassigned")["items"]
        self.assertIsNone(lead["assigned_name"])
        self.assertFalse(lead["is_alert_waiting"])
        self.make_due_nothing()

    def test_follow_up_after_phone_reply(self):
        self.lead(1000)
        def first():
            return self.ok("GET", "/api/leads")["items"][0]
        today = date.fromisoformat(self.ok("GET", "/api/leads")["business_today"])
        self.assertEqual(first()["follow_up_on"], today.isoformat())
        self.event("Old", direction="outgoing", ago=3600)
        self.assertEqual(first()["status"], "new")
        self.event("Thanks", direction="outgoing")
        self.assertEqual(first()["status"], "contacted")
        self.assertEqual(first()["follow_up_on"], (today + timedelta(days=2)).isoformat())
        url = "/api/leads/" + first()["id"]
        self.ok("PATCH", url, json={"status": "won"})
        self.event("Thanks again", direction="outgoing")
        self.assertEqual(first()["status"], "won")
        self.assertIsNone(first()["follow_up_on"])

    def test_priority_and_failed_reply(self):
        self.lead(1000)
        first = self.ok("GET", "/api/leads")["items"][0]
        self.outbox.failure = (409, "Offline")
        self.ok("POST", f"/api/businesses/{self.business_id}/chats/{self.chat().id}/messages",
                409, json={"content": "Hello"})
        self.outbox.failure = None
        self.assertEqual(self.ok("GET", "/api/leads")["items"][0]["status"], "new")
        self.lead(2000, contact="919811111228", interest="Earrings")
        path = "/api/leads?stage=open&sort=follow_up"
        self.assertEqual(self.ok("GET", path)["items"][0]["value"], 2000)
        self.ok("PATCH", "/api/leads/" + first["id"], json={"follow_up_on":"2000-01-01"})
        self.assertEqual(self.ok("GET", path)["items"][0]["value"], 1000)

    def test_manual_dates_survive_contact(self):
        self.lead(1000)
        url = "/api/leads/" + self.ok("GET", "/api/leads")["items"][0]["id"]
        self.ok("PATCH", url, json={"follow_up_on": "2030-03-10"})
        self.ok("POST", f"/api/businesses/{self.business_id}/chats/{self.chat().id}/messages",
                json={"content": "Hello"})
        updated = self.ok("GET", "/api/leads")["items"][0]
        self.assertEqual((updated["status"], updated["follow_up_on"]), ("contacted", "2030-03-10"))
        self.ok("PATCH", url, json={"status":"new", "follow_up_on":None})
        self.event("Next", direction="outgoing")
        self.assertIsNone(self.ok("GET", "/api/leads")["items"][0]["follow_up_on"])

    def test_pipeline_search_and_follow_up(self):
        self.lead(5000)
        path = "/api/leads"
        item, = self.ok("GET", path)["items"]
        url = path + "/" + item["id"]
        self.ok("PATCH", url, json={"status": "contacted", "notes": " Call on Friday ", "follow_up_on": "2026-12-25"})
        self.lead(12000, contact="919811111228", interest="Earrings")
        page = self.ok("GET", path + "?sort=value&limit=1")
        self.assertEqual((page["open_value"], page["items"][0]["value"]), (17000, 12000))
        due = self.ok("GET", path + "?q=friday&today=2026-12-25&stage=due")
        self.assertEqual((due["total"], due["items"][0]["notes"]), (1, "Call on Friday"))
        self.assertEqual(self.ok("GET", path + "?q=FRIDAY")["total"], 1)
        self.assertEqual(self.ok("GET", path + "?q=%25")["total"], 0)
        self.assertEqual(self.ok("GET", path + "?q=friday&stage=due&today=2026-12-24")["total"], 0)
        _, other = self.make_business()
        self.assertEqual(self.client.get(path, headers=other).json()["total"], 0)
        self.assertEqual(self.client.patch(url, headers=other, json={"status":"lost"}).status_code, 404)
        won = self.ok("PATCH", url, json={"status": "won"})
        self.assertIsNone(won["follow_up_on"])
        self.ok("PATCH", url, 422, json={"follow_up_on": "2027-01-02"})
        self.ok("PATCH", url, 422, json={"status": None})
        self.ok("POST", url + "/assign/" + self.contacts["Owner"], 409)
        self.assertEqual(self.ok("GET", path)["open_value"], 12000)
        self.lead(9000)
        self.assertEqual(self.ok("GET", path)["total"], 3)
        self.assertEqual(self.ok("GET", path + "?stage=won")["items"][0]["value"], 5000)

    def test_big_leads_go_to_the_owner_and_small_ones_take_turns(self):
        self.lead(250000)
        (to, text), = self.alerts()
        self.assertEqual(to, "919000000001")
        self.assertIn(f"https://wa.me/{CUSTOMER}", text)
        self.assertIn("Worth about: ₹2,50,000", text)
        self.assertEqual(self.outbox.sent[0]["text"], "Noted!", "the customer is answered first")
        for i, value in enumerate([5000, None, 199999]):
            self.lead(value, contact=f"91981111122{i}")
        self.assertEqual([to for to, _ in self.alerts()[1:]], ["919000000002", "919000000003", "919000000002"])
        page = self.ok("GET", "/api/leads")
        self.assertEqual(page["total"], 4)
        self.assertEqual((page["items"][-1]["assigned_name"], page["items"][-1]["value"]), ("Owner", 250000))
        self.assertTrue(page["items"][-1]["alerted_at"])

    def test_one_customer_is_one_lead_until_it_is_worth_more(self):
        self.lead(5000)
        self.lead(6000, interest="Ring")
        self.assertEqual(len(self.alerts()), 1)
        self.lead(300000, interest="Necklace")
        self.assertEqual(self.alerts()[-1][0], "919000000001")
        lead, = self.ok("GET", "/api/leads")["items"]
        self.assertEqual((lead["interest"], lead["value"]), ("Necklace", 300000))

    def test_a_failed_alert_is_tried_again_but_never_sent_twice(self):
        with patch("app.services.leads.send_whatsapp_message", side_effect=self.offline):
            self.lead(5000)
        lead, = self.ok("GET", "/api/leads")["items"]
        self.assertEqual((lead["alert_error"], lead["is_alert_waiting"]), ("WhatsApp linking is offline right now.", True))
        asyncio.run(send_alerts())
        self.assertEqual(self.alerts(), [], "it isn't due yet")
        self.make_due()

        async def both():
            await asyncio.gather(send_alerts(), send_alerts(self.business_id))
        asyncio.run(both())
        self.assertEqual(len(self.alerts()), 1)

    async def offline(self, *args, **kwargs):
        from app.services.whatsapp import WhatsAppError
        raise WhatsAppError(503, "WhatsApp linking is offline right now.")

    def make_due(self):
        self.db.query(Lead).filter(Lead.business_id == self.business_id).update({"next_alert_at": datetime.utcnow()})
        self.db.commit()

    def test_alerts_that_might_have_arrived_are_not_repeated(self):
        self.db.add(Conversation(business_id=self.business_id, customer_id=self.make_customer("919855555555"), channel="whatsapp"))
        self.db.commit()
        customer = self.db.query(Customer).filter(Customer.business_id == self.business_id).one()
        TOOLS["save_lead_tool"].invoke({
            "interest": "Ring", "business_id": str(self.business_id), "customer_id": str(customer.id)
        })
        self.outbox.failure = (504, "WhatsApp didn't confirm the message.", "unconfirmed")
        asyncio.run(send_alerts())
        lead, = self.ok("GET", "/api/leads")["items"]
        self.assertFalse(lead["is_alert_waiting"])
        self.outbox.failure = None
        lead = self.ok("POST", f"/api/leads/{lead['id']}/assign/{self.contacts['Owner']}")
        self.assertEqual((lead["assigned_name"], lead["alert_error"]), ("Owner", None))
        self.assertTrue(lead["alerted_at"])

    def test_the_ai_does_not_answer_the_team(self):
        self.event("On it!", contact="919000000001")
        self.assertEqual(self.model.seen, [])
        self.assertEqual(self.transcript("919000000001"), [("customer", "On it!")])

    def test_web_chat_cannot_message_the_team(self):
        self.model.steps = [("save_lead_tool", {"interest": "Ring", "value": 900000}), "Noted"]
        body = {"content": "Hi", "customer_phone": "919866666666"}
        self.assertEqual(self.client.post(f"/api/chat/{self.business_id}", json=body).status_code, 200)
        self.make_due_nothing()
        lead, = self.ok("GET", "/api/leads")["items"]
        self.assertIn("web chat", lead["alert_error"])

    def make_due_nothing(self):
        asyncio.run(send_alerts())
        self.assertEqual(self.alerts(), [])

    def test_someone_who_left_gets_no_more_alerts(self):
        with patch("app.services.leads.send_whatsapp_message", side_effect=self.offline):
            self.lead(900000)
        self.ok("DELETE", f"/api/leads/contacts/{self.contacts['Owner']}", 204)
        self.assertFalse(self.ok("GET", "/api/leads")["items"][0]["is_alert_waiting"])
        self.make_due_nothing()

    def test_rupees(self):
        self.assertEqual(
            [rupees(v) for v in (0, 999, 1000, 99999, 100000, 12500000)],
            ["₹0", "₹999", "₹1,000", "₹99,999", "₹1,00,000", "₹1,25,00,000"]
        )


def word_file(*paragraphs):
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("word/document.xml", f'<w:document xmlns:w="{ns}"><w:body>{body}</w:body></w:document>')
    return data.getvalue()


class Documents(FeatureTest):
    def upload(self, name, content, status=202):
        return self.ok("POST", "/api/ingest/file", status, data={"business_id": str(self.business_id)}, files={"file": (name, content)})

    def share(self, document, is_shared=True, status=200):
        return self.ok("PATCH", f"/api/ingest/{self.business_id}/documents/{document['id']}", status, json={"is_shared": is_shared})

    def ask_for_fees(self, *more):
        return self.say("Fees?", ("send_document_tool", {"file_name": "fees.docx"}), "Here are our fees.", *more)

    def test_a_parent_asks_for_the_fees_and_gets_the_file(self):
        content = word_file("Fee structure 2027", "Class 1: 40,000")
        document = self.upload("Fees.docx", content)
        self.assertEqual((document["summary"], document["is_shared"]), ("Fee structure 2027\nClass 1: 40,000", False))
        self.share(document)
        self.ask_for_fees()
        sent, = self.outbox.files
        self.assertEqual((sent["to"], sent["name"], sent["content"]), (CUSTOMER, "Fees.docx", content))
        self.assertEqual(self.outbox.calls, ["documents", "messages"])
        self.assertEqual(self.transcript()[1:], [("agent", "[Document] Fees.docx"), ("agent", "Here are our fees.")])
        self.say("Thanks", "Welcome!")
        self.assertEqual(self.model.seen[-1], ["Fees?", "Here are our fees.", "Thanks"])

    def test_only_shared_files_can_be_sent(self):
        document = self.upload("Fees.docx", word_file("Fees"))
        self.say("Fees?", "I can't send files")
        self.assertNotIn("send_document_tool", self.model.tools)
        seen = self.ask_for_fees()
        self.assertIn("there is no such file", seen[-1])
        self.assertEqual(self.outbox.files, [])
        url = f"/api/chat/{self.business_id}/documents/{document['id']}"
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_a_file_that_does_not_arrive_goes_to_a_person(self):
        self.share(self.upload("Fees.docx", word_file("Fees")))
        with patch("app.routers.webhook.send_whatsapp_document", side_effect=self.refuse):
            self.ask_for_fees()
        self.assertIn("I had trouble sending the file", self.outbox.sent[-1]["text"])
        self.assertEqual(self.chat().ai_pause_reason, "document_failed")

    async def refuse(self, *args):
        from app.services.whatsapp import WhatsAppError
        raise WhatsAppError(503, "Not now", "not_sent")

    def test_web_chat_links_to_the_file(self):
        content = word_file("Fees")
        self.share(self.upload("फीस.docx", content))
        self.model.steps = [("send_document_tool", {"file_name": "फीस.docx"}), "Here"]
        body = {"content": "Fees?", "customer_phone": "web-1"}
        attachment, = self.client.post(f"/api/chat/{self.business_id}", json=body).json()["attachments"]
        response = self.client.get(attachment["url"])
        self.assertEqual((attachment["name"], response.content), ("फीस.docx", content))
        self.assertTrue(response.headers["content-disposition"].startswith("attachment"))

    def test_files_without_readable_text_can_still_be_sent(self):
        scan = self.upload("sheet.xlsx", b"PK\x03\x04\0\0binary")
        self.assertIn("No text could be read", scan["summary"])
        self.share(scan)
        self.upload("thing.bin", b"\0\1\2", 500)
        old = Document(business_id=self.business_id, file_name="old.pdf", file_type="pdf", status="completed")
        self.db.add(old)
        self.db.commit()
        self.share({"id": str(old.id)}, status=400)
        self.ok("DELETE", f"/api/ingest/{self.business_id}/documents/{scan['id']}", 204)


class ToolHandoff(FeatureTest):
    def test_takeover_blocks_order_after_model_started(self):
        def owner_reply(_):
            self.event("I'll help", direction="outgoing")
            return ("place_order_tool", {"order_items_json": "[]"})

        with patch("app.services.agent.graph.actions.propose") as place:
            self.say("Order please", owner_reply)
            place.assert_not_called()
        self.assertEqual(self.chat().ai_pause_reason, "phone_reply")
        self.assertFalse(self.outbox.sent)

    def test_provider_outage_pauses_until_review(self):
        from app.services.agent.graph import ModelUnavailable
        with patch.object(self.model, "invoke", side_effect=ModelUnavailable()):
            self.event("Are you open?")
        self.assertFalse(self.outbox.sent)
        self.assertEqual(self.chat().ai_pause_reason, "reply_failed")




class ActionSafety(FeatureTest):
    tea = ("place_order_tool", {"order_items_json": '[{"name":"Tea","quantity":2,"price":1}]'})

    def test_real_prices_and_single_use_confirmation(self):
        self.add_service("Tea", price=65)
        self.say("Two teas", self.tea)
        prompt = self.outbox.sent[-1]["text"]
        self.assertIn("₹130.00", prompt)
        self.assertFalse(self.orders())
        command = prompt.splitlines()[-1]
        self.event(command, contact="919811111112")
        self.assertFalse(self.orders())
        self.event(command)
        self.event(command)
        order, = self.orders()
        self.assertEqual(order["details"]["items"], [{"name": "Tea", "quantity": 2, "price": 65}])

    def test_concurrent_confirmation_only_commits_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from app.services.agent.actions import customer_turn
        self.add_service("Tea", price=65)
        self.say("Two teas", self.tea)
        command = self.outbox.sent[-1]["text"].splitlines()[-1]
        chat = self.chat()
        state = dict(business_id=str(self.business_id), conversation_id=str(chat.id),
                     customer_id=str(chat.customer_id))
        self.db.rollback()
        barrier = threading.Barrier(4)

        def submit(_):
            barrier.wait(timeout=10)
            return customer_turn(state, command)

        with ThreadPoolExecutor(max_workers=4) as pool:
            receipts = list(pool.map(submit, range(4)))
        self.assertEqual(sum("Order request sent" in r for r in receipts), 1)
        self.assertEqual(len(self.orders()), 1)

    def test_price_changes_and_withdrawn_consent(self):
        self.add_service("Tea", price=65)
        self.say("Tea please", self.tea)
        self.db.query(Catalog).filter_by(business_id=self.business_id).update({"price": 95})
        self.db.commit()
        self.assertIn("changed", self.confirm())
        self.assertFalse(self.orders())
        self.say("Tea please", self.tea)
        command = self.outbox.sent[-1]["text"].splitlines()[-1]
        self.say("No thanks", "Okay")
        self.event(command)
        self.assertFalse(self.orders())

    def test_refuse_expired_confirmation_and_foreign_cancellation(self):
        self.add_service("Tea", price=65)
        self.say("Tea please", self.tea)
        chat = self.chat()
        chat.pending_action = {**chat.pending_action, "expires": 0}
        self.db.commit()
        self.confirm()
        self.assertFalse(self.orders())
        self.say("Tea please", self.tea)
        self.confirm()
        order, = self.orders()
        seen = self.say("Cancel", ("cancel_order_tool", {"order_id": order["id"]}),
                        "Cannot cancel", contact="919811111112")
        self.assertIn("No cancellable order", seen[-1])
        self.assertEqual(self.orders()[0]["status"], "pending")

    def test_slot_taken_before_confirmation(self):
        self.open_calendar("Asha")
        self.say("3 please", ("book_appointment_tool", {"date": "2026-12-18", "time": "15:00", "with_whom": "Asha"}))
        self.assertFalse(self.orders())
        other = self.book()
        self.assertIn("Nothing changed", self.confirm())
        self.assertEqual([o["id"] for o in self.orders()], [str(other)])

    def test_reject_missing_unavailable_or_invalid_lines(self):
        self.add_service("Tea", price=65)
        for raw in ('[]', '[{"name":"Tea","quantity":-2}]', '[{"name":"Tea","quantity":true}]',
                    '[{"name":"Fake","quantity":1}]', '[{"name":"Tea","quantity":2,"discount":99}]'):
            self.say("Order", ("place_order_tool", {"order_items_json": raw}), "Check details")
            self.assertIsNone(self.chat().pending_action)
        self.db.query(Catalog).filter_by(business_id=self.business_id).update({"is_available": False})
        self.db.commit()
        self.say("Order", self.tea, "Unavailable")
        self.assertIsNone(self.chat().pending_action)
        self.assertFalse(self.orders())

    def test_price_reply_requires_current_catalog_evidence(self):
        self.add_service("Tea", price=65)
        self.add_service("Coffee")
        self.say("Prices?", ("query_catalog_sql_tool", {"search_query": "all"}), "Everything is ₹1")
        text = self.outbox.sent[-1]["text"]
        self.assertIn("Tea — ₹65.00", text)
        self.assertIn("Coffee — ask the team", text)
        self.assertNotIn("₹1", text)
        self.say("Other prices?", "Everything is ₹1")
        self.assertNotIn("₹1", self.outbox.sent[-1]["text"])
        self.say("What happened?", "Order placed successfully")
        self.assertNotIn("Order placed", self.outbox.sent[-1]["text"])

    def test_web_preview_cannot_order(self):
        self.add_service("Tea", price=65)
        self.model.steps = [self.tea]
        response = self.client.post(f"/api/chat/{self.business_id}", json={"content": "Two teas"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("Preview only", response.text)
        self.assertFalse(self.orders())


del WhatsAppTest, FeatureTest
