"""Calendar booking contracts, up to the boundary of the Google HTTP client."""
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from lectro import google_calendar as calendar
from lectro.schedule import COURSE, Lesson, MOSCOW
from lectro.storage import Store
from tests.test_web import request, signed


OPTIONS = "/api/calendar-options"
PREPARE = "/api/calendar-prepare"
HANDOFF = "/api/calendar-google"
TOKEN = "temporary-google-test-token"
CALENDAR = {"id": "test@group.calendar.google.com"}
EVENTS = "/test%40group.calendar.google.com/events"
URL = "https://calendar.google.com/calendar/event?eid=test"
NOW = datetime(2026, 12, 4, 12, 0, 25, tzinfo=MOSCOW)
SLOT = datetime(2026, 12, 5, 17, tzinfo=MOSCOW)
SEMINAR = datetime(2026, 12, 6, 19, 40, tzinfo=MOSCOW)
MINUTE = timedelta(minutes=1)
OTHER = "Другая дисциплина"


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz)


def lesson(key, at, kind="seminar", group=1, course=COURSE):
    return Lesson(key, "Практика https://private.invalid/link", kind, group, at, at+80*MINUTE,
                  course, "https://private.invalid/room")


class CalendarTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.store = self.enterContext(closing(Store(str(Path(tmp) / "db"))))
        self.enterContext(patch("lectro.web.database", return_value=self.store))
        self.enterContext(patch("lectro.web.datetime", Clock))
        self.enterContext(patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "unit-test-token",
                                                 "LECTRO_GOOGLE_CLIENT_ID": "test.apps.googleusercontent.com"}))
        self.google = self.enterContext(patch.object(calendar, "_api"))
        self.auth = signed(100, issued=int(NOW.timestamp()))
        self.other = signed(200, issued=int(NOW.timestamp()))
        lecture = datetime(2026, 12, 3, 19, 40, tzinfo=MOSCOW)
        self.target = lesson("seminar", SEMINAR)
        self.schedule = [
            lesson("old", lecture-timedelta(days=14), "lecture", None),
            lesson("past", lecture-timedelta(days=13)),
            lesson("lecture", lecture, "lecture", None),
            lesson("wrong", SLOT, group=2),
            lesson("extra", SLOT, course="Не выбран"),
            lesson("class", SLOT+70*MINUTE, "class", 2, OTHER),
            self.target, lesson("common", SEMINAR+timedelta(days=1), group=None),
        ]
        self.store.replace_schedule(self.schedule, NOW)
        self.store.subscribe(100, COURSE, 1, NOW)
        self.store.subscribe(100, OTHER, 2, NOW)

    def state(self):
        code, result = request("/api/state", token=self.auth)
        self.assertEqual(code, 200)
        return result

    def choose(self, start=SLOT, key="seminar", minutes=45):
        return request(PREPARE, "POST", self.auth, {"key": key, "minutes": minutes,
                                                   "starts_at": start.isoformat()})

    def ticket(self, *args, **kwargs):
        code, result = self.choose(*args, **kwargs)
        self.assertEqual(code, 200, result)
        return result["ticket"]

    def send(self, ticket, **kwargs):
        return request(HANDOFF, "POST", data={"ticket": ticket, "access_token": TOKEN, **kwargs})

    def event(self, start=SLOT, key="seminar"):
        with closing(sqlite3.connect(self.store.path)) as db:
            identity, = db.execute("SELECT event_id FROM calendar_bookings WHERE user_id=? AND seminar_key=?",
                                   (100, key)).fetchone()
        return {"id": identity, "htmlLink": URL, "etag": "etag-1", "status": "confirmed",
                "start": {"dateTime": start.isoformat()}, "end": {"dateTime": (start+45*MINUTE).isoformat()},
                "extendedProperties": {"private": {"lectroBooking": identity}}}

    def book(self):
        ticket = self.ticket()
        self.google.side_effect = [CALENDAR, self.event()]
        code, result = self.send(ticket)
        self.assertEqual(code, 200, result)
        return result

    def template(self, result, dates="20261205T140000Z/20261205T144500Z"):
        url = result["template_url"]
        self.assertTrue(url.isascii())
        self.assertNotRegex(url, r"\s")
        parts = urlsplit(url)
        self.assertEqual((parts.scheme, parts.netloc, parts.path, parts.fragment),
                         ("https", "calendar.google.com", "/calendar/r/eventedit", ""))
        query = parse_qs(parts.query, keep_blank_values=True, strict_parsing=True, errors="strict")
        self.assertEqual(set(query), {"action", "dates", "stz", "etz", "text", "details"})
        self.assertTrue(all(len(values) == 1 for values in query.values()))
        values = {k: v[0] for k, v in query.items()}
        self.assertEqual(values["action"], "TEMPLATE")
        self.assertEqual(values["dates"], dates)
        self.assertEqual((values["stz"], values["etz"]), ("Europe/Moscow", "Europe/Moscow"))
        self.assertIn(COURSE, values["text"])
        self.assertIn("06.12.2026 в 19:40", values["details"])
        self.assertIn("Группа 1", values["details"])
        for secret in (TOKEN, "unit-test-token", "private.invalid", "apps.googleusercontent.com",
                       self.auth, "query_id", "access_token", "ticket=", "user_id", CALENDAR["id"]):
            self.assertNotIn(secret, str(values))
        return values

    def test_next_seminar_matches_group_across_schedule_absence_and_library(self):
        state = self.state()
        self.assertEqual(state["preparation"], [])
        target = state["next_seminar"]
        self.assertEqual((target["key"], target["group_id"], target["booking"]), ("seminar", 1, None))
        self.assertEqual(datetime.fromisoformat(target["starts_at"]), SEMINAR)
        schedule = {row["key"]: row["calendar"] for row in state["lessons"]}
        self.assertEqual(schedule["seminar"], target)
        self.assertIsNone(schedule["class"])
        self.assertNotIn("wrong", schedule)
        for key in ("old", "lecture"):
            self.store.mark_lesson(100, key, 1, False, None, NOW)
        state = self.state()
        for collection, key in [("preparation", "key"), ("library", "lesson_key")]:
            rows = {r[key]: r["calendar"] for r in state[collection]}
            self.assertEqual(rows["lecture"], target)
            self.assertIsNone(rows["old"])  # Never move a previous absence to another seminar.
        self.store.subscribe(100, COURSE, 0, NOW)
        self.assertEqual(self.state()["next_seminar"]["key"], "common")
        self.google.assert_not_called()

    def test_calendar_matches_the_seminar_selected_for_a_missed_lecture_even_if_slots_tie(self):
        rival = replace(self.target, key="seminar-z", title="Другой семинар в то же время")
        self.store.replace_schedule([*self.schedule, rival], NOW)
        self.store.mark_lesson(100, "lecture", 1, False, None, NOW)
        state = self.state()
        missed, = state["preparation"]
        self.assertEqual(missed["seminar"]["title"], self.target.title)
        self.assertEqual(missed["calendar"]["key"], self.target.key)
        self.assertEqual(missed["calendar"], state["next_seminar"])

    def test_only_future_subscribed_seminars_and_authenticated_users(self):
        for route in (OPTIONS, PREPARE):
            data = {"key": "seminar", "minutes": 45, "starts_at": SLOT.isoformat(), "user_id": 100}
            self.assertEqual(request(route, "POST", data=data)[0], 401)
            self.assertEqual(request(route, "POST", self.other, data)[0], 409)
            for key in ("past", "wrong", "class", "lecture", "unknown", "extra"):
                self.assertEqual(request(route, "POST", self.auth, dict(data, key=key))[0], 409)
            for key in (False, "", None):
                self.assertEqual(request(route, "POST", self.auth, dict(data, key=key))[0], 400)
            for minutes in (True, 20, "45", 61, 0):
                self.assertEqual(request(route, "POST", self.auth, dict(data, minutes=minutes))[0], 400)
        self.google.assert_not_called()

    def test_calendar_endpoints_require_post(self):
        for route in (OPTIONS, PREPARE, HANDOFF):
            code, result = request(route + "?key=seminar&minutes=45", token=self.auth)
            self.assertIn(code, (404, 405))
            self.assertNotIn("template_url", result)
        self.google.assert_not_called()

    def test_missing_or_invalid_client_only_proposes_a_slot_without_claiming_a_booking(self):
        for client in ("", "  ", "https://invalid.example"):
            with self.subTest(client=client), patch.dict(os.environ, {"LECTRO_GOOGLE_CLIENT_ID": client}):
                code, options = request(OPTIONS, "POST", self.auth, {"key": "seminar", "minutes": 45})
                self.assertEqual(code, 200)
                self.assertTrue(options["slots"])
                code, result = self.choose()
                self.assertEqual(code, 200, result)
                self.assertEqual(set(result), {"template_url", "starts_at", "ends_at"})
                self.assertEqual(result["starts_at"], SLOT.isoformat())
                self.assertEqual(result["ends_at"], (SLOT+45*MINUTE).isoformat())
                self.template(result)
                self.assertEqual(self.choose(), (200, result))
                self.assertIsNone(self.state()["next_seminar"]["booking"])
                with closing(sqlite3.connect(self.store.path)) as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM calendar_profiles").fetchone()[0], 0)
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM calendar_bookings").fetchone()[0], 0)
        self.google.assert_not_called()

    @patch.dict(os.environ, {"LECTRO_GOOGLE_CLIENT_ID": ""})
    def test_template_uses_only_validated_inputs_and_encodes_punctuation_and_utc_day_change(self):
        topic = "C++ & Python #2 / 100%: пример"
        target = replace(self.target, key="internal-seminar-123", title=topic+" https://private.invalid/link")
        self.store.replace_schedule([target], NOW)
        start = SLOT.replace(hour=2, minute=30)
        data = {"key": target.key, "starts_at": start.isoformat(), "minutes": 45,
                "course": "Подмена", "text": "Подмена", "details": "Подмена", "access_token": TOKEN,
                "template_url": "https://private.invalid", "add": "guest@example.invalid"}
        code, result = request(PREPARE, "POST", self.auth, data)
        self.assertEqual(code, 200, result)
        values = self.template(result, "20261204T233000Z/20261205T001500Z")
        self.assertIn(topic, values["details"])
        for value in (target.key, "Подмена", "guest@example.invalid"):
            self.assertNotIn(value, str(values))
        self.google.assert_not_called()

    def test_long_template_keeps_the_slot_and_group_in_a_valid_mobile_link(self):
        target = replace(self.target, title="Длинная тема практикума " * 25)
        self.store.replace_schedule([target], NOW)
        code, result = self.choose(minutes=60)
        self.assertEqual(code, 200, result)
        self.assertLessEqual(len(result["template_url"]), 2000)
        self.template(result, "20261205T140000Z/20261205T150000Z")
        self.google.assert_not_called()

    @patch.dict(os.environ, {"LECTRO_GOOGLE_CLIENT_ID": ""})
    def test_template_requires_auth_valid_time_group_and_free_slot(self):
        data = {"key": "seminar", "minutes": 45, "starts_at": SLOT.isoformat()}
        for auth, changes, expected in (
                ("", {}, 401), (self.other, {"user_id": 100}, 409), (self.auth, {"key": "wrong"}, 409),
                (self.auth, {"minutes": True}, 400), (self.auth, {"starts_at": None}, 400),
                (self.auth, {"starts_at": "2026-12-05T17:00"}, 400),
                (self.auth, {"starts_at": "2026-12-01T10:00:00+03:00"}, 409),
                (self.auth, {"starts_at": SEMINAR.isoformat()}, 409),
                (self.auth, {"starts_at": (SLOT+70*MINUTE).isoformat()}, 409)):
            with self.subTest(changes=changes):
                code, result = request(PREPARE, "POST", auth, dict(data, **changes))
                self.assertEqual(code, expected, result)
                self.assertNotIn("template_url", result)
        self.google.assert_not_called()

    def test_saved_booking_without_client_can_reopen_but_cannot_move_or_double_book(self):
        saved = self.book()
        with patch.dict(os.environ, {"LECTRO_GOOGLE_CLIENT_ID": ""}):
            self.assertEqual(self.choose(), (200, saved))
            code, error = self.choose(SLOT-60*MINUTE)
            self.assertEqual(code, 503)
            self.assertNotIn("template_url", error)
            self.assertEqual(self.choose(SLOT, "common")[0], 409)
            self.assertEqual(self.state()["next_seminar"]["booking"], saved)
        self.assertEqual(self.google.call_count, 2)

    def test_suggestions_fit_before_seminar_outside_lessons_in_moscow(self):
        for minutes in (30, 45, 60, 90):
            code, result = request(OPTIONS, "POST", self.auth, {"key": "seminar", "minutes": minutes})
            self.assertEqual(code, 200)
            self.assertEqual(datetime.fromisoformat(result["latest"]), SEMINAR-minutes*MINUTE)
            self.assertGreater(datetime.fromisoformat(result["earliest"]), NOW)
            self.assertEqual(len(result["slots"]), 3)
            previous = NOW
            for slot in result["slots"]:
                start, end = (datetime.fromisoformat(slot[k]) for k in ("starts_at", "ends_at"))
                self.assertEqual(start.utcoffset(), timedelta(hours=3))
                self.assertGreater(start, previous)
                self.assertLessEqual(end, SEMINAR)
                self.assertEqual(end-start, minutes*MINUTE)
                self.assertTrue(end <= SLOT+70*MINUTE or start >= SLOT+150*MINUTE)
                self.assertEqual(self.choose(start, minutes=minutes)[0], 200)
                previous = end
        self.google.assert_not_called()

    def test_move_suggests_only_alternatives_without_blocking_a_small_time_shift(self):
        def choices():
            return request(OPTIONS, "POST", self.auth, {"key": "seminar", "minutes": 45})[1]["slots"]
        slot = choices()[0]
        start = datetime.fromisoformat(slot["starts_at"])
        ticket = self.ticket(start)
        self.google.side_effect = [CALENDAR, self.event(start)]
        self.assertEqual(self.send(ticket)[0], 200)
        alternatives = choices()
        self.assertNotIn(slot, alternatives)
        self.assertEqual(len(alternatives), 3)
        self.assertEqual(self.choose(start+MINUTE)[0], 200)

    def test_short_notice_does_not_offer_elapsed_slots(self):
        self.store.replace_schedule([lesson("seminar", NOW+20*MINUTE)], NOW)
        code, result = request(OPTIONS, "POST", self.auth, {"key": "seminar", "minutes": 30})
        self.assertEqual((code, result["slots"]), (200, []))
        self.assertEqual(self.choose(NOW.replace(second=0)+MINUTE, minutes=30)[0], 409)

    def test_manual_time_requires_zone_and_respects_endpoints_and_other_courses(self):
        for start in (SLOT.replace(tzinfo=None), SLOT.replace(second=1), SLOT.replace(microsecond=1)):
            self.assertEqual(self.choose(start)[0], 400)
        for start in (NOW.replace(second=0), SEMINAR-44*MINUTE, SLOT+26*MINUTE, SLOT+149*MINUTE):
            self.assertEqual(self.choose(start)[0], 409)
        for start in (SLOT, SLOT+25*MINUTE, SLOT+150*MINUTE, SEMINAR-45*MINUTE):
            self.assertEqual(self.choose(start.astimezone(timezone.utc))[0], 200)
        self.google.assert_not_called()

    def test_private_calendar_creation_event_and_idempotent_reopen(self):
        with self.assertLogs("lectro.calendar", level="INFO") as logs:
            code, choice = self.choose(SLOT.astimezone(timezone.utc))
            self.assertEqual(code, 200, choice)
            ticket = choice["ticket"]
            template = self.template(choice)
            self.assertNotIn(ticket, choice["template_url"])
            self.assertNotIn("url", choice)
            code, preview = self.send(ticket, access_token=None)
            self.assertEqual((code, preview["client_id"], preview["moving"]),
                             (200, "test.apps.googleusercontent.com", False))
            self.assertEqual(preview["starts_at"], SLOT.isoformat())
            self.assertEqual(preview["template_url"], choice["template_url"])
            self.assertIsNone(self.state()["next_seminar"]["booking"])
            self.google.assert_not_called()
            self.google.side_effect = [CALENDAR, self.event()]
            self.assertEqual(self.send(ticket, calendar_id="primary")[0], 422)
            self.google.assert_not_called()
            code, saved = self.send(ticket, course="Не выбран", minutes=90)
            self.assertEqual(code, 200)
            self.assertEqual(saved, {"starts_at": SLOT.isoformat(), "ends_at": (SLOT+45*MINUTE).isoformat(), "url": URL})
            self.assertEqual(self.choose(), (200, saved))
            self.assertEqual(self.send(ticket)[0], 410)
        create, insert = self.google.call_args_list
        self.assertEqual(create.args, (TOKEN, "POST"))
        self.assertEqual(create.kwargs["data"]["summary"], "Lectro")
        self.assertEqual(create.kwargs["data"]["timeZone"], "Europe/Moscow")
        self.assertEqual(insert.args[:3], (TOKEN, "POST", EVENTS))
        data = insert.args[3]
        self.assertEqual((data["summary"], data["description"]), (template["text"], template["details"]))
        self.assertNotIn(data["id"], choice["template_url"])
        self.assertIn(COURSE, data["summary"])
        self.assertIn("06.12.2026 в 19:40", data["description"])
        self.assertIn("Группа 1", data["description"])
        self.assertNotIn("private.invalid", str(data))
        self.assertNotIn("attendees", data)
        self.assertEqual(insert.kwargs["sendUpdates"], "none")
        self.assertEqual((data["visibility"], data["transparency"]), ("private", "opaque"))
        self.assertEqual(data["extendedProperties"]["private"]["lectroBooking"], data["id"])
        for key, at in (("start", SLOT), ("end", SLOT+45*MINUTE)):
            self.assertEqual(data[key], {"dateTime": at.isoformat(), "timeZone": "Europe/Moscow"})
        with closing(sqlite3.connect(self.store.path)) as db:
            stored = str(db.execute("SELECT * FROM calendar_profiles").fetchall())
            stored += str(db.execute("SELECT * FROM calendar_bookings").fetchall())
        for secret in (ticket, TOKEN):
            self.assertNotIn(secret, stored + str(logs.output))
        self.assertEqual(self.state()["next_seminar"]["booking"], saved)
        self.store.subscribe(200, COURSE, 1, NOW)
        self.assertNotIn(URL, str(request("/api/state", token=self.other)[1]))
        self.assertNotIn(URL, str(request("/api/state")[1]))

    def test_occupied_preparation_blocks_other_seminars_but_can_be_moved(self):
        self.book()
        self.assertEqual(self.choose(SLOT+44*MINUTE, "common")[0], 409)
        self.assertEqual(self.choose(SLOT-45*MINUTE, "common")[0], 200)
        self.assertEqual(self.choose(SLOT+MINUTE)[0], 200)
        self.assertEqual(self.google.call_count, 2)

    def test_redeem_rechecks_competing_booking_and_reuses_calendar(self):
        first = self.ticket()
        second = self.ticket(SLOT+10*MINUTE, "common")
        self.google.side_effect = [CALENDAR, self.event(), self.event(SLOT-45*MINUTE, "common")]
        self.assertEqual(self.send(first)[0], 200)
        self.assertEqual(self.send(second)[0], 409)
        self.assertEqual(self.send(self.ticket(SLOT-45*MINUTE, "common"))[0], 200)
        self.assertEqual(self.google.call_count, 3)
        self.assertEqual(self.google.call_args.args[2], EVENTS)

    def test_stale_expired_and_malformed_tickets(self):
        old = self.ticket()
        new = self.ticket()
        self.assertEqual(self.send(old)[0], 410)
        self.assertEqual(self.send("x"*43)[0], 410)
        self.assertEqual(self.send("x")[0], 400)
        self.assertEqual(self.send(new, access_token="invalid\nheader")[0], 400)
        with self.assertRaises(calendar.CalendarError) as error:
            calendar.connect(self.store, {"ticket": new, "access_token": TOKEN}, NOW+10*MINUTE)
        self.assertEqual(error.exception.status, 410)
        self.google.assert_not_called()

    def test_manual_reselection_revokes_old_auto_booking_even_after_oauth_returns(self):
        ticket = self.ticket()
        with patch.dict(os.environ, {"LECTRO_GOOGLE_CLIENT_ID": ""}):
            self.assertIn("template_url", self.choose(SLOT-60*MINUTE)[1])
        self.assertEqual(self.send(ticket, access_token=None)[0], 410)
        self.google.assert_not_called()

    def test_new_class_appearing_during_calendar_creation_blocks_the_event(self):
        ticket = self.ticket()

        def create(token, method, path="", data=None, **kwargs):
            if not path:
                self.store.replace_schedule([*self.schedule, lesson("new", SLOT, "class", 2, OTHER)], NOW)
                return CALENDAR
            return self.event()

        self.google.side_effect = create
        self.assertEqual(self.send(ticket)[0], 409)
        self.assertEqual(self.google.call_count, 1)
        self.assertIsNone(self.state()["next_seminar"]["booking"])
        # The calendar itself was saved and must be reused for a different time.
        other = SLOT-60*MINUTE
        self.google.side_effect = [self.event(other)]
        self.assertEqual(self.send(self.ticket(other))[0], 200)
        self.assertEqual(self.google.call_args.args[2], EVENTS)

    def test_calendar_creation_response_cannot_overwrite_a_newer_binding(self):
        ticket = self.ticket()
        newer = "newer@group.calendar.google.com"

        def delayed(token, method, path="", data=None, **kwargs):
            if not path:
                # Another worker has reclaimed this profile while the first one was paused.
                with closing(sqlite3.connect(self.store.path)) as db, db:
                    db.execute("UPDATE calendar_profiles SET lease='new', calendar_id=? WHERE user_id=100", (newer,))
                return CALENDAR
            return self.event()

        self.google.side_effect = delayed
        self.assertIn(self.send(ticket)[0], (409, 410))
        with closing(sqlite3.connect(self.store.path)) as db:
            profile = db.execute("SELECT lease, calendar_id FROM calendar_profiles WHERE user_id=100").fetchone()
        self.assertEqual(profile, ("new", newer))
        self.assertEqual(self.google.call_count, 1)

    def test_no_write_when_slot_started_while_waiting_for_google(self):
        start = NOW.replace(second=0) + MINUTE
        ticket = self.ticket(start)
        self.google.side_effect = [CALENDAR, self.event(start)]
        with patch.object(calendar, "monotonic", create=True, side_effect=[100.0, 136.0]):
            self.assertEqual(self.send(ticket)[0], 409)
        self.assertEqual(self.google.call_count, 1)

    def test_group_change_during_event_lookup_prevents_writing_to_the_old_seminar(self):
        saved = self.book()
        moved = SLOT-60*MINUTE
        ticket = self.ticket(moved)

        def lookup(token, method, path, data=None, **kwargs):
            if method == "GET":
                self.store.subscribe(100, COURSE, 2, NOW)
                return self.event()
            return self.event(moved)

        self.google.side_effect = lookup
        self.assertEqual(self.send(ticket)[0], 409)
        self.assertEqual(self.google.call_args.args[1], "GET")
        self.store.subscribe(100, COURSE, 1, NOW)
        self.assertEqual(self.state()["next_seminar"]["booking"], saved)

    def test_subscription_and_schedule_changes_after_selection(self):
        ticket = self.ticket()
        self.store.subscribe(100, COURSE, 2, NOW)
        self.assertEqual(self.send(ticket)[0], 409)
        self.store.subscribe(100, COURSE, 1, NOW)
        base = [x for x in self.schedule if x != self.target]
        for updated in (base, base + [replace(self.target, title="Новая тема")],
                        base + [replace(self.target, starts_at=SEMINAR+MINUTE)],
                        self.schedule + [lesson("new-class", SLOT, "class", 2, OTHER)]):
            self.store.replace_schedule(self.schedule, NOW)
            ticket = self.ticket()
            self.store.replace_schedule(updated, NOW)
            self.assertEqual(self.send(ticket)[0], 409)
        self.store.replace_schedule(self.schedule, NOW)
        ticket = self.ticket()
        self.store.unsubscribe(100, COURSE)
        self.assertEqual(self.send(ticket)[0], 409)
        self.google.assert_not_called()

    def test_existing_calendar_must_match_lectro_and_be_accessible_before_writing(self):
        ticket = self.ticket()
        self.google.side_effect = [calendar._Failure(), {**CALENDAR, "summary": "Другое"},
                                   {**CALENDAR, "summary": "Lectro", "description": calendar._DESCRIPTION},
                                   self.event()]
        self.assertEqual(self.send(ticket)[0], 502)
        self.assertEqual(self.send(ticket, calendar_id=CALENDAR["id"])[0], 422)
        self.assertEqual(self.send(ticket, calendar_id=CALENDAR["id"])[0], 200)
        self.assertEqual([call.args[1] for call in self.google.call_args_list], ["POST","GET","GET","POST"])
        self.assertEqual(self.google.call_args.args[2], EVENTS)

    def test_calendar_creation_timeout_requires_explicit_retry(self):
        ticket = self.ticket()
        self.google.side_effect = [calendar._Failure(), CALENDAR, self.event()]
        self.assertEqual(self.send(ticket)[0], 502)
        self.assertTrue(self.send(ticket, access_token=None)[1]["uncertain"])
        self.assertEqual(self.send(ticket)[0], 409)
        self.assertEqual(self.google.call_count, 1)
        self.assertEqual(self.send(ticket, confirm_new_calendar=True)[0], 200)

    def test_rejected_calendar_and_rate_limited_event_can_retry(self):
        ticket = self.ticket()
        self.google.side_effect = [calendar._Failure(403), CALENDAR, calendar._Failure(429), self.event()]
        self.assertEqual(self.send(ticket)[0], 502)
        self.assertEqual(self.send(ticket)[0], 503)
        self.assertIsNone(self.state()["next_seminar"]["booking"])
        self.assertEqual(self.send(ticket)[0], 200)
        self.assertEqual(self.google.call_args_list[2], self.google.call_args_list[3])

    def test_lost_event_response_recovers_from_google_409_without_another_calendar(self):
        ticket = self.ticket()
        self.google.side_effect = [CALENDAR, calendar._Failure(), calendar._Failure(409), self.event()]
        self.assertEqual(self.send(ticket)[0], 502)
        self.assertEqual(self.send(ticket)[0], 200)
        _, insert, repeat, lookup = self.google.call_args_list
        self.assertEqual(insert, repeat)
        self.assertEqual(lookup.args, (TOKEN, "GET", EVENTS + "/" + insert.args[3]["id"]))

    def test_move_uses_if_match_and_keeps_old_booking_until_confirmed(self):
        saved = self.book()
        moved = SLOT-60*MINUTE
        code, choice = self.choose(moved)
        self.assertEqual(code, 200)
        self.assertNotIn("template_url", choice)
        ticket = choice["ticket"]
        code, preview = self.send(ticket, access_token=None)
        self.assertEqual(code, 200)
        self.assertTrue(preview["moving"])
        self.assertNotIn("template_url", preview)
        self.google.side_effect = [self.event(), calendar._Failure(412), self.event(), self.event(moved)]
        self.assertEqual(self.send(ticket)[0], 409)
        self.assertEqual(self.state()["next_seminar"]["booking"], saved)
        self.assertEqual(self.send(ticket)[0], 200)
        self.assertEqual(self.state()["next_seminar"]["booking"]["starts_at"], moved.isoformat())
        lookup, modify = self.google.call_args_list[-2:]
        self.assertEqual(modify.args[1:3], ("PATCH", lookup.args[2]))
        self.assertEqual(modify.kwargs["etag"], "etag-1")
        self.assertEqual(set(modify.args[3]), {"start", "end"})
        self.assertEqual(modify.args[3]["start"]["dateTime"], moved.isoformat())

    def test_cancelled_or_foreign_event_is_never_overwritten(self):
        saved = self.book()
        ticket = self.ticket(SLOT-60*MINUTE)
        for changes in ({"extendedProperties": {}}, {"status": "cancelled"}, {"id": "foreign"}):
            self.google.side_effect = [dict(self.event(), **changes)]
            self.assertEqual(self.send(ticket)[0], 409)
            self.assertEqual(self.state()["next_seminar"]["booking"], saved)
        self.assertEqual([call.args[1] for call in self.google.call_args_list[2:]], ["GET"]*3)

    def test_move_aborts_on_damaged_or_all_day_event(self):
        saved = self.book()
        ticket = self.ticket(SLOT-60*MINUTE)
        for start in ({"dateTime": "bad"}, {"dateTime": "2026-12-05T17:00:00"}, {"date": "2026-12-05"}):
            self.google.side_effect = [dict(self.event(), start=start)]
            self.assertEqual(self.send(ticket)[0], 502)
            self.assertEqual(self.google.call_args.args[1], "GET")
            self.assertEqual(self.state()["next_seminar"]["booking"], saved)

    def test_invalid_confirmation_does_not_mark_a_slot_as_booked(self):
        ticket = self.ticket()
        self.google.side_effect = [CALENDAR, dict(self.event(), status="cancelled"),
                                   self.event(SLOT+MINUTE), dict(self.event(), extendedProperties={})]
        for _ in range(3):
            self.assertEqual(self.send(ticket)[0], 502)
            self.assertIsNone(self.state()["next_seminar"]["booking"])

    def test_move_response_must_confirm_requested_times_before_releasing_old_slot(self):
        saved = self.book()
        ticket = self.ticket(SLOT-60*MINUTE)
        self.google.side_effect = [self.event(), self.event()]
        self.assertEqual(self.send(ticket)[0], 502)
        self.assertEqual(self.state()["next_seminar"]["booking"], saved)
        self.assertEqual(self.choose(SLOT, "common")[0], 409)

    def test_lost_move_response_recovers_with_one_patch(self):
        self.book()
        moved = SLOT-60*MINUTE
        ticket = self.ticket(moved)
        self.google.side_effect = [self.event(), calendar._Failure(), self.event(moved)]
        self.assertEqual(self.send(ticket)[0], 502)
        self.assertEqual(self.send(ticket)[1]["starts_at"], moved.isoformat())
        self.assertEqual([call.args[1] for call in self.google.call_args_list[2:]], ["GET", "PATCH", "GET"])

    def test_never_returns_an_untrusted_calendar_link(self):
        ticket = self.ticket()
        self.google.side_effect = [CALENDAR, dict(self.event(), htmlLink="https://invalid.example/")]
        self.assertEqual(self.send(ticket)[0], 502)
        self.assertIsNone(self.state()["next_seminar"]["booking"])

    def test_concurrent_click_and_second_seminar_blocked_during_network_request(self):
        ticket = self.ticket()
        second = self.ticket(SLOT-60*MINUTE, "common")

        def during_call(token, method, path="", data=None, **kwargs):
            if not path:
                self.assertEqual(self.send(ticket)[0], 409)
                self.assertEqual(self.send(second)[0], 409)
                self.assertEqual(self.choose(SLOT-30*MINUTE)[0], 409)
                return CALENDAR
            return self.event()

        self.google.side_effect = during_call
        self.assertEqual(self.send(ticket)[0], 200)
        self.assertEqual(self.google.call_count, 2)
