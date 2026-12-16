"""Provider contract and offline checks. The HTTP opener is always mocked."""
import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from lectro import quiz_provider as provider


TITLE = "HTTP"
NOTES = ["Превышение лимита запросов обозначается кодом 429.", "Временная недоступность — код 503."]
OTHER_HOST = "https://unrelated.example/test"


def question(i=0, **replace):
    return {"text": f"Задание {i}. Какой код обозначает превышение лимита запросов?",
            "choices": ["401", "503", "429", "200"], "correct": 2, "explanation": NOTES[0],
            "topic": "Коды ответов", "source_index": 0, **replace}


def completed(questions):
    part = {"type": "output_text", "text": json.dumps({"questions": questions})}
    return {"status": "completed", "output": [
        {"type": "reasoning"},
        {"type": "message", "role": "assistant", "status": "completed", "content": [part]},
    ]}


class QuizProviderTests(unittest.TestCase):
    def setUp(self):
        self.settings = {"OPENAI_API_KEY": "test-provider-key"}
        self.enterContext(patch("lectro.quiz_provider.os.getenv", side_effect=self.settings.get))
        self.factory = self.enterContext(patch("lectro.quiz_provider.build_opener"))
        self.http = self.factory.return_value.open
        self.questions = [question(i) for i in range(5)]

    def mock_body(self, body):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.http.return_value = io.BytesIO(raw)
        self.http.return_value.headers = {"Content-Length": str(len(raw))}

    def test_direct_openai_request_uses_strict_schema_no_storage_and_no_redirects(self):
        self.mock_body(completed(self.questions))
        self.assertTrue(provider.configured())
        self.assertEqual(provider.generate(TITLE, NOTES, 5, "medium"), self.questions)
        req, = self.http.call_args.args
        self.assertEqual(self.http.call_args.kwargs["timeout"], 75)
        self.assertEqual(req.full_url, "https://api.openai.com/v1/responses")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.headers["Authorization"], "Bearer test-provider-key")
        self.assertIsNone(self.factory.call_args.args[0]().redirect_request(req, None, 302, "", {}, OTHER_HOST))
        self.assertNotIn(b"test-provider-key", req.data)
        payload = json.loads(req.data)
        self.assertEqual(payload["model"], provider.DEFAULT_MODEL)
        self.assertFalse(payload["store"])
        self.assertEqual(payload["reasoning"], {"effort": "none"})
        self.assertGreater(payload["max_output_tokens"], 0)
        spec = payload["text"]["format"]
        self.assertEqual((spec["type"], spec["strict"]), ("json_schema", True))
        qs = spec["schema"]["properties"]["questions"]
        self.assertEqual(qs["type"], ["array", "null"])
        self.assertEqual((qs["minItems"], qs["maxItems"]), (5, 5))
        self.assertEqual(set(qs["items"]["required"]), set(question()))
        self.assertFalse(qs["items"]["additionalProperties"])
        self.assertEqual(qs["items"]["properties"]["source_index"]["enum"], [0, 1])

    def test_explicit_proxy_only_handles_the_openai_https_request(self):
        self.settings["LECTRO_QUIZ_PROXY"] = "http://local-proxy:10808"
        self.mock_body(completed(self.questions))
        provider.generate(TITLE, NOTES, 5, "medium")
        redirect, proxy = self.factory.call_args.args
        self.assertEqual(proxy.proxies, {"https": self.settings["LECTRO_QUIZ_PROXY"]})
        self.assertEqual(self.http.call_args.args[0].full_url, "https://api.openai.com/v1/responses")
        self.assertIsNone(redirect().redirect_request(None, None, 302, "", {}, OTHER_HOST))

    def test_bad_proxy_does_not_fall_back_to_a_direct_request(self):
        self.settings["LECTRO_QUIZ_PROXY"] = "http://invalid-proxy/path"
        with self.assertRaises(provider.ProviderError):
            provider.generate(TITLE, NOTES, 5, "medium")
        self.http.assert_not_called()

    def test_review_uses_only_requested_sources_and_preserves_indices(self):
        self.settings["LECTRO_QUIZ_MODEL"] = "custom-model"
        self.mock_body(completed([question(text="Что означает 503?", source_index=1,
                                           correct=1, explanation=NOTES[1])]))
        result = provider.generate(TITLE, NOTES, 1, "hard", focus=[1], exclude=["Предыдущий вопрос?"])
        self.assertEqual(result[0]["source_index"], 1)
        payload = json.loads(self.http.call_args.args[0].data)
        self.assertEqual(payload["model"], "custom-model")
        self.assertNotIn("reasoning", payload)
        data = json.loads(payload["input"])
        self.assertEqual(data["notes"], [{"source_index": 1, "text": NOTES[1]}])
        self.assertEqual(data["exclude"], ["Предыдущий вопрос?"])
        self.assertEqual(payload["text"]["format"]["schema"]["properties"]["questions"]
                         ["items"]["properties"]["source_index"]["enum"], [1])

    def test_empty_or_malformed_key_blocks_request(self):
        for key in ["", "   ", "a\nb", "пробный"]:
            with self.subTest(key=key):
                self.settings["OPENAI_API_KEY"] = key
                self.assertFalse(provider.configured())
                with self.assertRaises(provider.ProviderError) as error:
                    provider.generate(TITLE, NOTES, 5, "medium")
                self.assertEqual(error.exception.status, 503)
        self.http.assert_not_called()

    def test_snippets_keep_original_indices_without_links_contacts_or_duplicates(self):
        self.mock_body(completed(self.questions))
        notes = [NOTES[0], NOTES[0].upper(), "00:00:21", OTHER_HOST,
                 NOTES[1] + " info@example.org +7 (999) 222-33-44 https://t.me/lecturer"]
        provider.generate(TITLE + " @lecturer", notes, 5, "medium")
        payload = json.loads(self.http.call_args.args[0].data)
        data = json.loads(payload["input"])
        self.assertEqual(data["title"], TITLE)
        self.assertEqual(data["notes"], [{"source_index": 0, "text": NOTES[0]},
                                         {"source_index": 4, "text": NOTES[1]}])
        self.assertEqual(payload["text"]["format"]["schema"]["properties"]["questions"]
                         ["items"]["properties"]["source_index"]["enum"], [0, 4])
        self.mock_body(completed([{**q, "source_index": 1} for q in self.questions]))
        with self.assertRaises(provider.ProviderError):
            provider.generate(TITLE, notes, 5, "medium")

    def test_all_noise_or_insufficient_teaching_material(self):
        with self.assertRaises(provider.ProviderError) as error:
            provider.generate(TITLE, [OTHER_HOST, "01:25", "info@example.org"], 5, "medium")
        self.assertEqual(error.exception.status, 422)
        self.http.assert_not_called()
        self.mock_body(completed(None))
        with self.assertRaises(provider.ProviderError) as error:
            provider.generate(TITLE, ["Здравствуйте. Что-то не слышно. Всем пока!"], 5, "medium")
        self.assertEqual(error.exception.status, 422)
        self.http.assert_called_once()

    def test_long_lecture_and_review_with_all_previous_questions(self):
        notes = [f"Фрагмент {i} " + ("Анализ данных. " * 58)[:855] for i in range(24)]
        questions = [question(i, source_index=i) for i in range(15)]
        self.mock_body(completed(questions))
        self.assertEqual(provider.generate(TITLE, notes, 15, "medium"), questions)
        data = json.loads(json.loads(self.http.call_args.args[0].data)["input"])
        self.assertEqual([item["text"] for item in data["notes"]], [text.strip() for text in notes])
        repeated = [question(i+15, source_index=i) for i in (0, 4, 14)]
        self.mock_body(completed(repeated))
        review = provider.generate(TITLE, notes, 3, "medium", focus=[0, 4, 14],
                                   exclude=[q["text"] for q in questions])
        self.assertEqual(review, repeated)
        data = json.loads(json.loads(self.http.call_args.args[0].data)["input"])
        self.assertEqual(data["exclude"], [q["text"] for q in questions])

    def test_wrong_indices_dirty_text_duplicate_questions_and_extra_fields(self):
        for row in [None, {}, question(unexpected=True), question(text="  "), question(correct=True),
                    question(correct=-1), question(correct=4), question(source_index=2), question(source_index=False),
                    question(source_index=-1), question(choices=["a", " A.", "b", "c"]), question(choices="1234"),
                    question(choices=["a", "b", "c", 1]), question(choices=["a"]), question(topic="x"*121),
                    question(explanation=None), question(explanation=chr(0xd800)), question(text=OTHER_HOST),
                    question(topic="@student"), question(explanation="Пишите на info@example.org")]:
            with self.subTest(row=row), self.assertRaises(provider.ProviderError):
                provider.validate_questions([row], NOTES, 1)
        with self.assertRaises(provider.ProviderError):
            provider.validate_questions([question()], NOTES, 1, focus=[1])
        with self.assertRaises(provider.ProviderError):
            provider.validate_questions([question(), question(1)], NOTES, 2, focus=[0, 1])
        with self.assertRaises(provider.ProviderError):
            provider.validate_questions([question()], NOTES, 1, exclude=[question()["text"].upper()])
        with self.assertRaises(provider.ProviderError):
            provider.validate_questions([question(), question()], NOTES, 2)
        with self.assertRaises(provider.ProviderError):
            provider.validate_questions([question(text="Что ещё сделать?")], NOTES, 1,
                                        exclude=["Вопрос 2. ЧТО  ЕЩЕ сделать!"])

    def test_reject_incomplete_malformed_refused_duplicate_and_oversized_results(self):
        normal = completed(self.questions)
        refused = completed(self.questions)
        refused["output"][1]["content"] = [{"type": "refusal", "refusal": "test-provider-key"}]
        for body in [b"{}", b"{", b"[]" + b" "*provider._MAX_RESPONSE, b"Accepted", b"\xff", refused,
                     {"questions": self.questions}, {**normal, "status": "incomplete"},
                     {**normal, "incomplete_details": {"reason": "max_output_tokens"}},
                     {**normal, "output": normal["output"] * 2}, completed(self.questions[:3])]:
            with self.subTest(body=repr(body)[:30]), self.assertRaises(provider.ProviderError) as error:
                self.mock_body(body)
                provider.generate(TITLE, NOTES, 5, "basic")
            self.assertEqual(error.exception.status, 502)
            self.assertNotIn("test-provider-key", str(error.exception))
        self.mock_body(normal)
        self.http.return_value.headers["Content-Length"] = "50000"
        with self.assertRaises(provider.ProviderError):
            provider.generate(TITLE, NOTES, 5, "basic")

    def test_safe_errors_do_not_retry_requests_or_include_provider_details(self):
        for issue, expected in [(TimeoutError("test-provider-key"), 504), (OSError("test-provider-key"), 502),
                                (URLError(TimeoutError("test-provider-key")), 504),
                                (HTTPError(OTHER_HOST, 401, "test-provider-key", {}, None), 503),
                                (HTTPError(OTHER_HOST, 429, "test-provider-key", {}, None), 429),
                                (HTTPError(OTHER_HOST, 503, "test-provider-key", {}, None), 502),
                                (HTTPError(OTHER_HOST, 504, "test-provider-key", {}, None), 504)]:
            with self.subTest(error=type(issue)):
                self.http.reset_mock()
                self.http.side_effect = issue
                with self.assertRaises(provider.ProviderError) as error:
                    provider.generate(TITLE, NOTES, 5, "basic")
                self.assertEqual(error.exception.status, expected)
                self.assertNotIn("test-provider-key", str(error.exception))
                self.assertNotIn(OTHER_HOST, str(error.exception))
                self.http.assert_called_once()

    def test_invalid_inputs_never_call_a_provider(self):
        for notes, count, level, focus in [([], 5, "basic", None), (NOTES, 5, "other", None),
                                           (NOTES, 50, "basic", None), (["x"*32000], 5, "basic", None),
                                           (NOTES, 1, "basic", []), (NOTES, 1, "basic", [-1]),
                                           (NOTES, True, "basic", [0]), (NOTES, 1, "hard", [False])]:
            with self.assertRaises(provider.ProviderError) as error:
                provider.generate(TITLE, notes, count, level, focus=focus)
            self.assertEqual(error.exception.status, 400)
        self.http.assert_not_called()
