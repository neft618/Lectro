import sqlite3
from contextlib import closing
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

from lectro.analytics import metrics, record_open, reminder_token
from lectro.app import dispatch_polls
from lectro.class_reminders import dispatch_class_reminders
from lectro.preparation import _SCHEMA as REMINDER_SCHEMA
from lectro.schedule import Lesson
from lectro.storage import Store, _SCHEMA, _utc


NOW = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
SENT = NOW - timedelta(hours=5)
SEMINAR = NOW - timedelta(hours=1)
TOKEN = 'local-test-token'


def lesson(key, kind, start):
    return Lesson(key=key, title="Тема", kind=kind, group_id=None, starts_at=start,
                  ends_at=start + timedelta(hours=1), course="Курс")


class AnalyticsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = str(Path(temporary.name) / "store.sqlite3")
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.store.replace_schedule([lesson("L", "lecture", SENT - timedelta(days=1)),
                                     lesson("S", "seminar", SEMINAR),
                                     lesson("later", "seminar", NOW + timedelta(hours=3))], NOW)

    def send(self, user, status="sent", when=SENT, seminar="S"):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(REMINDER_SCHEMA)
            db.execute("""INSERT INTO preparation_reminders
                          (user_id,lecture_key,seminar_key,status,claimed_at,sent_at)
                          VALUES(?, 'L', ?, ?, ?, ?)""",
                       (user, seminar, status, _utc(when), _utc(when) if status == "sent" else None))

    def prepared(self, user, when):
        self.store.subscribe(user, "Курс", 0, when)
        self.store.mark_lesson(user, "L", 1, False, None, when)
        self.assertTrue(self.store.set_prepared(user, "L", when))

    def click(self, user, when, seminar="S"):
        rid = reminder_token(TOKEN, user, "L", seminar)
        return record_open(self.path, user, "L", rid, TOKEN, when)

    def test_new_database_contains_no_real_or_demo_events(self):
        stats = metrics(self.path, NOW)
        days = stats.pop("daily")
        self.assertEqual(len(days), 30)
        self.assertEqual((days[0]["date"], days[-1]["date"]), ("2026-11-05", "2026-12-04"))
        self.assertTrue(all(day["new_users"] == day["notifications"] == 0 for day in days))
        self.assertEqual(stats, {
            "undated": {"users": 0, "notifications": 0},
            "users": {"total": 0, "subscribed": 0},
            "notifications": {"total": 0, "before_class": 0, "attendance": 0, "preparation": 0},
            "attendance": {"marked": 0, "present": 0, "absent": 0},
            "days": 30, "sent": 0, "opened": 0, "prepared": 0, "open_pct": None, "prepared_pct": None,
        })
        self.assertFalse(self.click(1, NOW))
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='preparation_opens'").fetchone())

    def test_three_reminders_two_opens_one_prepared(self):
        for user in [11, 12, 13]:
            self.send(user)
        self.send(14, "failed")
        self.send(15, "unknown")
        self.send(16, when=NOW - timedelta(days=30, seconds=1))
        self.send(17, when=NOW + timedelta(seconds=1))
        self.assertTrue(self.click(11, SENT + timedelta(minutes=3)))
        self.assertTrue(self.click(11, SENT + timedelta(minutes=4)))
        self.assertTrue(self.click(12, SEMINAR - timedelta(microseconds=1)))
        self.prepared(11, SENT + timedelta(hours=1))
        self.prepared(12, SENT - timedelta(minutes=1))
        self.prepared(13, SEMINAR)
        stats = metrics(self.path, NOW)
        self.assertEqual({key: stats[key] for key in ("days", "sent", "opened", "prepared", "open_pct", "prepared_pct")}, {
            "days": 30, "sent": 3, "opened": 2, "prepared": 1, "open_pct": 66.7, "prepared_pct": 33.3,
        })
        self.assertEqual(stats["notifications"], {"total": 4, "before_class": 0, "attendance": 0, "preparation": 4})

    def test_class_delivery_and_attendance_count_without_any_preparation_tasks(self):
        start = NOW - timedelta(hours=4)
        pair = lesson("pair", "lecture", start)
        self.store.replace_schedule([pair], NOW)
        self.store.subscribe(7, pair.course, 0, start - timedelta(days=1))
        api = Mock()
        api.send_poll.return_value = {"date": int(NOW.timestamp())}
        dispatch_class_reminders(self.store, api, "", clock=lambda: start - timedelta(minutes=10),
                                 monotonic=lambda: 0, fresh_until=1)
        api.send_message.assert_called_once()
        dispatch_polls(self.store, api, NOW)
        api.send_poll.assert_called_once()
        self.assertEqual(self.store.answer(7, api.send_poll.call_args.args[0].id, False, NOW), "saved")
        self.assertEqual(self.store.mark_lesson(7, pair.key, 1, True, False, NOW), "saved")

        stats = metrics(self.path, NOW)
        self.assertEqual(stats["users"], {"total": 1, "subscribed": 1})
        self.assertEqual(stats["notifications"], {"total": 2, "before_class": 1, "attendance": 1, "preparation": 0})
        self.assertEqual(stats["daily"][-1]["notifications"], 2)
        self.assertEqual(stats["attendance"], {"marked": 1, "present": 1, "absent": 0})
        self.assertEqual(stats["sent"], 0)
        self.store.unsubscribe(7)
        after = metrics(self.path, NOW)
        self.assertEqual(after["users"], {"total": 1, "subscribed": 0})
        self.assertEqual(after["notifications"], stats["notifications"])

    def test_attribution_requires_recipient_lecture_seminar_and_open_window(self):
        for user in [1, 2]:
            self.send(user)
        self.send(1, seminar="later")
        rid = reminder_token(TOKEN, 1, "L", "S")
        self.assertFalse(record_open(self.path, 2, "L", rid, TOKEN, SENT))
        self.assertFalse(record_open(self.path, 1, "wrong", rid, TOKEN, SENT))
        self.assertFalse(record_open(self.path, 1, "L", rid, "wrong-token", SENT))
        self.assertFalse(record_open(self.path, 1, "L", "вручную", TOKEN, SENT))
        self.assertFalse(self.click(1, SENT - timedelta(microseconds=1)))
        self.assertFalse(self.click(1, SEMINAR))
        self.assertTrue(self.click(1, NOW, seminar="later"))
        self.assertEqual(1, metrics(self.path, NOW)["opened"])
        self.assertEqual(0, metrics(self.path, SENT)["opened"])

    def test_rolling_window_counts_exactly_30_days(self):
        self.send(1, when=NOW - timedelta(days=30))
        self.send(2, when=NOW - timedelta(days=30, microseconds=1))
        self.assertEqual(1, metrics(self.path, NOW)["sent"])

    def test_daily_moscow_boundaries_and_partial_today(self):
        begin = datetime(2026, 11, 4, 21, tzinfo=timezone.utc)
        midnight = datetime(2026, 12, 3, 21, tzinfo=timezone.utc)
        tick = timedelta(microseconds=1)
        times = [begin - tick, begin, midnight - tick, midnight, NOW, NOW + tick]
        with closing(sqlite3.connect(self.path)) as db, db:
            for user, when in enumerate(times, 1):
                db.execute("INSERT INTO users(user_id,first_seen_at) VALUES(?,?)", (user, _utc(when)))
            db.execute("""INSERT INTO class_reminders(user_id,lesson_key,status,claimed_at,sent_at)
                          VALUES(1,'L','sent',?,?)""", (_utc(begin), _utc(midnight - tick)))
            db.execute("""INSERT INTO class_reminders(user_id,lesson_key,status,claimed_at)
                          VALUES(2,'L','unknown',?)""", (_utc(midnight),))
        for user, when in enumerate(times, 1):
            self.send(user, when=when)
        self.send(9, "failed", when=NOW)
        stats = metrics(self.path, NOW)
        days = stats["daily"]
        self.assertEqual(days[0], {"date": "2026-11-05", "new_users": 1, "notifications": 1})
        self.assertEqual(days[-2], {"date": "2026-12-03", "new_users": 1, "notifications": 2})
        self.assertEqual(days[-1], {"date": "2026-12-04", "new_users": 2, "notifications": 2})
        self.assertEqual(sum(row["notifications"] for row in days), 5)
        self.assertEqual(stats["undated"], {"users": 0, "notifications": 0})

    def test_legacy_registration_and_delivery_dates_stay_unknown_across_restarts(self):
        path = str(Path(self.path).with_name("legacy.sqlite3"))
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(_SCHEMA)
            db.execute("INSERT INTO subscriptions VALUES(1,'Курс',0,?,1)", (_utc(SENT),))
            db.execute("INSERT INTO polls(user_id,course,lesson_key,revision,status) VALUES(1,'Курс','S',1,'sent')")
        with closing(Store(path)) as store:
            store.register_user(1)
            store.register_user(2)
        with closing(Store(path)) as store, closing(sqlite3.connect(path)) as db:
            joined = db.execute("SELECT first_seen_at FROM users WHERE user_id=2").fetchone()[0]
            self.assertIsNotNone(joined)
            store.register_user(2)
            stats = metrics(path, datetime.now(timezone.utc))
            self.assertEqual(stats["undated"], {"users": 1, "notifications": 1})
            self.assertEqual(sum(day["new_users"] for day in stats["daily"]), 1)
            self.assertEqual(sum(day["notifications"] for day in stats["daily"]), 0)
            self.assertEqual(db.execute("SELECT first_seen_at FROM users WHERE user_id=2").fetchone()[0], joined)

    def test_late_answer_only_dates_delivery_when_original_message_has_a_date(self):
        self.store.subscribe(7, "Курс", 0, SENT)
        poll, = self.store.claim_polls(NOW + timedelta(minutes=5))
        self.store.finish_poll(poll.id, "unknown")
        after_midnight = NOW.replace(hour=22)
        self.assertEqual(self.store.answer(7, poll.id, True, after_midnight), "saved")
        self.assertEqual(metrics(self.path, after_midnight)["undated"]["notifications"], 1)
        self.assertEqual(self.store.answer(7, poll.id, True, after_midnight, sent_at=NOW), "already")
        self.store.finish_poll(poll.id, "sent", sent_at=after_midnight)
        stats = metrics(self.path, after_midnight)
        self.assertEqual(stats["undated"]["notifications"], 0)
        self.assertEqual([row["notifications"] for row in stats["daily"][-2:]], [1, 0])


if __name__ == "__main__":
    unittest.main()
