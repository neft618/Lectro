"""Incremental publication does not spend API credits for existing lectures."""

from argparse import Namespace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts import build_quiz_bank as build
from tests.test_quiz_bank import entry, lecture


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.root / 'draft'
        self.bank = self.root / 'bank.json'
        self.old = lecture("Маркетинг", "/marketing.txt")
        self.new = lecture("Математика", "/math.txt")
        self.ready = entry(self.old)
        build.save(self.bank, [self.ready])
        self.state = dict(demo=True, library=[self.old, self.new, self.new | {"kind": "seminar"}])
        self.args = Namespace(only=None, count=15, workers=2)
        self.enterContext(patch('builtins.print'))
        self.addCleanup(build.quiz_bank._load.cache_clear)

    def test_only_new_lecture_generated_and_complete_sets_are_reusable(self):
        new = entry(self.new)
        build.sync(self.folder, self.state, self.bank)
        with patch.object(build.quiz_files, 'read_asset', return_value=(
                self.new['links'][0]['url'], 'Расшифровка', ['Отрывок'])) as download, \
             patch.object(build, 'summarize', return_value=new['bullets']) as summarize, \
             patch.object(build.api, 'generate', side_effect=lambda title, bullets, count, level:
                          new['levels'][level]) as generate:
            for _ in range(2):
                for phase in ('notes', 'tests', 'extend', 'review', 'pack'):
                    build.run(self.folder, self.args, phase)
            download.assert_called_once_with(self.new['links'], build.notes_text)
            summarize.assert_called_once()
            self.assertEqual(generate.call_count, 3)
        rows = json.loads((self.folder / 'quiz_bank.json').read_text())
        self.assertCountEqual(rows, [self.ready, new | {'label': 'Конспект по расшифровке'}])

    def test_catalog_shift_or_private_state_cannot_relabel_old_files(self):
        build.sync(self.folder, self.state, self.bank)
        with self.assertRaises(SystemExit):
            build.sync(self.folder, dict(demo=True, library=[self.new]), self.bank)
        with self.assertRaises(SystemExit):
            build.sync(self.folder, self.state | {'demo': False}, self.bank)

    def test_missing_source_stops_publication_without_calling_model(self):
        build.sync(self.folder, self.state, self.bank)
        with patch.object(build.quiz_files, 'read_asset', return_value=('', '', [])), \
             patch.object(build, 'summarize') as summarize, self.assertRaises(SystemExit):
            build.run(self.folder, self.args, 'notes')
        summarize.assert_not_called()
        self.assertFalse((self.folder / 'quiz_bank.json').exists())


class SingleLectureTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())) / "job"
        self.row = lecture("Математика", "/math.pdf")
        self.url = self.row["links"][0]["url"]
        self.expected = entry(self.row)
        self.read = self.enterContext(patch.object(build.quiz_files, "read_asset",
                                                  return_value=(self.url, "Презентация", ["Текст"])))
        self.summary = self.enterContext(patch.object(build, "summarize", return_value=self.expected["bullets"]))
        self.generate = self.enterContext(patch.object(build.api, "generate", side_effect=self.questions))
        self.guard = Mock()
        self.calls = Mock()
        for name in ("guard", "summary", "generate"):
            self.calls.attach_mock(getattr(self, name), name)

    def questions(self, title, bullets, count, level):
        return self.expected["levels"][level][:count]

    def build(self):
        return build.build_entry(self.row, self.folder, self.guard)

    def test_complete_entry_restarts_without_spending_another_request(self):
        self.assertEqual(self.build(), self.expected)
        self.read.assert_called_once_with(self.row["links"], build.notes_text)
        self.summary.assert_called_once_with(self.row["course"] + ". " + self.row["title"], ["Текст"])
        self.assertEqual([name for name, *_ in self.calls.mock_calls],
                         ["guard", "summary"] + ["guard", "generate"] * 3)
        self.calls.reset_mock()
        self.assertEqual(self.build(), self.expected)
        self.assertEqual(self.calls.mock_calls, [])

    def test_empty_or_unrelated_asset_never_reaches_model(self):
        self.read.return_value = ("", "", [])
        self.assertIsNone(self.build())
        self.read.return_value = (self.url + ".txt", "Расшифровка", ["Другой файл"])
        with self.assertRaises(ValueError):
            self.build()
        self.assertEqual(self.calls.mock_calls, [])

    def test_drafts_bound_to_links_chosen_file_and_content(self):
        self.build()
        other = self.url + ".txt"
        self.row["links"].append({"url": other, "label": "Расшифровка"})
        self.build()
        self.row["links"].reverse()
        self.row["links"].append({"url": self.url + ".mp4", "label": "Видео"})
        self.build()
        self.read.return_value = (other, "Расшифровка", ["Текст"])
        result = self.build()
        self.assertEqual(result["asset"], build.quiz_bank.asset(other))
        self.assertEqual(result["label"], "Конспект по расшифровке")
        self.read.return_value = (other, "Расшифровка", ["Исправленный текст"])
        self.build()
        self.assertEqual(self.summary.call_count, 4)
        self.assertEqual(self.generate.call_count, 12)

    def test_guard_exception_is_not_a_provider_rejection(self):
        stop = build.api.ProviderError(502, "Лимит")
        self.guard.side_effect = [None, stop]
        with self.assertRaises(build.api.ProviderError) as caught:
            self.build()
        self.assertIs(caught.exception, stop)
        self.generate.assert_not_called()
        self.guard.side_effect = None
        self.assertEqual(self.build(), self.expected)
        self.summary.assert_called_once()

    def test_split_resumes_after_ten_and_restores_original_indices(self):
        basic = self.expected["levels"]["basic"]
        first = [q | {"source_index": 0} for q in basic[:10]]
        for status in (422, 502):
            with self.subTest(status=status):
                self.folder = self.folder / str(status)
                self.calls.reset_mock()
                self.generate.side_effect = [
                    build.api.ProviderError(status, "Разбить"),
                    first, basic[10:], self.expected["levels"]["medium"], self.expected["levels"]["hard"],
                ]
                self.guard.side_effect = [None, None, None, RuntimeError("Стоп")]
                with self.assertRaisesRegex(RuntimeError, "Стоп"):
                    self.build()
                self.guard.side_effect = None
                result = self.build()
                self.assertEqual([c.args[2] for c in self.generate.call_args_list], [15, 10, 5, 15, 15])
                self.assertEqual(self.guard.call_count, 7)
                self.summary.assert_called_once()
                tail = self.generate.call_args_list[2]
                self.assertEqual(tail.kwargs["exclude"], [q["text"] for q in first])
                self.assertEqual([q["source_index"] for q in result["levels"]["basic"][10:]],
                                 [1, 2, 3, 4, 0])
                build.quiz_bank.validate(result)

    def test_no_retry_loop_for_rejected_split_or_service_limits(self):
        rejected = build.api.ProviderError(422, "Не хватает материала")
        limited = build.api.ProviderError(429, "Лимит")
        self.generate.side_effect = [limited, rejected, rejected, limited]
        for error in (limited, rejected, limited):
            with self.assertRaises(build.api.ProviderError) as caught:
                self.build()
            self.assertIs(caught.exception, error)
        self.assertEqual([c.args[2] for c in self.generate.call_args_list], [15, 15, 10, 10])

    def test_review_batches_are_guarded_and_resumed_individually(self):
        repeated = self.expected["levels"]["basic"]
        review = self.expected["levels"]["medium"][:5]
        self.generate.side_effect = [repeated] * 3 + [review[:3], review[3:]]
        self.guard.side_effect = [None] * 5 + [RuntimeError("Стоп")]
        with self.assertRaisesRegex(RuntimeError, "Стоп"):
            self.build()
        self.guard.side_effect = None
        result = self.build()
        self.assertEqual(result["review"], review)
        self.assertEqual(self.generate.call_count, 5)
        self.assertEqual(self.guard.call_count, 7)
        for call, indices in zip(self.generate.call_args_list[3:], ([0, 1, 2], [3, 4])):
            self.assertEqual(call.args[2:], (len(indices), "medium"))
            self.assertEqual(call.kwargs["focus"], indices)
            self.assertCountEqual(call.kwargs["exclude"],
                                  [q["text"] for q in repeated if q["source_index"] in indices])
        build.quiz_bank.validate(result)

    def test_invalid_cross_topic_reuse_cannot_be_published(self):
        self.expected["levels"]["medium"][0]["text"] = self.expected["levels"]["basic"][1]["text"]
        with self.assertRaisesRegex(ValueError, "two different topics"):
            self.build()
        self.expected = entry(self.row)
        self.assertEqual(self.build(), self.expected)
        self.assertEqual([c.args[3] for c in self.generate.call_args_list], ["basic", "medium", "medium", "hard"])

    def test_large_review_exclusions_are_split_without_truncating_the_list(self):
        groups = [self.expected["levels"][level] for level in build.LEVELS]
        for index, group in enumerate(groups):
            for q in group:
                q["source_index"] = index
        extra = [[group[0] | {"text": f"Повторение {index}"}] for index, group in enumerate(groups)]
        self.generate.side_effect = groups + extra
        result = self.build()
        build.quiz_bank.validate(result)
        self.assertEqual(len(result["review"]), 3)
        for i, call in enumerate(self.generate.call_args_list[3:]):
            self.assertEqual(call.kwargs["focus"], [i])
            self.assertEqual(call.kwargs["exclude"], [q["text"] for q in groups[i]])


class SummaryTests(unittest.TestCase):
    def test_unavailable_key_is_a_provider_error(self):
        with patch.object(build.api, "_key", return_value=None), \
             self.assertRaises(build.api.ProviderError) as caught:
            build.summarize("Заголовок", ["Тема"])
        self.assertEqual(caught.exception.status, 503)

    def test_malformed_summary_is_a_provider_error(self):
        with patch.object(build.api, "_key", return_value="test"), \
             patch.object(build.api, "_post", return_value=[{}] * 5), \
             self.assertRaises(build.api.ProviderError) as caught:
            build.summarize("Заголовок", ["Тема"])
        self.assertEqual(caught.exception.status, 502)
