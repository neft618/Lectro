"""Exercise the Telegram and public quiz routes against an isolated SQLite store."""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from lectro import quiz, quiz_provider
from lectro.materials import library_for
from lectro.schedule import COURSE, Lesson
from lectro.storage import Store
from tests.test_web import request, signed


SOURCE = "2026-12-03"
NOTES = {row["date"]: row for row in library_for([COURSE])}
BANK = quiz._PRACTICE[SOURCE]


class QuizTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.store = Store(str(Path(tmp) / "db"))
        self.addCleanup(self.store.close)
        self.enterContext(patch("lectro.web.database", return_value=self.store))
        self.enterContext(patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "unit-test-token", "LECTRO_QUIZ_ENABLED": "1"}))
        self.configured = self.enterContext(patch.object(quiz_provider, "configured", return_value=True))
        self.generate = self.enterContext(patch.object(quiz_provider, "generate", return_value=BANK[:5]))
        self.clock = self.enterContext(patch("lectro.web.datetime", wraps=datetime)).now
        self.clock.return_value = now = datetime(2026, 12, 16, tzinfo=timezone.utc)
        lessons = []
        for day, note in NOTES.items():
            start = datetime.fromisoformat(day + "T19:40:00+03:00")
            lessons.append(Lesson(day, note["title"], "lecture", None, start, start + timedelta(hours=1), COURSE))
        self.store.replace_schedule(lessons, now)
        for user in (1, 2):
            self.store.subscribe(user, COURSE, 0, now)

    def token(self, user):
        return signed(user, int(self.clock.return_value.timestamp())) if user else ""

    @patch.dict("os.environ", {"LECTRO_QUIZ_ENABLED": "0"})
    def test_baseline_preserves_the_original_questions_but_disables_training(self):
        state = request("/api/state", token=self.token(1))[1]
        for item in state["library"]:
            self.assertNotIn("quiz", item)
            self.assertTrue(item["questions"])
        self.start(status=404)
        self.generate.assert_not_called()

    @patch("lectro.quiz._ATTEMPTS_PER_USER", 2)
    def test_cached_and_ready_attempts_are_bounded_per_student(self):
        self.start(mode="practice")
        self.start()
        self.start(status=429)
        self.start(2)
        self.clock.return_value += timedelta(seconds=quiz._ATTEMPT_TTL)
        self.start()
        self.generate.assert_called_once()

    def post(self, action, user=1, status=200, **data):
        code, result = request("/api/quiz-" + action, "POST", self.token(user), data)
        self.assertEqual(code, status, result)
        if status != 200:
            self.assertEqual(set(result), {"error"})
        return result

    def start(self, user=1, status=200, **overrides):
        options = dict(source=SOURCE, count=5, difficulty="basic", mode="ai")
        return self.post("start", user, status, **(options | overrides))

    def finish(self, session, questions, *, user=1, errors=()):
        """Find answers by text so the checks exercise the shuffled server-side key."""
        expected = {q["text"]: q for q in questions}
        self.assertEqual(session["count"], len(expected))
        question = session["question"]
        for index in range(session["count"]):
            self.assertEqual(set(question), {"index", "choices", "text"})
            self.assertEqual(question["index"], index)
            q = expected.pop(question["text"])
            self.assertCountEqual(question["choices"], q["choices"])
            right = question["choices"].index(q["choices"][q["correct"]])
            choice = (right + int(q["source_index"] in errors)) % 4
            data = dict(attempt=session["attempt"], index=index, choice=choice)
            result = self.post("answer", user, **data)
            self.assertEqual(result["correct"], right)
            self.assertEqual(result["source_text"], NOTES[SOURCE]["bullets"][q["source_index"]])
            self.assertEqual(result["explanation"], q["explanation"])
            self.assertEqual(result["topic"], q["topic"])
            self.assertEqual(self.post("answer", user, **data), result)
            question = result["next"]
            if expected:
                self.assertIsNone(result["summary"])
        self.assertIsNone(question)
        return result["summary"]

    def test_quiz_is_attached_to_the_same_notes_in_all_three_views(self):
        for day in NOTES:
            self.store.mark_lesson(1, day, 1, False, None, self.clock.return_value)
        for day, note in NOTES.items():
            route = "/api/state?date=" + day
            state = request(route, token=self.token(1))[1]
            config = dict(source=day, title=note["title"].removeprefix("ИИ-конспект · "),
                          mode="ai", lengths=[5, 10, 15])
            self.assertEqual(state["lessons"][0]["materials"]["quiz"], config)
            missed = next(row for row in state["preparation"] if row["key"] == day)
            self.assertEqual(missed["materials"]["quiz"], config)
            card = next(row for row in state["library"] if row["date"] == day)
            self.assertEqual(card["quiz"], config)
            public = request(route)[1]["lessons"][0]["materials"]["quiz"]
            self.assertEqual(public, config | {"mode": "practice", "lengths": [5]})
        self.generate.assert_not_called()

    def test_preview_and_offline_modes_cannot_trigger_generation(self):
        self.start(None, 403)
        self.start(3, 404)
        self.assertEqual(request("/api/quiz-start", "POST", "tma broken", {})[0], 401)
        session = self.start(None, mode="practice")
        self.assertEqual(session["mode"], "practice")
        summary = self.finish(session, BANK[:5], user=None, errors=(1, 4))
        self.assertEqual((summary["score"], summary["review_count"]), (3, 2))
        retry = self.post("review", None, attempt=session["attempt"])
        self.assertEqual(self.finish(retry, [BANK[6], BANK[9]], user=None)["score"], 2)
        self.assertEqual(self.start(mode="practice")["mode"], "practice")
        self.configured.return_value = False
        self.start(status=403)
        self.assertEqual(self.start(mode="practice")["mode"], "practice")
        self.generate.assert_not_called()

    def test_invalid_inputs_and_unknown_sources(self):
        for source in (None, [], "2026-12-04"):
            self.start(status=404, source=source)
        for overrides in ({"count": 0}, {"count": 5.0}, {"count": True}, {"mode": "practice", "count": 10},
                          {"difficulty": None}, {"difficulty": "expert"}):
            self.start(status=400, **overrides)
        session = self.start(mode="practice")
        for index, choice in ((False, 1), (-1, 1), (0, True), (0, 4), (0, -1), (None, 0)):
            self.post("answer", status=400, attempt=session["attempt"], index=index, choice=choice)
        self.post("review", status=400, attempt=[])
        self.post("answer", status=404, attempt="x" * 32, index=0, choice=1)
        self.generate.assert_not_called()

    def test_attempt_owner_subscription_and_expiry(self):
        attempt = self.start()["attempt"]
        for user in (None, 2):
            self.post("answer", user, 404, attempt=attempt, index=0, choice=2)
            self.post("review", user, 404, attempt=attempt)
        self.store.unsubscribe(1)
        self.post("answer", status=404, attempt=attempt, index=0, choice=2)
        self.store.subscribe(1, COURSE, 0, self.clock.return_value)
        self.clock.return_value += timedelta(seconds=quiz._ATTEMPT_TTL)
        self.post("answer", status=404, attempt=attempt, index=0, choice=2)
        self.post("review", status=404, attempt=attempt)

    def test_shuffled_answer_key_does_not_leak_and_perfect_score_has_no_review(self):
        with patch("lectro.quiz.secrets.SystemRandom") as rng:
            rng.return_value.sample.return_value = [3, 2, 1, 0]
            rng.return_value.shuffle.side_effect = lambda rows: rows.reverse()
            session = self.start()
        self.assertEqual(set(session), {"attempt", "mode", "count", "question"})
        self.assertEqual(session["question"]["text"], BANK[4]["text"])
        self.assertEqual(session["question"]["choices"], BANK[4]["choices"][::-1])
        summary = self.finish(session, BANK[:5])
        self.assertEqual((summary["score"], summary["count"], summary["review_count"]), (5, 5, 0))
        self.post("review", status=409, attempt=session["attempt"])

    def test_answers_are_sequential_and_cannot_be_overwritten(self):
        attempt = self.start()["attempt"]
        self.post("review", status=409, attempt=attempt)
        self.post("answer", status=409, attempt=attempt, index=1, choice=0)
        self.post("answer", attempt=attempt, index=0, choice=1)
        self.post("answer", status=409, attempt=attempt, index=0, choice=0)

    def test_longer_tests_group_repeated_topics_and_limit_reviews_to_three(self):
        questions = BANK + [q | {"text": "Дополнительный вопрос. " + q["text"]} for q in BANK[:5]]
        for count in (10, 15):
            self.generate.return_value = questions[:count]
            session = self.start(count=count)
            summary = self.finish(session, questions[:count], errors=(0, 1, 2, 4))
            self.assertEqual((summary["score"], summary["review_count"]), (count // 5, 3))
            self.assertEqual([topic["total"] for topic in summary["topics"]], [count // 5] * 5)

    def test_review_uses_only_missed_fragments_and_excludes_all_old_questions(self):
        session = self.start(difficulty="hard")
        summary = self.finish(session, BANK[:5], errors=(0, 3))
        self.assertEqual((summary["score"], summary["review_count"]), (3, 2))
        missed = {topic["topic"] for topic in summary["topics"] if not topic["correct"]}
        self.assertEqual(missed, {BANK[0]["topic"], BANK[3]["topic"]})
        for name in missed:
            self.assertIn(name, summary["recommendation"])
        self.generate.return_value = [BANK[5], BANK[8]]
        review = self.post("review", attempt=session["attempt"], focus=[4])
        note = NOTES[SOURCE]
        self.generate.assert_called_with(note["title"], note["bullets"], 2, "hard",
                                         focus=[0, 3], exclude=sorted(q["text"] for q in BANK[:5]))
        result = self.finish(review, self.generate.return_value, errors=(0,))
        self.assertEqual((result["score"], result["review_count"]), (1, 0))
        self.post("review", status=409, attempt=review["attempt"])

    def test_inflight_request_and_cached_set_are_shared_but_answers_are_private(self):
        def generate(*args, **kwargs):
            self.start(2, 409)
            return BANK[:5]

        self.generate.side_effect = generate
        first = self.start()
        other = self.start(2)
        self.assertNotEqual(first["attempt"], other["attempt"])
        self.assertEqual(self.finish(first, BANK[:5], errors=(1,))["score"], 4)
        self.assertEqual(self.finish(other, BANK[:5], user=2)["score"], 5)
        self.generate.assert_called_once()
        self.generate.side_effect = None
        self.clock.return_value += timedelta(seconds=quiz._CACHE_TTL + 1)
        self.start()
        self.assertEqual(self.generate.call_count, 2)

    @patch("lectro.quiz._TOTAL_LIMIT", 3)
    @patch("lectro.quiz._USER_LIMIT", 2)
    def test_failure_frees_claim_but_counts_towards_rolling_limits(self):
        self.generate.side_effect = quiz_provider.ProviderError(504, "Повторите запрос позже.")
        self.start(status=504)
        self.generate.side_effect = None
        self.start()
        self.start(status=429, difficulty="medium")
        self.start(2, difficulty="medium")
        self.start(2, 429, difficulty="hard")
        self.start(mode="practice")
        self.start(2)
        self.assertEqual(self.generate.call_count, 3)
        self.clock.return_value += timedelta(days=1)
        self.start(difficulty="hard")
        self.assertEqual(self.generate.call_count, 4)
