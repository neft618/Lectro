from contextlib import closing
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lectro.schedule import Lesson
from lectro.storage import Store


NOW = datetime(2026, 12, 4, 18, tzinfo=timezone.utc)
BEFORE = NOW - timedelta(days=1)
AFTER = NOW + timedelta(days=1)


def lesson(key, course="Алгебра", group=None, kind="lecture", end=NOW):
    return Lesson(key=key, title="Тема", kind=kind, group_id=group,
                  starts_at=end - timedelta(hours=1), ends_at=end, course=course)


# Frozen schema from the release that kept one historical answer per poll.
_LEGACY_SCHEMA = """
CREATE TABLE IF NOT EXISTS lessons (
    lesson_key TEXT PRIMARY KEY,
    course TEXT NOT NULL,
    title TEXT NOT NULL,
    kind TEXT NOT NULL,
    group_id INTEGER,
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    active INTEGER NOT NULL,
    revision INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_lessons_due ON lessons (active, ends_at);
CREATE TABLE IF NOT EXISTS subscriptions (
    user_id INTEGER NOT NULL,
    course TEXT NOT NULL,
    group_id INTEGER NOT NULL,
    since TEXT NOT NULL,
    active INTEGER NOT NULL,
    PRIMARY KEY (user_id, course)
);
CREATE TABLE IF NOT EXISTS polls (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    course TEXT NOT NULL,
    lesson_key TEXT NOT NULL REFERENCES lessons(lesson_key),
    revision INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('sending','sent','failed','unknown','retry','cancelled')),
    UNIQUE(user_id, lesson_key, revision),
    FOREIGN KEY(user_id, course) REFERENCES subscriptions(user_id, course)
);
CREATE INDEX IF NOT EXISTS ix_polls_lesson ON polls (lesson_key, revision);
CREATE TABLE IF NOT EXISTS attendance (
    poll_id INTEGER PRIMARY KEY REFERENCES polls(id),
    attended INTEGER NOT NULL CHECK(attended IN (0,1)),
    answered_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bot_state (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
"""


class MiniStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = str(Path(temp.name) / "db.sqlite3")

    def open_store(self):
        store = Store(self.path)
        self.addCleanup(store.close)
        return store

    def test_parallel_first_open_creates_one_schema_and_backfill(self):
        for index in range(6):
            path = self.path + str(index)
            barrier = threading.Barrier(2)
            def open_together(_):
                barrier.wait(timeout=3)
                store = Store(path)
                try:
                    self.assertEqual([], store.missed_lectures(1))
                finally:
                    store.close()
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(open_together, range(2)))
            with closing(sqlite3.connect(path)) as db, db:
                self.assertEqual(1, db.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='mark_from_poll'").fetchone()[0])

    def test_next_lesson_uses_current_time_and_subject_group(self):
        store = self.open_store()
        store.replace_schedule([lesson("old"), lesson("ongoing", group=2, end=NOW + timedelta(minutes=5)),
                                lesson("later", group=1, end=AFTER)], NOW)
        self.assertIsNone(store.next_lesson(7, NOW))
        store.subscribe(7, "Алгебра", 2, NOW)
        self.assertEqual(store.next_lesson(7, NOW)["key"], "ongoing")
        self.assertEqual(store.next_lesson(None, NOW)["key"], "later")
        self.assertIsNone(store.next_lesson(7, NOW + timedelta(minutes=5)))

    def test_room_links_follow_group_and_changed_links_keep_attendance(self):
        store = self.open_store()
        common = replace(lesson("common", end=AFTER), join_url="https://video.example/lecture")
        first = replace(lesson("first", group=1, end=NOW), join_url="https://video.example/group-one")
        second = replace(lesson("second", group=2, end=NOW), join_url="https://video.example/group-two")
        store.replace_schedule([common, first, second], BEFORE)
        store.subscribe(7, first.course, 1, BEFORE)
        pending = store.claim_polls(NOW + timedelta(minutes=6))
        self.assertEqual(len(pending), 1)
        self.assertEqual(store.next_lesson(7, BEFORE)["join_url"], first.join_url)
        self.assertIsNone(store.next_lesson(None, BEFORE)["join_url"])
        self.assertTrue(all(row["join_url"] is None for row in store.preview_state(BEFORE, AFTER)["lessons"]))
        first = replace(first, join_url="https://video.example/new-room")
        store.replace_schedule([common, first, second], NOW)
        rows = store.web_state(7, BEFORE, AFTER)["lessons"]
        self.assertEqual([(row["key"], row["join_url"]) for row in rows],
                         [("first", first.join_url), ("common", common.join_url)])
        self.assertEqual(store.answer(7, pending[0].id, True, NOW), "saved")
        store.replace_schedule([common, replace(first, join_url=None), second], NOW)
        row = store.web_state(7, BEFORE, AFTER)["lessons"][0]
        self.assertIsNone(row["join_url"])
        self.assertEqual((row["revision"], row["attended"]), (1, True))

    def test_selected_schedule_visibility_and_date_window(self):
        store = self.open_store()
        events = [lesson("common"), lesson("g1", group=1), lesson("g2", group=2),
                  lesson("other", course="Геометрия"), lesson("future", end=AFTER),
                  lesson("boundary", end=AFTER + timedelta(hours=1))]
        store.replace_schedule(events, NOW)
        self.assertEqual([], store.web_state(42, BEFORE, AFTER)["lessons"])
        store.subscribe(42, "Алгебра", 1, NOW)
        state = store.web_state(42, BEFORE, AFTER)
        self.assertEqual(state["courses"], [
            {"name": "Алгебра", "groups": [1, 2], "selected": 1},
            {"name": "Геометрия", "groups": [], "selected": None}])
        self.assertEqual(["common", "g1", "future"], [l["key"] for l in state["lessons"]])
        self.assertTrue(all(l["attended"] is None for l in state["lessons"]))
        self.assertEqual([], store.web_state(99, BEFORE, AFTER)["lessons"])
        for key in ["future", "g2", "other", "absent"]:
            self.assertEqual("unavailable", store.mark_lesson(42, key, 1, False, None, NOW))
        store.subscribe(42, "Алгебра", 0, NOW)
        self.assertEqual(["common", "future"], [l["key"] for l in store.web_state(42, BEFORE, AFTER)["lessons"]])

    def test_web_catch_up_and_revision(self):
        store = self.open_store()
        past = lesson("before", end=BEFORE)
        store.replace_schedule([past], NOW)
        store.subscribe(42, past.course, 0, NOW)
        self.assertEqual("saved", store.mark_lesson(42, past.key, 1, False, None, NOW))
        self.assertEqual("already", store.mark_lesson(42, past.key, 1, False, None, NOW))
        self.assertEqual("conflict", store.mark_lesson(42, past.key, 1, True, None, NOW))
        self.assertEqual([past.key], [l["key"] for l in store.missed_lectures(42)])
        store.replace_schedule([replace(past, ends_at=BEFORE + timedelta(minutes=10))], NOW)
        self.assertEqual("conflict", store.mark_lesson(42, past.key, 1, True, False, NOW))
        self.assertEqual("saved", store.mark_lesson(42, past.key, 2, True, False, NOW))
        self.assertEqual([], store.missed_lectures(42))
        reopened = self.open_store()
        self.assertIs(reopened.web_state(42, BEFORE - timedelta(hours=3), AFTER)["lessons"][0]["attended"], True)
        reopened.unsubscribe(42)
        self.assertEqual("unavailable", reopened.mark_lesson(42, past.key, 2, False, True, NOW))

    def test_bot_and_web_share_one_answer_but_chat_history_is_preserved(self):
        store = self.open_store()
        store.replace_schedule([lesson("seminar", kind="seminar"), lesson("lecture")], BEFORE)
        store.subscribe(1, "Алгебра", 0, BEFORE)
        self.assertEqual("saved", store.mark_lesson(1, "seminar", 1, False, None, NOW))
        later = NOW + timedelta(minutes=5)
        poll, = store.claim_polls(later)
        self.assertEqual("saved", store.answer(1, poll.id, False, later))
        lectures = store.missed_lectures(1)
        self.assertEqual(["lecture"], [l["key"] for l in lectures])
        self.assertEqual(lectures[0], dict(store.web_state(1, BEFORE, AFTER)["lessons"][0], prepared=False))
        self.assertEqual("saved", store.mark_lesson(1, "lecture", 1, True, False, later))
        self.assertEqual("already", store.answer(1, poll.id, False, later))
        self.assertEqual([], store.missed_lectures(1))
        self.assertEqual([], store.claim_polls(later))
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual([(0,)], db.execute("SELECT attended FROM attendance").fetchall())
            self.assertEqual([(1,)], db.execute("SELECT attended FROM lesson_marks WHERE lesson_key='lecture'").fetchall())

    def test_competing_bot_and_web_writers_save_one_answer(self):
        store, second = self.open_store(), self.open_store()
        store.replace_schedule([lesson("lecture")], BEFORE)
        store.subscribe(1, "Алгебра", 0, BEFORE)
        later = NOW + timedelta(minutes=5)
        poll, = store.claim_polls(later)
        barrier = threading.Barrier(2)
        def run(action):
            barrier.wait(timeout=3)
            return action()
        actions = [lambda: store.mark_lesson(1, "lecture", 1, False, None, later),
                   lambda: second.answer(1, poll.id, True, later)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(run, actions))
        self.assertIn(outcomes, [["saved", "already"], ["conflict", "saved"]])
        expected = outcomes[1] == "saved"
        self.assertIs(second.web_state(1, BEFORE, AFTER)["lessons"][0]["attended"], expected)
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(1, db.execute("SELECT COUNT(*) FROM lesson_marks").fetchone()[0])

    def test_two_web_sessions_double_submit(self):
        first, second = self.open_store(), self.open_store()
        first.replace_schedule([lesson("common")], BEFORE)
        first.subscribe(1, "Алгебра", 0, BEFORE)
        barrier = threading.Barrier(2)
        def save(store):
            barrier.wait(timeout=3)
            return store.mark_lesson(1, "common", 1, True, None, NOW)
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(["already", "saved"], sorted(pool.map(save, [first, second])))
        self.assertEqual([], second.claim_polls(NOW + timedelta(minutes=5)))

    def test_prepared_is_personal_idempotent_and_resets_after_attendance_correction(self):
        store = self.open_store()
        store.replace_schedule([lesson("lecture"), lesson("seminar", kind="seminar")], BEFORE)
        for user in (7, 42):
            store.subscribe(user, "Алгебра", 0, BEFORE)
        self.assertFalse(store.set_prepared(7, "lecture", NOW))
        store.mark_lesson(7, "lecture", 1, False, None, NOW)
        store.mark_lesson(7, "seminar", 1, False, None, NOW)
        self.assertFalse(store.set_prepared(7, "seminar", NOW))
        self.assertFalse(store.set_prepared(42, "lecture", NOW))
        self.assertFalse(store.missed_lectures(7)[0]["prepared"])
        self.assertTrue(store.set_prepared(7, "lecture", NOW))
        self.assertTrue(store.set_prepared(7, "lecture", AFTER))
        reopened = self.open_store()
        self.assertTrue(reopened.missed_lectures(7)[0]["prepared"])
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual([(NOW.isoformat(timespec="microseconds"),)],
                             db.execute("SELECT completed_at FROM preparation_done").fetchall())
        reopened.mark_lesson(7, "lecture", 1, True, False, NOW)
        self.assertFalse(reopened.set_prepared(7, "lecture", NOW))
        reopened.mark_lesson(7, "lecture", 1, False, True, NOW)
        self.assertFalse(reopened.missed_lectures(7)[0]["prepared"])
        reopened.unsubscribe(7)
        self.assertFalse(reopened.set_prepared(7, "lecture", AFTER))
        self.assertEqual([], reopened.missed_lectures(7))

    def test_preview_reads_only_public_lessons(self):
        store = self.open_store()
        store.replace_schedule([lesson("common"), lesson("mentor", kind="seminar"),
                                lesson("g1", group=1), lesson("g2", group=2)], BEFORE)
        store.subscribe(42, "Алгебра", 1, BEFORE)
        store.mark_lesson(42, "common", 1, False, None, NOW)
        def public_read(action, table, column, db, trigger):
            if action == sqlite3.SQLITE_READ and table != "lessons":
                return sqlite3.SQLITE_DENY
            if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        store._db.set_authorizer(public_read)
        try:
            state = store.preview_state(BEFORE, AFTER)
        finally:
            store._db.set_authorizer(None)
        self.assertEqual(state["courses"], [{"name": "Алгебра", "groups": [1, 2], "selected": 1}])
        self.assertEqual(["common", "g1"], [l["key"] for l in state["lessons"]])
        self.assertTrue(all(l["attended"] is None for l in state["lessons"]))

    def test_legacy_backfill_is_atomic_and_does_not_restore_stale_answer_on_restart(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(_LEGACY_SCHEMA)
            db.execute("INSERT INTO lessons VALUES ('legacy','Алгебра','Тема','lecture',NULL,?,?,1,1)",
                       (BEFORE.isoformat(timespec='microseconds'), NOW.isoformat(timespec='microseconds')))
            db.execute("INSERT INTO subscriptions VALUES (1,'Алгебра',0,?,1)", (BEFORE.isoformat(),))
            db.execute("INSERT INTO polls VALUES (5,1,'Алгебра','legacy',1,'sent')")
            db.execute("INSERT INTO attendance VALUES (5,0,?)", (NOW.isoformat(),))
        store = self.open_store()
        self.assertEqual(["legacy"], [l["key"] for l in store.missed_lectures(1)])
        self.assertEqual("saved", store.mark_lesson(1, "legacy", 1, True, False, NOW))
        reopened = self.open_store()
        self.assertIs(True, reopened.web_state(1, BEFORE, AFTER)["lessons"][0]["attended"])
        self.assertEqual("already", reopened.answer(1, 5, False, NOW))
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual([(5, 0)], db.execute("SELECT poll_id,attended FROM attendance").fetchall())
            self.assertEqual([], db.execute("PRAGMA foreign_key_check").fetchall())

    def test_legacy_delivery_count_preserves_only_confirmed_polls(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(_LEGACY_SCHEMA)
            db.execute("INSERT INTO lessons VALUES ('legacy','Алгебра','Тема','lecture',NULL,?,?,1,1)",
                       (BEFORE.isoformat(), NOW.isoformat()))
            for user, status in enumerate(('sent', 'cancelled', 'cancelled', 'unknown', 'retry'), 1):
                db.execute("INSERT INTO subscriptions VALUES (?,'Алгебра',0,?,1)", (user, BEFORE.isoformat()))
                db.execute("INSERT INTO polls VALUES (?,?,'Алгебра','legacy',1,?)", (user, user, status))
            db.execute("INSERT INTO attendance VALUES (2,1,?)", (NOW.isoformat(),))
        self.open_store()
        self.open_store()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT id FROM polls WHERE delivery_confirmed=1 ORDER BY id').fetchall(),
                             [(1,), (2,)])


if __name__ == "__main__":
    unittest.main()
