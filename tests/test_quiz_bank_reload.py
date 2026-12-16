"""Atomic, append-only quiz bank upgrades in a running web worker."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from lectro import quiz_bank
from tests.test_quiz_bank import entry, lecture


class QuizBankReloadTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.base = root / "base.json"
        self.live = root / "live.json"
        self.rows = [lecture("Математика", "/one.txt"), lecture("Маркетинг", "/two.txt"),
                     lecture("Анализ данных", "/three.txt")]
        self.entries = list(map(entry, self.rows))
        self.ids = list(map(quiz_bank.source_id, self.entries))
        self.base.write_text(json.dumps(self.entries[:1]), encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {"LECTRO_QUIZ_BANK": str(self.base),
                                                  "LECTRO_QUIZ_LIVE_BANK": str(self.live)}))
        self.addCleanup(quiz_bank._load.cache_clear)
        self.addCleanup(quiz_bank._live.cache_clear)

    def publish(self, rows, timestamp=None):
        draft = self.live.with_suffix(".tmp")
        draft.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        if timestamp:
            os.utime(draft, ns=(timestamp, timestamp))
        draft.replace(self.live)

    def assert_bank(self, count):
        entries, files = quiz_bank.catalog()
        self.assertCountEqual(entries, self.ids[:count])
        self.assertCountEqual(files.values(), entries)
        for i, row in enumerate(self.rows):
            self.assertEqual(quiz_bank.match(row), self.ids[i] if i < count else None)

    def test_base_remains_unchanged_and_old_readers_keep_their_snapshot(self):
        self.assert_bank(1)
        base = quiz_bank.catalog()
        self.publish(self.entries[:2])
        self.assert_bank(2)
        active = quiz_bank.catalog()
        self.publish(self.entries[::-1])
        self.assert_bank(3)
        self.assertEqual(len(active[0]), 2)
        self.assertEqual(len(base[0]), 1)
        self.assertIs(quiz_bank._load(str(self.base)), base)
        with patch.dict(os.environ, {"LECTRO_QUIZ_LIVE_BANK": ""}):
            self.assertIs(quiz_bank.catalog(), base)

    def test_worker_memoizes_bad_publications_and_recovers_after_atomic_replace(self):
        self.live.write_text("{", encoding="utf-8")
        with self.assertLogs("lectro.quiz_bank", "WARNING") as logs:
            self.assert_bank(1)
            self.assert_bank(1)
        self.assertEqual(len(logs.records), 1)
        self.publish(self.entries[:2])
        self.assert_bank(2)
        self.live.unlink()
        self.assert_bank(2)
        for invalid in (None, {}, [None], [*self.entries[:2], {}], self.entries + [self.entries[1]]):
            self.publish(invalid)
            with self.assertLogs("lectro.quiz_bank", "WARNING"):
                self.assert_bank(2)
        self.publish(self.entries)
        self.assert_bank(3)

    def test_full_snapshot_cannot_drop_or_edit_existing_sets(self):
        self.publish(self.entries[:2])
        self.assert_bank(2)
        changed = deepcopy(self.entries)
        changed[0]["levels"]["basic"][0]["correct"] = 2  # source_id is unchanged.
        bad_question = deepcopy(self.entries)
        bad_question[2]["levels"]["hard"][0]["correct"] = 9
        moved = deepcopy(self.entries)
        moved[1]["date"] = "2026-11-14"
        for invalid in (self.entries[1:], self.entries[::2], changed, bad_question, moved):
            self.publish(invalid)
            with self.assertLogs("lectro.quiz_bank", "WARNING"):
                self.assert_bank(2)

    def test_inode_change_detected_even_when_size_and_mtime_are_identical(self):
        invalid = deepcopy(self.entries)
        invalid[0]["lecture_number"] = 3
        self.publish(invalid)
        before = self.live.stat()
        with self.assertLogs("lectro.quiz_bank", "WARNING"):
            self.assert_bank(1)
        self.publish(self.entries, before.st_mtime_ns)
        after = self.live.stat()
        self.assertEqual((before.st_mtime_ns, before.st_size), (after.st_mtime_ns, after.st_size))
        self.assertNotEqual(before.st_ino, after.st_ino)
        self.assert_bank(3)

    def test_read_error_is_retried_and_threads_share_one_parse(self):
        self.publish(self.entries[:2])
        self.assert_bank(2)
        self.publish(self.entries)
        with patch.object(Path, "open", side_effect=PermissionError):
            self.assert_bank(2)
        with patch.object(quiz_bank, "_index", wraps=quiz_bank._index) as parse:
            with ThreadPoolExecutor(max_workers=8) as pool:
                snapshots = list(pool.map(lambda _: quiz_bank.catalog(), range(32)))
            self.assertTrue(all(result is snapshots[0] for result in snapshots))
            self.assert_bank(3)
            parse.assert_called_once()

    def test_switching_configs_never_reuses_another_live_bank(self):
        self.publish(self.entries[:2])
        self.assert_bank(2)
        self.live.unlink()
        other = self.base.with_name("other.json")
        other.write_text(json.dumps(self.entries[2:]), encoding="utf-8")
        with patch.dict(os.environ, {"LECTRO_QUIZ_BANK": str(other)}):
            self.assertEqual(list(quiz_bank.catalog()[0]), self.ids[2:])
        with patch.dict(os.environ, {"LECTRO_QUIZ_LIVE_BANK": str(other.with_suffix(".missing"))}):
            self.assert_bank(1)
