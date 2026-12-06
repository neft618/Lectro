import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from lectro.analytics import _OPEN_SCHEMA
from lectro.bot import Telegram, handle_update
from lectro.storage import Store, _SCHEMA
from tests.test_bot import callback, message
from tests.test_web import request, signed


class UserRegistryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / "lectro.sqlite3")

    def users(self):
        with closing(sqlite3.connect(self.path)) as db:
            return [row[0] for row in db.execute("SELECT user_id FROM users ORDER BY user_id")]

    def test_once_per_person_across_bot_and_authenticated_web(self):
        now = datetime.now(timezone.utc)
        api = Mock(spec=Telegram)
        with (closing(Store(self.path)) as store, patch("lectro.web.database", return_value=store),
              patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "unit-test-token",
                                        "LECTRO_METRICS_PASSWORD_SHA256": "a" * 64})):
            self.assertEqual(request("/api/state")[0], 200)
            self.assertEqual(request("/api/state", token=signed(1, token="wrong"))[0], 401)
            self.assertEqual(request("/api/metrics", token=signed(1))[0], 401)
            self.assertEqual(request("/api/class-reminders", "POST", "", {"enabled": False})[0], 401)
            handle_update(message("/start", chat_type="group"), api, store, now)
            handle_update(callback("settings:class", user_id=2, chat_id=3), api, store, now)
            self.assertEqual(self.users(), [])

            handle_update(message("/start"), api, store, now)
            handle_update(message("/start"), api, store, now)
            self.assertEqual(request("/api/state", token=signed(42))[0], 200)
            self.assertEqual(request("/api/state", token=signed(43))[0], 200)
            handle_update(callback("settings:class", user_id=44, chat_id=44), api, store, now)
            # A signed write can be the first interaction even with no previous subscriptions.
            self.assertEqual(request("/api/subscription", "POST", signed(45), {"course": "Курс", "group": None})[0], 200)
            handle_update(message("/stop"), api, store, now)
            self.assertEqual(self.users(), [42, 43, 44, 45])

    def test_existing_users_backfilled_and_older_writers_still_count(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(_SCHEMA)
            db.execute("INSERT INTO subscriptions VALUES(1, 'Курс', 0, '2026-01-01', 0)")
            db.executemany("INSERT INTO class_reminder_settings VALUES(?, 0)", [(1,), (2,)])
            db.execute(_OPEN_SCHEMA)
            db.execute("INSERT INTO preparation_opens VALUES(3, 'lecture', 'seminar', '2026-01-02')")
        with closing(Store(self.path)):
            self.assertEqual(self.users(), [1, 2, 3])
        with closing(sqlite3.connect(self.path)) as older, older:
            older.execute("INSERT INTO subscriptions VALUES(4, 'Курс', 0, '2026-01-03', 1)")
            older.execute("INSERT INTO class_reminder_settings VALUES(5, 1)")
        with closing(Store(self.path)):
            self.assertEqual(self.users(), [1, 2, 3, 4, 5])

    def test_simultaneous_first_contacts_and_read_only_return_visit(self):
        with closing(Store(self.path)) as first, closing(Store(self.path)) as second:
            ready = threading.Barrier(2)

            def first_contact(store):
                ready.wait(timeout=3)
                store.register_user(7)

            with ThreadPoolExecutor(max_workers=2) as workers:
                list(workers.map(first_contact, [first, second]))
            with closing(sqlite3.connect(self.path)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                first.register_user(7)
            self.assertEqual(self.users(), [7])
