"""Run independent publication cycles without networking or credentials."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from lectro import quiz_bank, quiz_provider
from scripts import quiz_worker as worker
from tests.test_quiz_bank import entry, lecture


class WorkerTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.jobs, self.live = root / "jobs", root / "live.json"
        self.old = lecture("Маркетинг", "/marketing.txt")
        self.new = lecture("Математика", "/math.txt")
        self.other = lecture("Исследования", "/research.pdf")
        base = root / "base.json"
        worker.build.save(base, [entry(self.old)])
        self.enterContext(patch.object(worker.build, "BANK", base))
        self.rows = self.enterContext(patch.object(worker, "lectures", return_value=[self.old, self.new]))
        self.build = self.enterContext(patch.object(worker.build, "build_entry"))
        self.clock = self.enterContext(patch.object(worker.time, "time", return_value=200000))
        self.addCleanup(quiz_bank._load.cache_clear)

        def build(row, directory, request_guard):
            request_guard()
            return entry(row)

        self.build.side_effect = build

    def cycle(self, limit=40):
        return worker.cycle(self.jobs, self.live, limit)

    def test_published_once_visible_to_web_and_untouched_on_retry(self):
        with patch.dict(
            "os.environ", {"LECTRO_QUIZ_BANK": str(worker.build.BANK), "LECTRO_QUIZ_LIVE_BANK": str(self.live)}
        ):
            self.assertIsNone(quiz_bank.match(self.new))
            report = self.cycle()
            self.assertEqual((report["published"], report["requests_24h"]), (1, 1))
            self.assertEqual(quiz_bank.match(self.new), quiz_bank.source_id(entry(self.new)))
            self.assertEqual(self.cycle()["ready"], 2)
            self.build.assert_called_once()
            self.assertEqual(json.loads(self.live.read_text()), [entry(self.old), entry(self.new)])

    def test_pause_on_provider_failure_survives_restart(self):
        self.rows.return_value.append(self.other)

        def fail(row, path, guard):
            guard()
            raise quiz_provider.ProviderError(429, "Limit")

        self.build.side_effect = fail
        result = self.cycle()
        self.assertEqual((result["errors"], result["waiting"], result["requests_24h"]), (1, 1, 1))
        self.clock.return_value += 1000
        self.assertEqual(self.cycle()["waiting"], 2)
        self.build.assert_called_once()
        self.assertFalse(self.live.exists())

    def test_rolling_limit_counts_failed_requests_and_rolls_over(self):
        self.rows.return_value.append(self.other)
        self.assertEqual(self.cycle(1)["published"], 1)
        self.clock.return_value += 86399
        self.assertEqual(self.cycle(1)["waiting"], 1)
        self.clock.return_value += 2
        report = self.cycle(1)
        self.assertEqual((report["published"], report["requests_24h"], report["ready"]), (1, 1, 3))

    def test_budget_can_stop_a_job_midway(self):
        def spend(row, path, guard):
            guard()
            guard()
            self.fail("guard did not stop the job")

        self.build.side_effect = spend
        self.assertEqual(self.cycle(1)["waiting"], 1)
        self.assertFalse(self.live.exists())
        self.cycle(1)
        self.build.assert_called_once()

    def test_one_unreadable_document_does_not_block_another(self):
        self.rows.return_value.extend([self.other, lecture("Видео", "/video.mp4")])
        self.build.side_effect = [None, entry(self.other)]
        result = self.cycle()
        self.assertEqual((result["errors"], result["waiting"], result["ready"]), (1, 1, 2))
        self.assertEqual(self.cycle()["waiting"], 2)
        self.assertEqual(self.build.call_count, 2)

    def test_catalog_change_or_mismatched_asset_rejects_publication(self):
        self.rows.side_effect = [[self.new], []]
        self.assertEqual(self.cycle()["errors"], 1)
        self.assertFalse(self.live.exists())
        self.rows.side_effect = None
        self.clock.return_value += 1800
        self.build.side_effect = [entry(self.other)]
        self.assertEqual(self.cycle()["errors"], 1)
        self.assertFalse(self.live.exists())

    def test_invalid_previous_bank_and_second_writer_are_blocked(self):
        with worker.locked(self.jobs), self.assertRaises(BlockingIOError):
            self.cycle()
        self.live.write_text("[]")
        with self.assertRaises(ValueError):
            self.cycle()
        self.build.assert_not_called()
        self.assertEqual(self.live.read_text(), "[]")
