from contextlib import closing
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lectro.storage import Store


MOSCOW = timezone(timedelta(hours=3))
END = datetime(2026, 12, 4, 17, 0, tzinfo=MOSCOW)
DUE = END + timedelta(minutes=5)
BEFORE = END - timedelta(hours=2)


@dataclass(frozen=True)
class LessonRecord:
    key: str
    course: str
    group_id: int | None
    title: str = 'Лекция 1'
    kind: str = 'lecture'
    starts_at: datetime = END - timedelta(minutes=80)
    ends_at: datetime = END


class StoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / 'store.sqlite3')
        self.store = self.open_store()
        self.lesson = LessonRecord('algebra/common', 'Алгебра', None)
        self.store.replace_schedule([self.lesson], BEFORE)

    def open_store(self):
        store = Store(self.path)
        self.addCleanup(store.close)
        return store

    def test_isolation_and_group_selection(self):
        lessons = [self.lesson, LessonRecord('a1', 'Алгебра', 1), LessonRecord('a2', 'Алгебра', 2),
                   LessonRecord('h1', 'История', 1), LessonRecord('h2', 'История', 2),
                   LessonRecord('p', 'Практика', None)]
        self.store.replace_schedule(lessons, BEFORE)
        self.assertEqual(self.store.courses(), ['Алгебра', 'История', 'Практика'])
        self.assertEqual(self.store.groups_for_course('Алгебра'), [1, 2])
        self.assertEqual(self.store.groups_for_course('Практика'), [])
        for course, group in [('Алгебра', 3), ('Практика', 1), ('Нет курса', 0)]:
            with self.assertRaises(ValueError):
                self.store.subscribe(7, course, group, BEFORE)
        self.store.subscribe(7, 'Алгебра', 1, BEFORE)
        self.store.subscribe(7, 'История', 2, BEFORE)
        self.store.subscribe(8, 'Алгебра', 0, BEFORE)
        self.assertEqual(self.store.subscriptions(7), {'Алгебра': 1, 'История': 2})
        self.assertEqual(self.store.group_for(8, 'Алгебра'), 0)
        polls = self.store.claim_polls(DUE)
        self.assertEqual(sorted((p.user_id, p.course) for p in polls),
                         [(7, 'Алгебра'), (7, 'Алгебра'), (7, 'История'), (8, 'Алгебра')])
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute('SELECT lesson_key FROM polls WHERE user_id=7 ORDER BY lesson_key').fetchall(),
                             [('a1',), ('algebra/common',), ('h2',)])
        self.store.unsubscribe(7, 'История')
        self.assertEqual(self.store.subscriptions(7), {'Алгебра': 1})
        self.assertIsNone(self.store.group_for(7, 'История'))
        self.assertEqual(self.store.group_for(8, 'Алгебра'), 0)
        self.store.unsubscribe(7)
        self.assertEqual(self.store.subscriptions(7), {})

    def test_due_window_and_no_retroactive_subscription(self):
        self.store.subscribe(1, 'Алгебра', 0, END)
        self.store.subscribe(1, 'Алгебра', 0, END + timedelta(seconds=1))
        self.store.subscribe(2, 'Алгебра', 0, END + timedelta(microseconds=1))
        self.store.subscribe(3, 'Алгебра', 0, BEFORE)
        self.store.subscribe(4, 'Алгебра', 0, BEFORE)
        self.assertEqual(self.store.claim_polls(DUE - timedelta(microseconds=1)), [])
        poll = self.store.claim_polls(DUE, 1)[0]
        self.assertEqual(poll.ends_at, END)
        self.assertEqual(poll.user_id, 1)
        last_due = DUE + timedelta(hours=6)
        self.assertEqual([p.user_id for p in self.store.claim_polls(last_due, 1)], [3])
        self.assertEqual(self.store.claim_polls(last_due + timedelta(microseconds=1)), [])

    def test_concurrent_claim_and_persistent_answer(self):
        second = self.open_store()
        self.store.subscribe(8, 'Алгебра', 0, BEFORE)
        barrier = threading.Barrier(2)

        def claim(store):
            barrier.wait(timeout=3)
            return store.claim_polls(DUE)

        with ThreadPoolExecutor(max_workers=2) as workers:
            batches = list(workers.map(claim, [self.store, second]))
        polls = batches[0] + batches[1]
        self.assertEqual(len(polls), 1)
        poll = polls[0]
        reopened = self.open_store()
        self.assertEqual(reopened.claim_polls(DUE), [])
        self.assertEqual(reopened.answer(10, poll.id, True, DUE), 'unavailable')
        self.assertEqual(reopened.answer(8, poll.id, False, DUE), 'saved')
        self.store.finish_poll(poll.id, 'sent')
        self.assertEqual(self.store.answer(8, poll.id, True, DUE), 'already')
        with closing(sqlite3.connect(self.path)) as db, db:
            missed = db.execute('''SELECT p.user_id,p.lesson_key,l.kind,a.attended FROM attendance a
                                   JOIN polls p ON p.id=a.poll_id JOIN lessons l ON l.lesson_key=p.lesson_key''').fetchall()
        self.assertEqual(missed, [(8, self.lesson.key, 'lecture', 0)])

    def test_delivery_states(self):
        for user in [11, 12, 13]:
            self.store.subscribe(user, 'Алгебра', 0, BEFORE)
        unknown, failed, rejected = self.store.claim_polls(DUE)
        self.store.finish_poll(unknown.id, 'unknown')
        self.store.finish_poll(failed.id, 'failed')
        self.store.finish_poll(rejected.id, 'retry')
        self.assertEqual(self.store.answer(11, unknown.id, True, DUE), 'saved')
        self.assertEqual(self.store.answer(12, failed.id, True, DUE), 'unavailable')
        self.assertEqual(self.store.answer(13, rejected.id, True, DUE), 'unavailable')
        retried = self.store.claim_polls(DUE)
        self.assertEqual(retried, [rejected])
        self.store.finish_poll(rejected.id, 'sent')
        self.assertEqual(self.store.answer(13, rejected.id, True, DUE), 'saved')
        self.assertEqual(self.store.claim_polls(DUE), [])

    def test_confirmed_deliveries_outlive_schedule_changes_and_require_evidence(self):
        for user in range(1, 7):
            self.store.subscribe(user, self.lesson.course, 0, BEFORE)
        sent, late, clicked, failed, unknown, manual = self.store.claim_polls(DUE)
        self.store.finish_poll(sent.id, 'sent')
        self.store.finish_poll(failed.id, 'failed')
        self.store.finish_poll(unknown.id, 'unknown')
        self.store.finish_poll(clicked.id, 'unknown')
        self.store.finish_poll(manual.id, 'unknown')
        self.assertEqual('saved', self.store.answer(clicked.user_id, clicked.id, False, DUE))
        self.assertEqual('saved', self.store.mark_lesson(manual.user_id, self.lesson.key, 1, True, None, DUE))
        self.assertEqual('unavailable', self.store.answer(100, manual.id, True, DUE))

        with closing(sqlite3.connect(self.path)) as db:
            def confirmed():
                return [p for p, in db.execute('SELECT id FROM polls WHERE delivery_confirmed=1 ORDER BY id')]

            self.assertEqual(confirmed(), [sent.id, clicked.id])
            self.assertEqual('already', self.store.answer(manual.user_id, manual.id, False, DUE))
            self.store.replace_schedule([], DUE)
            self.store.finish_poll(late.id, 'sent')
            self.store.finish_poll(late.id, 'sent')
            self.assertEqual(confirmed(), [sent.id, late.id, clicked.id, manual.id])
            self.assertEqual('unavailable', self.store.answer(late.user_id, late.id, False, DUE))
            self.assertEqual(db.execute('SELECT DISTINCT status FROM polls').fetchall(), [('cancelled',)])

    def test_cancel_move_restore_and_identical_snapshot(self):
        self.store.subscribe(9, 'Алгебра', 0, BEFORE)
        old = self.store.claim_polls(DUE)[0]
        renamed = replace(self.lesson, title='Исправленное название')
        self.store.replace_schedule([renamed], DUE)
        self.assertEqual(self.store.claim_polls(DUE), [])
        moved = replace(renamed, starts_at=renamed.starts_at + timedelta(hours=2), ends_at=END + timedelta(hours=2))
        self.store.replace_schedule([moved], DUE)
        self.store.finish_poll(old.id, 'sent')
        self.assertEqual(self.store.answer(9, old.id, True, DUE), 'unavailable')
        self.assertEqual(self.store.claim_polls(DUE), [])
        later = DUE + timedelta(hours=2)
        moved_poll = self.store.claim_polls(later)[0]
        self.store.replace_schedule([], later)
        self.assertEqual(self.store.answer(9, moved_poll.id, False, later), 'unavailable')
        self.assertEqual(self.store.courses(), [])
        self.store.replace_schedule([moved], later)
        self.store.replace_schedule([moved], later)
        restored = self.store.claim_polls(later)
        self.assertEqual(len(restored), 1)
        self.assertNotEqual(restored[0].id, moved_poll.id)
        self.assertEqual(self.store.answer(9, restored[0].id, False, later), 'saved')

    def test_invalid_snapshot_preserves_data_and_offset_survives_restart(self):
        with self.assertRaises(ValueError):
            self.store.replace_schedule([self.lesson, self.lesson], DUE)
        self.assertEqual(self.store.courses(), ['Алгебра'])
        self.assertIsNone(self.store.get_offset())
        self.store.set_offset(4294968001)
        self.assertEqual(self.open_store().get_offset(), 4294968001)

    def test_correcting_end_time_preserves_an_existing_answer(self):
        self.store.subscribe(7, 'Алгебра', 0, BEFORE)
        poll = self.store.claim_polls(DUE)[0]
        self.assertEqual(self.store.answer(7, poll.id, True, DUE), 'saved')
        corrected = replace(self.lesson, ends_at=END + timedelta(minutes=10))
        self.store.replace_schedule([corrected], DUE)
        self.assertEqual(self.store.claim_polls(DUE + timedelta(minutes=10)), [])


if __name__ == '__main__':
    unittest.main()
