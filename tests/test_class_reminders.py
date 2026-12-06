import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from lectro import class_reminders
from lectro.bot import TelegramError
from lectro.schedule import Lesson
from lectro.storage import Store


START = datetime(2026, 12, 4, 17, tzinfo=timezone.utc)
DUE = START - timedelta(minutes=10)
ROOM = "https://my.mts-link.ru/j/0000/0001"
APP = "https://example.invalid/lectro"


def lesson(key="L", course="Алгебра", group=None, room=ROOM):
    return Lesson(key=key, course=course, title="Матрицы", kind="lecture", group_id=group,
                  starts_at=START, ends_at=START + timedelta(minutes=80), join_url=room)


class ClassReminderTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = str(Path(temp.name) / "db")
        self.store = self.open()
        self.store.replace_schedule([lesson()], DUE)
        self.store.subscribe(7, "Алгебра", 0, DUE)
        self.telegram = Mock()

    def open(self):
        store = Store(self.path)
        self.addCleanup(store.close)
        return store

    def send(self, when=DUE, *, store=None, **options):
        kwargs = dict(clock=lambda: when, monotonic=lambda: 1.0, fresh_until=2.0)
        return class_reminders.dispatch_class_reminders(
            store or self.store, self.telegram, options.pop("app", APP), **(kwargs | options))

    def status(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT user_id,lesson_key,status FROM class_reminders ORDER BY user_id,lesson_key").fetchall()

    def test_exact_window_verified_room_and_no_replay_after_restart(self):
        self.send(DUE - timedelta(microseconds=1))
        self.assertEqual(self.status(), [])
        self.send()
        recipient, message, keyboard = self.telegram.send_message.call_args.args
        self.assertEqual(7, recipient)
        self.assertIn("Скоро начнётся лекция", message)
        self.assertIn("20:00 МСК", message)
        self.assertIn("Алгебра", message)
        self.assertIn("/settings", message)
        self.assertEqual([[{"text": "Подключиться", "url": ROOM}]], keyboard)
        self.assertNotIn(ROOM, message)
        self.store.subscribe(8, "Алгебра", 0, DUE)
        self.send(START, store=self.open())
        self.assertEqual(self.status(), [(7, "L", "sent")])
        self.assertEqual(1, self.telegram.send_message.call_count)

    def test_future_subscription_is_ineligible_until_its_real_start_time(self):
        later = START - timedelta(seconds=2)
        self.store.subscribe(8, "Алгебра", 0, later)
        self.send()
        self.assertEqual([(7, "L", "sent")], self.status())
        self.send(later)
        self.assertEqual(8, self.telegram.send_message.call_args.args[0])
        self.assertIn("20:00 МСК", self.telegram.send_message.call_args.args[1])
        self.assertNotIn("10 мин", self.telegram.send_message.call_args.args[1])

    def test_scope_and_explicit_disable_then_enable(self):
        self.store.replace_schedule([lesson(), lesson("G1", group=1), lesson("G2", group=2),
                                     lesson("X", course="История")], DUE)
        self.store.subscribe(7, "Алгебра", 1, DUE)
        self.store.subscribe(8, "Алгебра", 2, DUE)
        self.store.set_class_reminders_enabled(7, False)
        self.send()
        self.assertEqual([(8, "G2", "sent"), (8, "L", "sent")], self.status())
        self.store.set_class_reminders_enabled(7, True)
        self.send()
        self.assertEqual([(7, "G1", "sent"), (7, "L", "sent"), (8, "G2", "sent"), (8, "L", "sent")], self.status())

    def test_fallback_is_honest_and_miniapp_optional(self):
        self.store.replace_schedule([lesson(room="https://example.invalid/unverified")], DUE)
        self.send()
        _, text, keyboard = self.telegram.send_message.call_args.args
        self.assertIn("Ссылка для подключения пока недоступна", text)
        self.assertNotIn("unverified", text)
        self.assertEqual([[{"text": "Открыть расписание", "web_app": {"url": APP}}]], keyboard)
        self.store.subscribe(8, "Алгебра", 0, DUE)
        self.send(app="")
        self.assertIsNone(self.telegram.send_message.call_args.args[2])

    def test_rate_limit_is_persistent_and_only_retries_before_start(self):
        self.store.subscribe(8, "Алгебра", 0, DUE)
        self.telegram.send_message.side_effect = TelegramError(429, 17)
        self.assertEqual(17, self.send())
        self.assertEqual([(7, "L", "retry")], self.status())
        second = self.open()
        self.telegram.send_message.side_effect = None
        self.assertEqual(10, self.send(DUE + timedelta(seconds=7), store=second))
        self.assertEqual(1, self.telegram.send_message.call_count)
        self.assertEqual(0, self.send(DUE + timedelta(seconds=17), store=second))
        self.assertEqual([(7, "L", "sent"), (8, "L", "sent")], self.status())
        self.store.subscribe(9, "Алгебра", 0, DUE)
        self.telegram.send_message.side_effect = TelegramError(429, 120)
        self.send(START - timedelta(seconds=5))
        self.telegram.send_message.reset_mock(side_effect=True)
        self.send(START + timedelta(minutes=3))
        self.telegram.send_message.assert_not_called()

    def test_ambiguous_network_and_crash_are_not_retried(self):
        self.telegram.send_message.side_effect = OSError("network")
        self.send()
        self.assertEqual([(7, "L", "unknown")], self.status())
        self.store.subscribe(8, "Алгебра", 0, DUE)
        self.telegram.send_message.side_effect = RuntimeError("interrupted during delivery")
        with self.assertRaises(RuntimeError):
            self.send()
        self.telegram.send_message.reset_mock(side_effect=True)
        self.send(store=self.open())
        self.telegram.send_message.assert_not_called()
        self.assertEqual([(7, "L", "unknown"), (8, "L", "sending")], self.status())

    def test_clock_and_snapshot_freshness_checked_before_each_actual_send(self):
        self.send(fresh_until=1)
        self.assertFalse(self.status())
        self.send(clock=Mock(side_effect=[DUE, DUE, START]), limit=1)
        self.assertFalse(self.status())
        self.send(monotonic=Mock(side_effect=[1.0, 1.0, 2.0]), limit=1)
        self.assertFalse(self.status())
        self.telegram.send_message.assert_not_called()
        self.send()
        self.assertEqual([(7, "L", "sent")], self.status())

    def test_room_and_opt_out_are_rechecked_after_claim(self):
        original = class_reminders._claim
        def unsubscribe_during_claim(store, now):
            value = original(store, now)
            if value[0]:
                store.set_class_reminders_enabled(7, False)
            return value
        with patch.object(class_reminders, "_claim", side_effect=unsubscribe_during_claim):
            self.send()
        self.telegram.send_message.assert_not_called()
        self.assertFalse(self.status())
        self.store.set_class_reminders_enabled(7, True)
        current_room = ROOM[:-1] + "2"
        def change_during_claim(store, now):
            value = original(store, now)
            if value[0]:
                store.replace_schedule([replace(lesson(), join_url=current_room)], DUE)
            return value
        with patch.object(class_reminders, "_claim", side_effect=change_during_claim):
            self.send()
        self.assertEqual(current_room, self.telegram.send_message.call_args.args[-1][0][0]["url"])

    def test_concurrent_workers_and_bounded_batch(self):
        for user in range(8, 41):
            self.store.subscribe(user, "Алгебра", 0, DUE)
        self.send(limit=999)
        self.assertEqual(class_reminders.MAX_BATCH, self.telegram.send_message.call_count)
        second = self.open()
        barrier = threading.Barrier(2)
        def run(store):
            barrier.wait(timeout=3)
            return self.send(store=store)
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(run, [self.store, second]))
        recipients = [sent.args[0] for sent in self.telegram.send_message.call_args_list]
        self.assertEqual(list(range(7, 41)), sorted(recipients))
        self.assertEqual(34, len(self.status()))


if __name__ == "__main__":
    unittest.main()
