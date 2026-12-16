"""Published quiz sets, their lecture binding and their public/private WSGI flow."""

import json
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from lectro import lecture_links, quiz_bank, quiz_provider
from lectro.database import connect_database
from lectro.materials import DISK_ROOT
from lectro.schedule import Lesson
from lectro.storage import Store
from tests.test_web import request, signed


START = datetime(2026, 11, 12, 14, tzinfo=timezone.utc)
DATE = START.date().isoformat()


def lecture(course, file):
    return {"course": course, "lecture_number": 2, "date": DATE, "title": f"Лекция № 2. {course}",
            "kind": "lecture", "group_id": None, "links": [{"label": "Презентация", "url": DISK_ROOT + file}]}


def entry(row):
    def question(level, i):
        return {"source_index": i % 5, "topic": f"Тема {i % 5}", "correct": i % 4,
                "text": f"{level} — задание {i}", "choices": ["Ответ А", "Ответ Б", "Ответ В", "Ответ Г"],
                "explanation": f"Разбор задания {i}"}

    return {**{k: row[k] for k in ("course", "lecture_number", "date", "title")},
            "asset": quiz_bank.asset(row["links"][0]["url"]), "label": "Конспект по слайдам",
            "bullets": [f"{row['course']}, фрагмент {i}" for i in range(5)],
            "levels": {level: [question(level, i) for i in range(15)] for level in quiz_bank.LEVELS}}


class PublishedBankTests(unittest.TestCase):
    def test_shipped_bank_has_valid_keys_questions_and_review_coverage(self):
        path = Path(quiz_bank.__file__).parent / "content" / "quiz_bank.json"
        with patch.dict("os.environ", {"LECTRO_QUIZ_BANK": str(path)}):
            entries, files = quiz_bank.catalog()  # Runs the same validation as the web process.
        self.assertGreaterEqual(len(entries), 45)
        self.assertGreaterEqual(len({entry["course"] for entry in entries.values()}), 5)
        for source, item in entries.items():
            with self.subTest(title=item["title"]):
                self.assertRegex(item["asset"], r"^[a-f0-9]{64}$")
                self.assertEqual(files[(item["course"], item["asset"])], source)
                self.assertTrue(all(isinstance(line, str) and line.strip() for line in item["bullets"]))
                self.assertEqual({key: len(qs) for key, qs in item["levels"].items()},
                                 {"basic": 15, "medium": 15, "hard": 15})


class QuizBankTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(str(root / "db"))
        self.addCleanup(self.store.close)
        self.addCleanup(quiz_bank._load.cache_clear)
        self.rows = [lecture("Маркетинг", "/marketing.pdf"), lecture("Математика", "/math.pdf")]
        self.entries = list(map(entry, self.rows))
        self.ids = list(map(quiz_bank.source_id, self.entries))
        path = root / "bank.json"
        path.write_text(json.dumps(self.entries, ensure_ascii=False), encoding="utf-8")
        self.enterContext(patch.dict("os.environ", {"LECTRO_QUIZ_BANK": str(path), "LECTRO_QUIZ_ENABLED": "1",
                                                   "TELEGRAM_BOT_TOKEN": "unit-test-token"}))
        self.enterContext(patch("lectro.web.database", return_value=self.store))
        self.enterContext(patch.object(quiz_provider, "configured", return_value=False))
        self.enterContext(patch.object(quiz_provider, "generate", side_effect=AssertionError("Live call")))
        self.store.replace_schedule([Lesson(row["course"], row["title"], "lecture", None, START,
                                           START + timedelta(hours=1), row["course"]) for row in self.rows], START)
        for user, row in enumerate(self.rows, 1):
            self.store.subscribe(user, row["course"], 0, START)
        self.snapshot(self.rows)

    def snapshot(self, rows):
        payload = {"study": {"checked_at": START.isoformat(), "records": rows}}
        with closing(connect_database(self.store.path)) as db, db:
            db.execute(lecture_links._SCHEMA)
            db.execute("INSERT OR REPLACE INTO lecture_link_snapshot VALUES(1,?,?)",
                       (START.isoformat(), json.dumps(payload)))

    def post(self, action, user=1, status=200, **data):
        token = signed(user) if user else ""
        code, result = request("/api/quiz-" + action, "POST", token, data)
        self.assertEqual(code, status, result)
        if status != 200:
            self.assertEqual(set(result), {"error"})
        return result

    def start(self, user=1, status=200, **kwargs):
        options = dict(source=self.ids[0], mode="ai", count=15, difficulty="hard")
        return self.post("start", user, status, **(options | kwargs))

    def test_published_lectures_in_schedule_library_and_notes_are_scoped_by_course(self):
        for user in (None, 1, 2):
            expected = self.ids if not user else [self.ids[user - 1]]
            code, state = request("/api/state?date=" + DATE, token=signed(user) if user else "")
            self.assertEqual(code, 200)
            self.assertCountEqual([row["quiz"]["source"] for row in state["library"]], expected)
            self.assertCountEqual([row["materials"]["quiz"]["source"] for row in state["lessons"]], expected)
            self.assertNotIn("Разбор задания", json.dumps(state, ensure_ascii=False))
            for row in state["library"]:
                config = row["quiz"]
                self.assertTrue(config["prebuilt"])
                self.assertEqual(config["lengths"], [5, 10, 15])
                self.assertEqual(config["difficulties"], ["basic", "medium", "hard"])
                notes = self.post("notes", user, source=config["source"])
                bank = self.entries[self.ids.index(config["source"])]
                self.assertEqual(notes, {"fragments": bank["bullets"], "label": bank["label"]})
        self.post("notes", 2, 404, source=self.ids[0])
        self.start(1, 404, source=self.ids[1])
        self.start(1, 403, mode="practice")

    def test_changed_file_or_lecture_identity_cannot_authorize_notes_or_start(self):
        for changed in ({"lecture_number": 3}, {"course": "Математика"}, {"group_id": 1},
                        {"date": "2026-11-11"}, {"kind": "seminar"}, {"links": self.rows[1]["links"]}):
            with self.subTest(changed=changed):
                self.snapshot([self.rows[0] | changed])
                self.post("notes", None, 404, source=self.ids[0])
                self.start(1, 404)

    def test_removed_lecture_invalidates_an_existing_attempt_and_its_notes(self):
        attempt = self.start()["attempt"]
        self.snapshot(self.rows[1:])
        self.post("notes", 1, 404, source=self.ids[0])
        self.start(None, 404)
        self.post("answer", 1, 404, attempt=attempt, index=0, choice=1)
        self.post("review", 1, 404, attempt=attempt)
        self.start(2, source=self.ids[1], difficulty="medium", count=10)

    def test_guest_and_student_cannot_answer_for_each_other(self):
        for owner, other in ((None, 1), (1, None)):
            attempt = self.start(owner, count=5, difficulty="basic")["attempt"]
            self.post("answer", other, 404, attempt=attempt, index=0, choice=0)
            self.post("review", other, 404, attempt=attempt)
            self.post("answer", owner, attempt=attempt, index=0, choice=0)

    def test_full_test_then_fresh_review_for_missed_topics_without_provider(self):
        bank = self.entries[0]
        expected = {q["text"]: q for q in quiz_bank.all_questions(bank)}
        for user in (None, 1):
            session = self.start(user)
            seen = set()
            for review in (False, True):
                self.assertEqual(set(session), {"attempt", "mode", "count", "question"})
                self.assertEqual(session["count"], 2 if review else 15)
                question = session["question"]
                topics = []
                for i in range(session["count"]):
                    self.assertEqual(set(question), {"index", "text", "choices"})
                    self.assertEqual(question["index"], i)
                    self.assertNotIn(question["text"], seen)
                    seen.add(question["text"])
                    q = expected[question["text"]]
                    if not review:
                        self.assertIn(q, bank["levels"]["hard"])
                    topics.append(q["source_index"])
                    right = question["choices"].index(q["choices"][q["correct"]])
                    error = not review and q["source_index"] in (1, 3)
                    result = self.post("answer", user, attempt=session["attempt"], index=i,
                                       choice=(right + int(error)) % 4)
                    self.assertEqual(result["correct"], right)
                    self.assertEqual(result["source_text"], bank["bullets"][q["source_index"]])
                    self.assertEqual(result["source_label"], bank["label"])
                    question = result["next"]
                    if question:
                        self.assertIsNone(result["summary"])
                self.assertIsNone(question)
                self.assertEqual(result["summary"]["score"], 2 if review else 9)
                if review:
                    self.assertCountEqual(topics, [1, 3])
                    self.assertEqual(result["summary"]["review_count"], 0)
                else:
                    self.assertEqual(result["summary"]["review_count"], 2)
                    session = self.post("review", user, attempt=session["attempt"])

    def test_bank_requires_new_review_questions_even_after_all_fifteen(self):
        bank = self.entries[0]
        bank["levels"] = dict.fromkeys(quiz_bank.LEVELS, bank["levels"]["hard"])
        with self.assertRaises(ValueError):
            quiz_bank.validate(bank)
        bank["review"] = [q | {"text": "Повторение " + q["text"]} for q in bank["levels"]["hard"][:5]]
        quiz_bank.validate(bank)
