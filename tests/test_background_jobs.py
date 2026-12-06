import csv
import io
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from lectro.app import BackgroundJobs, SOURCE_INTERVAL, SOURCE_RETRY
from lectro.deadlines import refresh_deadlines
from lectro.schedule import COURSE, Lesson
from lectro.storage import Store
from lectro.web import state


NOW = datetime(2026, 12, 3, 10, tzinfo=timezone.utc)


class BackgroundTests(unittest.TestCase):
    def test_class_delivery_is_independent_when_all_other_workers_are_busy(self):
        release = threading.Event()
        entered = [threading.Event() for _ in range(4)]

        def block(index):
            def work(*args, **kwargs):
                entered[index].set()
                release.wait(5)
                return 0
            return work

        store, prep_api, class_api = Mock(), Mock(), Mock()
        with (ThreadPoolExecutor(max_workers=4) as pool,
              patch("lectro.app.refresh_deadlines", side_effect=block(0)),
              patch("lectro.app.refresh_lecture_links", side_effect=block(1)),
              patch("lectro.app.send_due_preparation", side_effect=block(2)) as prep,
              patch("lectro.app.dispatch_class_reminders", side_effect=block(3)) as send):
            jobs = BackgroundJobs(pool, "db", prep_api, "https://example.test/lectro",
                                  store=store, class_telegram=class_api)
            try:
                jobs.tick()
                self.assertTrue(all(event.wait(1) for event in entered[:2]))
                jobs.tick(time.monotonic() - 1)
                send.assert_not_called()
                fresh_until = time.monotonic() + 60
                jobs.tick(fresh_until)
                self.assertTrue(all(event.wait(1) for event in entered[2:]))
                for _ in range(3):
                    jobs.tick(fresh_until)
                send.assert_called_once()
                self.assertEqual(send.call_args.args, (store, class_api, "https://example.test/lectro"))
                self.assertEqual(send.call_args.kwargs["fresh_until"], fresh_until)
                self.assertIs(prep.call_args.args[1], prep_api)
            finally:
                release.set()

    @patch("lectro.app.time.monotonic")
    @patch("lectro.app.dispatch_class_reminders", return_value=29)
    def test_class_dispatch_uses_live_clock_and_rate_limit_even_without_mini_app(self, send, monotonic):
        pool = Mock()
        jobs = BackgroundJobs(pool, "db", Mock(), "", store=Mock(), class_telegram=Mock())
        jobs.sources = []
        monotonic.return_value = 10
        jobs._send_classes(10)
        send.assert_not_called()
        with patch("lectro.app.utc_now", return_value=NOW):
            jobs._send_classes(80)
            self.assertEqual(send.call_args.kwargs["clock"](), NOW)
            self.assertIs(send.call_args.kwargs["monotonic"], monotonic)
        self.assertEqual(jobs.telegram_not_before, 39)
        jobs.tick(80)
        pool.submit.assert_not_called()
        monotonic.return_value = 39
        jobs.tick(80)
        pool.submit.assert_called_once_with(jobs._send_classes, 80)

    @patch("lectro.app.refresh_lecture_links", return_value=2)
    def test_slow_sheet_does_not_block_loop_or_preparation(self, disk):
        release = threading.Event()
        fetching = threading.Event()
        reminded = threading.Event()

        def wait_for_sheet(*args):
            fetching.set()
            release.wait(3)
            return 10

        with ThreadPoolExecutor(max_workers=2) as pool, patch("lectro.app.refresh_deadlines", side_effect=wait_for_sheet) as fetch:
            with patch("lectro.app.send_due_preparation", side_effect=lambda *args: reminded.set()) as send:
                tg = Mock()
                jobs = BackgroundJobs(pool, "db", tg, "https://example.test/lectro")
                try:
                    jobs.tick()
                    self.assertTrue(fetching.wait(1))
                    send.assert_not_called()
                    jobs.tick(time.monotonic() - 1)
                    send.assert_not_called()
                    jobs.tick(time.monotonic() + 60)
                    self.assertTrue(reminded.wait(1))
                    self.assertFalse(jobs.sources[0].future.done())
                    self.assertIs(send.call_args.args[1], tg)
                    for _ in range(3):
                        jobs.tick(time.monotonic() + 60)
                    fetch.assert_called_once()
                    send.assert_called_once()
                finally:
                    release.set()

    @patch("lectro.app.time.monotonic")
    def test_backoff_success_interval_and_expired_worker_deadline(self, monotonic):
        pool = Mock()
        failed, recovered = Future(), Future()
        failed.set_exception(OSError("offline"))
        recovered.set_result(9)
        pool.submit.side_effect = [failed, recovered, recovered]
        jobs = BackgroundJobs(pool, "db", Mock(), "")
        monotonic.return_value = 10
        jobs.tick()
        jobs.tick()
        self.assertEqual(pool.submit.call_count, 2)
        monotonic.return_value += SOURCE_RETRY
        jobs.tick()
        jobs.tick()
        self.assertEqual(pool.submit.call_count, 3)
        self.assertEqual(jobs.sources[0].next_at, monotonic.return_value + SOURCE_INTERVAL)
        with patch("lectro.app.send_due_preparation") as send:
            jobs._send_preparation(monotonic.return_value - 1)
            send.assert_not_called()

    def test_web_state_reads_cached_deadlines_and_returns_next_lecture_materials(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "lectro.sqlite3")
            store = Store(path)
            try:
                start = datetime(2026, 12, 3, 16, 40, tzinfo=timezone.utc)
                store.replace_schedule([Lesson("lec", "Тема", "lecture", None, start, start + timedelta(hours=1), COURSE)], NOW)
                sheet = io.StringIO()
                csv.writer(sheet).writerows([["Декабрь 2026"], [f"{COURSE}\nПроект\nДедлайн: 7 декабря, 16:30"]])
                with patch("lectro.deadlines._fetch", return_value=sheet.getvalue()):
                    refresh_deadlines(path, NOW)
                with patch("lectro.deadlines._fetch", side_effect=AssertionError("network on page load")):
                    preview = state(store, None, "date=2026-12-14", NOW)
                    personal = state(store, 42, "", NOW)
                self.assertEqual(preview["lessons"], [])
                self.assertIn("API", preview["next_lesson"]["materials"]["title"])
                self.assertEqual(preview["bot_url"], "https://t.me/lectro_bot")
                self.assertEqual(preview["deadlines"][0]["due_at"], "2026-12-07T16:30:00+03:00")
                self.assertEqual(datetime.fromisoformat(preview["deadlines_checked_at"]), NOW)
                self.assertEqual(personal["deadlines"], [])
                self.assertIsNone(personal["next_lesson"])
            finally:
                store.close()
