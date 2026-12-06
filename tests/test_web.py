import hashlib
import hmac
import io
import json
import secrets
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlencode
from urllib.parse import parse_qs, urlsplit

from lectro.schedule import Lesson
from lectro.bot import Telegram, handle_update
from lectro.app import dispatch_polls
from lectro.preparation import send_due_preparation
from lectro.storage import Store
from lectro.web import MOSCOW, Problem, application, telegram_identity


def signed(user, issued=None, token="unit-test-token"):
    fields = {"user": json.dumps({"id": user, "first_name": "Тест"}, ensure_ascii=False),
              "auth_date": str(issued if issued is not None else int(time.time())),
              "query_id": "test_only"}
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    source = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    fields["hash"] = hmac.new(secret, source.encode(), hashlib.sha256).hexdigest()
    return "tma " + urlencode(fields)


def request(route, method="GET", token="", data=None):
    raw = json.dumps(data).encode() if data is not None else b""
    path, _, query = route.partition("?")
    env = {"PATH_INFO": path, "QUERY_STRING": query, "REQUEST_METHOD": method, "HTTP_AUTHORIZATION": token,
           "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(raw)), "wsgi.input": io.BytesIO(raw)}
    headers = []
    output = b"".join(application(env, lambda status, fields: headers.append((status, fields))))
    return int(headers[0][0][:3]), json.loads(output)


class WebTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(str(Path(tmp.name) / "db"))
        self.addCleanup(self.store.close)
        self.now = datetime.now(timezone.utc)
        self.store.replace_schedule([Lesson("lesson", "Тема", "lecture", None, self.now-timedelta(hours=3),
                                             self.now-timedelta(hours=2), "Математика")], self.now)
        p = patch("lectro.web.database", return_value=self.store)
        p.start()
        self.addCleanup(p.stop)
        self.metrics_password = secrets.token_urlsafe(24)
        p = patch.dict("os.environ", {
            "TELEGRAM_BOT_TOKEN": "unit-test-token",
            "LECTRO_METRICS_PASSWORD_SHA256": hashlib.sha256(self.metrics_password.encode()).hexdigest(),
        })
        p.start()
        self.addCleanup(p.stop)

    def test_expired_modified_and_duplicate_signatures_fail(self):
        self.assertEqual(telegram_identity(signed(100), "unit-test-token", self.now), 100)
        for header in [signed(100) + "&user=100", signed(100, int(time.time()) - 86500),
                       signed(100, int(time.time()) + 600), signed(100, token="other"), ""]:
            with self.subTest(header_type=bool(header)), self.assertRaises(Problem):
                telegram_identity(header, "unit-test-token", self.now)

    def test_personal_schedule_mark_and_preparation(self):
        auth = signed(100)
        self.assertEqual(request("/api/subscription", "POST", auth, {"course": "Математика", "group": 0})[0], 200)
        day = (self.now-timedelta(hours=3)).astimezone(MOSCOW).date().isoformat()
        state = request("/api/state?date=" + day, token=auth)[1]
        self.assertFalse(state["demo"])
        lesson = state["lessons"][0]
        body = {"key": lesson["key"], "revision": lesson["revision"], "attended": False, "expected": None}
        self.assertEqual(request("/api/attendance", "POST", auth, body)[0], 200)
        self.assertEqual(request("/api/prepared", "POST", auth, {"key": "lesson"})[0], 200)
        self.assertTrue(request("/api/state?date=" + day, token=auth)[1]["preparation"][0]["prepared"])
        self.assertEqual(request("/api/attendance", "POST", signed(200), body)[0], 404)
        public = request("/api/state?date=" + day)[1]
        self.assertTrue(public["demo"])
        self.assertEqual(public["preparation"], [])
        self.assertIsNone(public["lessons"][0]["attended"])
        self.assertEqual(request("/api/attendance", "POST", "", body)[0], 401)
        self.assertEqual(request("/api/state", token="tma broken")[0], 401)

    def test_invalid_inputs(self):
        self.assertEqual(request("/api/state?date=invalid")[0], 400)
        self.assertEqual(request("/api/subscription", "POST", signed(100), {"course": "Математика", "group": True})[0], 400)
        self.assertEqual(request("/api/attendance", "POST", signed(100), {"attended": "false"})[0], 400)

    def test_metrics_requires_its_own_password_before_reading_any_data(self):
        with patch("lectro.web.database") as database:
            for header in ("", "Bearer ", "Bearer wrong", signed(100)):
                with self.subTest(header_type=header.split(" ", 1)[0]):
                    status, payload = request("/api/metrics", token=header)
                    self.assertEqual(status, 401)
                    self.assertEqual(set(payload), {"error"})
            database.assert_not_called()
        status, stats = request("/api/metrics", token="Bearer " + self.metrics_password)
        self.assertEqual(status, 200)
        self.assertEqual(stats["users"]["total"], 0)
        self.assertEqual(request("/api/state")[0], 200)

    def test_metrics_fails_closed_when_password_is_not_configured(self):
        for verifier in ("", "bad", "x" * 64):
            with (self.subTest(verifier=verifier),
                  patch.dict("os.environ", {"LECTRO_METRICS_PASSWORD_SHA256": verifier}),
                  patch("lectro.web.database") as database):
                status, payload = request("/api/metrics", token="Bearer " + self.metrics_password)
                self.assertEqual(status, 503)
                self.assertEqual(set(payload), {"error"})
                database.assert_not_called()

    def test_optional_reviewer_credential_only_reads_metrics(self):
        review_password = secrets.token_urlsafe(24)
        digest = hashlib.sha256(review_password.encode()).hexdigest()
        reviewer = "Bearer " + review_password
        owner = "Bearer " + self.metrics_password
        with patch.dict("os.environ", {"LECTRO_METRICS_REVIEW_PASSWORD_SHA256": digest}):
            owner_result = request("/api/metrics", token=owner)
            self.assertEqual(owner_result[0], 200)
            self.assertEqual(request("/api/metrics", token=reviewer), owner_result)
            self.assertEqual(request("/api/metrics", token="Bearer wrong")[0], 401)
            self.assertEqual(request("/api/prepared", "POST", reviewer, {"key": "lesson"})[0], 401)
            with patch.dict("os.environ", {"LECTRO_METRICS_PASSWORD_SHA256": ""}):
                self.assertEqual(request("/api/metrics", token=reviewer)[0], 503)
        for disabled in ("", "unconfigured"):
            with patch.dict("os.environ", {"LECTRO_METRICS_REVIEW_PASSWORD_SHA256": disabled}):
                self.assertEqual(request("/api/metrics", token=reviewer)[0], 401)
                self.assertEqual(request("/api/metrics", token=owner)[0], 200)

    def test_class_reminders_sync_with_private_chat_settings(self):
        auth = signed(100)
        self.assertIs(request("/api/state", token=auth)[1]["class_reminders_enabled"], True)
        for _ in range(2):
            self.assertEqual(request("/api/class-reminders", "POST", auth, {"enabled": False}), (200, {"enabled": False}))

        # The polling bot uses a separate connection to the same database.
        bot_store = Store(self.store.path)
        self.addCleanup(bot_store.close)
        api = Mock(spec=Telegram)
        chat = {"type": "private", "id": 100}
        handle_update({"message": {"chat": chat, "from": {"id": 100}, "text": "/settings"}}, api, bot_store, self.now)
        button = api.send_message.call_args.args[2][0][0]
        self.assertEqual(button["callback_data"], "settings:class:on")
        handle_update({"callback_query": {"id": "test_click", "from": {"id": 100}, "data": button["callback_data"],
                                          "message": {"message_id": 1, "chat": chat}}}, api, bot_store, self.now)
        self.assertIs(request("/api/state", token=auth)[1]["class_reminders_enabled"], True)

    def test_class_reminders_are_private_and_reject_invalid_values(self):
        route = "/api/class-reminders"
        self.assertNotIn("class_reminders_enabled", request("/api/state")[1])
        self.assertEqual(request(route, "POST", "", {"enabled": False})[0], 401)
        self.assertEqual(request(route, "POST", signed(7, token="wrong"), {"enabled": False})[0], 401)
        for value in [{}, {"enabled": None}, {"enabled": 0}, {"enabled": 1}, {"enabled": "false"}, {"enabled": []}]:
            with self.subTest(value=value):
                self.assertEqual(request(route, "POST", signed(7), value)[0], 400)
        self.assertIs(request("/api/state", token=signed(7))[1]["class_reminders_enabled"], True)
        # Identity comes exclusively from signed initData.
        self.assertEqual(request(route, "POST", signed(7), {"user_id": 8, "enabled": False}), (200, {"enabled": False}))
        self.assertIs(request("/api/state", token=signed(7))[1]["class_reminders_enabled"], False)
        self.assertIs(request("/api/state", token=signed(8))[1]["class_reminders_enabled"], True)

    def test_upcoming_room_is_visible_in_the_students_own_schedule(self):
        begin = self.now + timedelta(hours=2)
        end = begin + timedelta(hours=1)
        room = "https://meet.example.edu/second-group"
        self.store.replace_schedule([Lesson("g1", "Практика", "seminar", 1, begin, end, "Курс",
                                            "https://meet.example.edu/first-group"),
                                     Lesson("g2", "Практика", "seminar", 2, begin, end, "Курс", room)], self.now)
        self.store.subscribe(7, "Курс", 2, self.now)
        route = "/api/state?date=" + begin.astimezone(MOSCOW).date().isoformat()
        personal = request(route, token=signed(7))[1]
        self.assertEqual(personal["next_lesson"]["join_url"], room)
        self.assertEqual([lesson["join_url"] for lesson in personal["lessons"]], [room])
        guest = request(route)[1]
        self.assertIsNone(guest["next_lesson"]["join_url"])
        self.assertIsNone(guest["lessons"][0]["join_url"])
        self.assertIsNone(request(route, token=signed(8))[1]["next_lesson"])

    def test_chat_answer_to_preparation_button_and_metrics(self):
        lecture = Lesson("L", "Лекция", "lecture", None, self.now-timedelta(hours=2),
                        self.now-timedelta(hours=1), "Курс")
        seminar = Lesson("S", "Семинар", "seminar", 2, self.now+timedelta(days=2),
                        self.now+timedelta(days=2, hours=1), "Курс")
        self.store.replace_schedule([lecture, seminar], self.now)
        self.store.subscribe(100, "Курс", 2, self.now-timedelta(days=1))
        api = Telegram("unit-test-token")
        with patch.object(api, "send_poll") as poll:
            dispatch_polls(self.store, api, self.now)
            self.assertEqual(poll.call_count, 1)
            self.store.answer(100, poll.call_args.args[0].id, False, self.now)
        with patch.object(api, "send_message") as message:
            send_due_preparation(self.store.path, api, "https://example.test/", self.now)
            self.assertEqual(message.call_count, 1)
            button = message.call_args.args[2][0][0]["web_app"]["url"]
        query = parse_qs(urlsplit(button).query)
        receipt = {"key": query["lesson"][0], "rid": query["rid"][0]}
        self.assertEqual(request("/api/prep-open", "POST", signed(101), receipt)[0], 404)
        self.assertEqual(request("/api/prep-open", "POST", signed(100), receipt)[0], 200)
        self.assertEqual(request("/api/prepared", "POST", signed(100), {"key": "L"})[0], 200)
        stats = request("/api/metrics", token="Bearer " + self.metrics_password)[1]
        self.assertEqual((stats["sent"], stats["opened"], stats["prepared"]), (1, 1, 1))
