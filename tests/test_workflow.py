import csv
import io
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from lectro.app import dispatch_polls, process_updates, run
from lectro.bot import Telegram, TelegramError
from lectro.class_reminders import dispatch_class_reminders
from lectro.schedule import parse_schedule
from lectro.storage import Store
from tests.test_bot import callback, message


MOSCOW = ZoneInfo("Europe/Moscow")
BEFORE = datetime(2026, 12, 4, 17, tzinfo=MOSCOW)
END = BEFORE.replace(hour=21)
DUE = END + timedelta(minutes=5)


def schedule_csv():
    cells = io.StringIO()
    writer = csv.writer(cells)
    writer.writerow(["Декабрь 2026"])
    writer.writerow(["ПЯТНИЦА"])
    writer.writerow(["4"])
    writer.writerow(["Python для анализа данных\nИван Петров, семинар 1 группа\n19:40-21:00\n\n"
                     "Нейросети и no-code разработка цифровых продуктов\n"
                     "Иван Петров, семинар 2 группа\n19:40-21:00"])
    return cells.getvalue()


class LocalTelegram(Telegram):
    """Keep the real Telegram payload formatting and replace only network I/O."""

    def __init__(self):
        super().__init__("local-test")
        self.requests = []

    def _call(self, method, payload, timeout=15):
        self.requests.append((method, payload))
        return True


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / "lectro.sqlite3")
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.lessons = parse_schedule(schedule_csv(), BEFORE)
        self.store.replace_schedule(self.lessons, BEFORE)
        self.bot = LocalTelegram()

    def test_rejected_schedule_keeps_previous_groups_and_bot_processes_commands(self):
        invalid = schedule_csv().replace("семинар 1 группа", "семинар 0 группа")
        # Stop after the first real iteration so the test stays offline.
        with (patch("lectro.schedule._fetch_text", return_value=invalid),
              patch.object(self.bot, "get_updates",
                           side_effect=[[dict(message("/start"), update_id=5)], KeyboardInterrupt()]),
              self.assertLogs("lectro", "WARNING"), self.assertRaises(KeyboardInterrupt)):
            run(self.store, self.bot, "https://example.test/timetable.csv")

        self.assertEqual(self.store.groups_for_course(self.lessons[0].course), [self.lessons[0].group_id])
        self.assertEqual(self.store.get_offset(), 6)
        self.assertEqual(self.bot.requests[0][0], "sendMessage")

    def test_chat_switch_controls_only_pre_class_messages_across_restart(self):
        lesson, other_group = self.lessons
        room = "https://meet.google.com/abc-defg-hij"
        self.store.replace_schedule([replace(lesson, join_url=room), other_group], BEFORE)
        self.store.subscribe(42, lesson.course, lesson.group_id, BEFORE)
        self.store.subscribe(42, other_group.course, 0, BEFORE)

        def dispatch(store, minutes_before):
            now = lesson.starts_at - timedelta(minutes=minutes_before)
            dispatch_class_reminders(store, self.bot, "", fresh_until=float("inf"), clock=lambda: now)

        process_updates(self.store, self.bot, [dict(message("/settings"), update_id=1)])
        buttons = self.bot.requests[-1][1]["reply_markup"]["inline_keyboard"]
        process_updates(self.store, self.bot, [dict(callback(buttons[0][0]["callback_data"]), update_id=2)])
        buttons = self.bot.requests[-1][1]["reply_markup"]["inline_keyboard"]
        self.bot.requests.clear()
        reopened = Store(self.path)
        self.addCleanup(reopened.close)
        dispatch(reopened, 10)
        self.assertEqual(self.bot.requests, [])

        process_updates(reopened, self.bot, [dict(callback(buttons[0][0]["callback_data"]), update_id=3)])
        self.bot.requests.clear()
        dispatch(reopened, 8)
        dispatch(reopened, 7)
        self.assertEqual(len(self.bot.requests), 1)
        method, reminder = self.bot.requests.pop()
        self.assertEqual((method, reminder["chat_id"]), ("sendMessage", 42))
        self.assertIn(lesson.course, reminder["text"])
        self.assertEqual(reminder["reply_markup"]["inline_keyboard"][0][0],
                         {"text": "Подключиться", "url": room})

        reopened.set_class_reminders_enabled(42, False)
        dispatch_polls(reopened, self.bot, DUE)
        self.assertEqual(len(self.bot.requests), 1)
        self.assertIn("Вы были на занятии?", self.bot.requests[0][1]["text"])

    def test_calendar_to_private_message_to_persisted_attendance(self):
        first, second = self.lessons
        self.store.subscribe(7, first.course, first.group_id, BEFORE)
        self.store.subscribe(7, second.course, 0, BEFORE)
        dispatch_polls(self.store, self.bot, END)
        self.assertEqual(self.bot.requests, [])
        dispatch_polls(self.store, self.bot, DUE)
        method, question = self.bot.requests.pop()
        self.assertEqual(method, "sendMessage")
        self.assertEqual(question["chat_id"], 7)
        self.assertIn(first.course, question["text"])
        absent = question["reply_markup"]["inline_keyboard"][0][1]
        update = {"update_id": 51, "callback_query": {
            "id": "test", "from": {"id": 7}, "data": absent["callback_data"],
            "message": {"chat": {"type": "private", "id": 7}, "message_id": 8, "text": question["text"]},
        }}
        with patch("lectro.app.utc_now", return_value=DUE):
            process_updates(self.store, self.bot, [update])
        self.assertIn("Пропустил(а)", self.bot.requests[-1][1]["text"])
        # A fresh process imports the same source and receives a second click.
        reopened = Store(self.path)
        self.addCleanup(reopened.close)
        reopened.replace_schedule(self.lessons, DUE)
        self.assertEqual(reopened.get_offset(), 52)
        self.assertEqual(reopened.claim_polls(DUE), [])
        self.assertEqual(reopened.answer(7, int(absent["callback_data"].split(":")[1]), True, DUE), "already")

    def test_retry_after_explicit_rejection_but_not_ambiguous_delivery(self):
        lesson = self.lessons[0]
        self.store.subscribe(1, lesson.course, lesson.group_id, BEFORE)
        with patch.object(self.bot, "send_poll", side_effect=TelegramError(429, 17)):
            self.assertEqual(dispatch_polls(self.store, self.bot, DUE), 17)
        with patch.object(self.bot, "send_poll", side_effect=TelegramError()):
            dispatch_polls(self.store, self.bot, DUE)
        self.assertEqual(self.store.claim_polls(DUE), [])

    def test_blocked_bot_deactivates_the_subscription(self):
        lesson = self.lessons[0]
        self.store.subscribe(1, lesson.course, lesson.group_id, BEFORE)
        with patch.object(self.bot, "send_poll", side_effect=TelegramError(403)):
            dispatch_polls(self.store, self.bot, DUE)
        self.assertEqual(self.store.subscriptions(1), {})
