import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock

from lectro.bot import TelegramError
from lectro.preparation import send_due_preparation
from lectro.schedule import Lesson
from lectro.storage import Store


NOW = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
URL = 'https://example.test/lectro?source=bot'
COURSE = 'Нейросети'


def lesson(key, start, kind, group=None, course=COURSE):
    return Lesson(key, f'Тема {key}', kind, group, start, start + HOUR, course)


class PreparationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / 'test.db')
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.bot = Mock()
        self.bot.preparation_link_id.return_value = 'test-receipt'
        self.lecture = lesson('лекция / 2&х', NOW - DAY, 'lecture')
        self.seminar = lesson('семинар 1', NOW + 3*DAY, 'seminar', 1)
        self.store.replace_schedule([self.lecture, self.seminar], NOW)
        self.subscribe_missed(7)

    def subscribe_missed(self, user_id, key=None, group=1):
        self.store.subscribe(user_id, COURSE, group, NOW)
        self.assertEqual(self.store.mark_lesson(user_id, key or self.lecture.key, 1, False, None, NOW), 'saved')

    def run_due(self, when=NOW, url=URL):
        send_due_preparation(self.path, self.bot, url, when)

    def reminders(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute('SELECT user_id, lecture_key, seminar_key, status, sent_at FROM preparation_reminders').fetchall()

    def test_exact_72h_link_and_reopen(self):
        self.run_due(NOW - timedelta(microseconds=1))
        self.bot.send_message.assert_not_called()
        self.run_due()
        self.run_due(NOW + HOUR)
        self.bot.send_message.assert_called_once()
        recipient, message, keyboard = self.bot.send_message.call_args.args
        self.assertEqual(recipient, 7)
        self.assertIn('07.12, 15:00 МСК', message)
        deep_link = urlsplit(keyboard[0][0]['web_app']['url'])
        self.assertEqual((deep_link.scheme, deep_link.netloc, deep_link.path), ('https','example.test','/lectro'))
        self.assertEqual(parse_qs(deep_link.query), {'source':['bot'],'view':['prep'],'lesson':[self.lecture.key],
                                                     'rid':['test-receipt']})
        self.assertEqual(self.reminders(), [(7, self.lecture.key, self.seminar.key, 'sent', NOW.isoformat(timespec='microseconds'))])

    def test_no_roll_forward_after_first_seminar_passes(self):
        already_started = lesson('предыдущий семинар', NOW, 'seminar', 1)
        self.store.replace_schedule([self.lecture, already_started, self.seminar], NOW)
        self.run_due()
        self.run_due(NOW + HOUR)
        self.bot.send_message.assert_not_called()

    def test_group_scope_explicit_absence_and_prepared(self):
        wrong_group = lesson('семинар группы 2', NOW - 2*HOUR, 'seminar', 2)
        other_course = lesson('чужой курс', NOW - HOUR, 'seminar', course='Другая дисциплина')
        missing_group = lesson('лекция группы 2', NOW - DAY, 'lecture', 2)
        self.store.replace_schedule([self.lecture, self.seminar, wrong_group, missing_group, other_course], NOW)
        self.subscribe_missed(8)
        self.assertTrue(self.store.set_prepared(8, self.lecture.key, NOW))
        self.store.subscribe(9, COURSE, 1, NOW)  # No explicit mark.
        self.store.subscribe(10, COURSE, 1, NOW)
        self.store.mark_lesson(10, self.lecture.key, 1, True, None, NOW)
        self.subscribe_missed(11)
        self.store.unsubscribe(11, COURSE)
        self.subscribe_missed(12, key=missing_group.key, group=2)
        self.store.subscribe(12, COURSE, 1, NOW)
        self.run_due()
        self.run_due()
        self.assertEqual([(r[0],r[2]) for r in self.reminders()], [(7, self.seminar.key)])

    def test_rejection_pauses_all_and_uncertain_send_is_never_retried(self):
        self.subscribe_missed(8)
        self.bot.send_message.side_effect = [TelegramError(429, 45), TelegramError(), None]
        self.run_due()
        self.run_due(NOW + timedelta(seconds=44))
        self.assertEqual(self.bot.send_message.call_count, 1)
        self.run_due(NOW + timedelta(seconds=45))
        self.run_due(NOW + timedelta(seconds=46))
        self.run_due(NOW + HOUR)
        self.assertEqual(self.bot.send_message.call_count, 3)
        self.assertEqual(sorted((r[0],r[3]) for r in self.reminders()), [(7,'unknown'), (8,'sent')])

    def test_two_workers_and_interrupted_delivery(self):
        barrier = threading.Barrier(2)

        def dispatch(_):
            barrier.wait(timeout=3)
            self.run_due()

        with ThreadPoolExecutor(2) as workers:
            list(workers.map(dispatch, range(2)))
        self.bot.send_message.assert_called_once()
        self.subscribe_missed(8)
        self.bot.send_message.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.run_due()
        self.bot.send_message.side_effect = None
        self.run_due(NOW + HOUR)
        self.assertEqual(self.bot.send_message.call_count, 2)
        self.assertIn((8, self.lecture.key, self.seminar.key, 'sending', None), self.reminders())

    def test_valid_https_required(self):
        for url in ('', 'http://example.test/', 'https://', 'https://user:pw@example.test/'):
            self.run_due(url=url)
        self.bot.send_message.assert_not_called()
        self.run_due()
        self.bot.send_message.assert_called_once()


if __name__ == '__main__':
    unittest.main()
