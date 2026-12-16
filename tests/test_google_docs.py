import base64
import io
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from lectro import google_docs
from lectro.schedule import COURSE, Lesson
from lectro.storage import Store
from tests.test_web import request, signed

ROUTE = "/api/study-sheet"
HANDOFF = "/api/study-google"
TOKEN = "temporary-google-test-token"
START = datetime.fromisoformat("2026-12-03T19:40:00+03:00")
EMPTY = {"revisionId": "empty", "body": {"content": [{"endIndex": 2}]}}
READY = {"document_url": "https://docs.google.com/document/d/abc-123/edit"}


def lesson(key, at, kind, group=None, course=COURSE):
    return Lesson(key, "Тема", kind, group, at, at+timedelta(hours=1), course, "https://private.invalid/room")


class StudyExportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(str(Path(tmp.name) / "db"))
        self.addCleanup(self.store.close)
        self.enterContext(patch("lectro.web.database", return_value=self.store))
        self.enterContext(patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "unit-test-token",
                                                 "LECTRO_GOOGLE_CLIENT_ID": "test.apps.googleusercontent.com"}))
        self.auth = signed(100)
        self.now = START+timedelta(days=10)
        self.store.replace_schedule([lesson("L", START, "lecture"),
                                     lesson("X", START+timedelta(days=1), "seminar", 1),
                                     lesson("S", START+timedelta(days=2), "seminar", 2),
                                     lesson("P", START, "class", 2, "Python для анализа данных")], self.now)
        self.store.subscribe(100, COURSE, 2, self.now)
        self.google = self.enterContext(patch("lectro.google_docs._google"))

    def sheet(self, key="L"):
        code, result = request(ROUTE, "POST", self.auth, {"key": key})
        self.assertEqual(code, 200, result)
        return result

    def send(self, ticket):
        return request(HANDOFF, "POST", data={"ticket": ticket, "access_token": TOKEN})

    def test_group_scope_real_files_and_library_without_false_absence(self):
        self.assertEqual(request(ROUTE, "POST", data={"key": "L"})[0], 401)
        self.assertEqual(request(ROUTE, "POST", signed(888), {"key": "L", "user_id": 100})[0], 404)
        for key in ["X", "missing", "P"]:
            self.assertEqual(request(ROUTE, "POST", self.auth, {"key": key})[0], 404)
        self.assertEqual(request(ROUTE, "POST", self.auth, {"key": 0})[0], 400)
        with patch.dict(os.environ, {"LECTRO_GOOGLE_CLIENT_ID": ""}):
            sheet = self.sheet()
            self.assertNotIn("ticket", sheet)
            self.assertIn("5 декабря", sheet["text"])
            self.assertIn("группа 2", sheet["text"])
            self.assertIn("Расшифровка".lower(), sheet["text"].lower())
            self.assertNotIn("private.invalid", str(sheet))
            with ZipFile(io.BytesIO(base64.b64decode(sheet["docx"]))) as doc:
                self.assertIn("План подготовки", doc.read("word/document.xml").decode())
            self.assertEqual(request("/api/state", token=self.auth)[1]["preparation"], [])
            self.google.assert_not_called()

    def test_class_as_a_preparation_item_and_folder_fallback(self):
        self.store.subscribe(100, "Python для анализа данных", 2, self.now)
        self.store.mark_lesson(100, "P", 1, False, None, self.now)
        row, = request("/api/state", token=self.auth)[1]["preparation"]
        self.assertEqual(row["kind"], "class")
        self.assertIsNone(row["materials"])
        self.assertTrue(row["materials_fallback"]["links"])
        self.assertIn("Папки предмета", self.sheet("P")["text"])
        self.assertEqual(request("/api/prepared", "POST", self.auth, {"key": "P"})[0], 200)
        self.assertTrue(request("/api/state", token=self.auth)[1]["preparation"][0]["prepared"])
        self.assertEqual(self.store.missed_lectures(100), [])

    def test_private_creation_reuse_and_discarding_bearer_tokens(self):
        ticket = self.sheet()["ticket"]
        code, outcome = request(HANDOFF, "POST", data={"ticket": ticket})
        self.assertEqual((code, outcome["client_id"]), (200, "test.apps.googleusercontent.com"))
        self.google.side_effect = [{"id": "abc-123"}, EMPTY, {}]
        with self.assertLogs("lectro.study", level="INFO") as logs:
            self.assertEqual(self.send(ticket), (200, READY))
            self.assertEqual(self.sheet(), READY)
            self.assertEqual(self.send(ticket)[0], 410)
        self.assertEqual(self.google.call_count, 3)
        create, read, write = [c.args for c in self.google.call_args_list]
        self.assertNotIn("permissions", create[2])
        self.assertEqual(create[2]["mimeType"], "application/vnd.google-apps.document")
        self.assertTrue(write[1].endswith("/abc-123:batchUpdate"))
        self.assertEqual(write[2]["writeControl"], {"requiredRevisionId": "empty"})
        self.assertIn("createNamedRange", write[2]["requests"][-1])
        self.assertIn("План подготовки", write[2]["requests"][0]["insertText"]["text"])
        self.assertNotIn("private.invalid", str(write[2]))
        with closing(sqlite3.connect(self.store.path)) as db:
            stored = str(db.execute("SELECT * FROM study_exports").fetchall())
        for secret in [TOKEN, ticket]:
            self.assertNotIn(secret, stored + str(logs.output))
        self.assertNotIn("document_url", str(request("/api/state")[1]))
        self.store.subscribe(888, COURSE, 2, self.now)
        self.assertNotIn("document_url", str(request("/api/state", token=signed(888))[1]))
        self.assertIn(READY["document_url"], str(request("/api/state", token=self.auth)[1]))

    def test_expiry_tamper_and_subscription_change(self):
        ticket = self.sheet()["ticket"]
        self.assertEqual(self.send("A"*43)[0], 410)
        self.assertEqual(self.send("a")[0], 400)
        with self.assertRaises(google_docs.ExportError) as error:
            google_docs.connect(self.store, {"ticket": ticket}, datetime.now(timezone.utc)+timedelta(hours=1))
        self.assertEqual(error.exception.status, 410)
        self.store.unsubscribe(100)
        self.assertEqual(self.send(ticket)[0], 404)
        self.google.assert_not_called()

    def test_lost_create_response_recovers_original_document(self):
        ticket = self.sheet()["ticket"]
        self.google.side_effect = [google_docs._GoogleFailure(), {"files": []},
                                   {"files": [{"id": "abc-123"}]}, EMPTY, {}]
        self.assertEqual(self.send(ticket)[0], 502)
        self.assertEqual(self.send(ticket)[0], 409)
        self.assertEqual(self.send(ticket), (200, READY))
        creates = [c for c in self.google.call_args_list if c.args[1].endswith("files?fields=id")]
        self.assertEqual(len(creates), 1)
        self.assertIn(creates[0].args[2]["appProperties"]["lectroExport"], self.google.call_args_list[1].args[1])

    def test_lost_batch_recovers_without_overwriting_student_edits(self):
        ticket = self.sheet()["ticket"]
        self.google.side_effect = [{"id": "abc-123"}, EMPTY, google_docs._GoogleFailure(503)]
        self.assertEqual(self.send(ticket)[0], 502)
        label = self.google.call_args.args[2]["requests"][-1]["createNamedRange"]["name"]
        self.google.side_effect = [{"revisionId": "student", "body": {"content": [{"endIndex": 80}]}},
                                   {"namedRanges": {label: {}}}]
        self.assertEqual(self.send(ticket)[0], 409)
        self.assertEqual(self.send(ticket), (200, READY))
        self.assertEqual(self.google.call_count, 5)

    def test_rejected_operation_can_retry_concurrent_click_cannot_duplicate(self):
        ticket = self.sheet()["ticket"]
        def create(token, url, payload=None):
            if "files?" in url:
                self.assertEqual(self.send(ticket)[0], 409)
                return {"id": "abc-123"}
            return EMPTY if payload is None else {}
        self.google.side_effect = google_docs._GoogleFailure(403)
        self.assertEqual(self.send(ticket)[0], 502)
        self.google.side_effect = create
        self.assertEqual(self.send(ticket), (200, READY))
        self.assertEqual(self.google.call_count, 4)
