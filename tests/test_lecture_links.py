import sqlite3
from contextlib import closing
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from lectro.lecture_links import COURSE, _FOLDER, enrich_lecture_materials, refresh_lecture_links


NOW = datetime(2026, 12, 4, tzinfo=timezone.utc)
PDF = "05. Презентация лекции_API и ИИ-интеграции_3 декабря 2026.pdf"
TXT = "05. Расшифровка лекции_API и ИИ-интеграции_3 декабря 2026.txt"
NEW = "06. Запись лекции_Продуктовые решения_10 декабря 2026.mp4"
UNDATED = "06. Занятие_06_Продуктовые решения.pdf"


def files_page(names, offset=0, total=None):
    return {"offset": offset, "total": len(names) if total is None else total,
            "items": [{"type": "file", "name": name, "path": f"{_FOLDER}/{name}"} for name in names]}


class LectureLinkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "db.sqlite"
        self.slot = {"course": COURSE, "key": "L6", "kind": "lecture", "starts_at": "2026-12-10T16:40:00Z"}
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE lessons(lesson_key TEXT, starts_at TEXT, course TEXT, kind TEXT, active INTEGER)")
            db.execute("INSERT INTO lessons VALUES(?,?,?,?,1)", ("L6", self.slot["starts_at"], COURSE, "lecture"))

    def test_paginated_discovery_stable_links_and_no_generated_text_for_new_file(self):
        with patch("lectro.lecture_links._page", side_effect=[files_page([PDF, TXT], 0, 4),
                                                              files_page([NEW, UNDATED], 2, 4)]) as fetch:
            self.assertEqual(refresh_lecture_links(self.db, NOW), 2)
            self.assertEqual([x.args[0] for x in fetch.call_args_list], [0, 2])
            library, checked = enrich_lecture_materials(self.db, [COURSE], [self.slot])
            self.assertEqual(fetch.call_count, 2)
        self.assertEqual(datetime.fromisoformat(checked), NOW)
        self.assertEqual(library[0]["lecture_number"], 6)
        self.assertEqual(self.slot["materials"]["bullets"], [])
        self.assertIn("Продуктовые решения", self.slot["materials"]["title"])
        self.assertEqual({unquote(urlsplit(x["url"]).path).split("/")[-1] for x in self.slot["materials"]["links"]},
                         {NEW, UNDATED})
        self.assertTrue(all(urlsplit(x["url"]).query == "" for x in self.slot["materials"]["links"]))
        self.assertEqual(len(next(x for x in library if x["lecture_number"] == 5)["bullets"]), 5)

    def test_missing_files_never_restored_and_undated_survivor_remains_identifiable(self):
        with patch("lectro.lecture_links._page", side_effect=[files_page([TXT, PDF, NEW, UNDATED]),
                                                              files_page([PDF, UNDATED]), files_page([])]):
            refresh_lecture_links(self.db, NOW)
            refresh_lecture_links(self.db, NOW + timedelta(hours=1))
            library, _ = enrich_lecture_materials(self.db, [COURSE], [self.slot])
            five = next(x for x in library if x["lecture_number"] == 5)
            self.assertTrue(five["bullets"])
            self.assertEqual([x["label"] for x in five["links"]], ["Презентация (PDF)"])
            self.assertEqual([x["label"] for x in self.slot["materials"]["links"]], ["Презентация (PDF)"])
            refresh_lecture_links(self.db, NOW + timedelta(hours=2))
            library, _ = enrich_lecture_materials(self.db, [COURSE], [self.slot])
            self.assertTrue(all(item["links"] == [] for item in library))
            self.assertIsNone(self.slot["materials"])

    def test_ambiguous_schedule_or_two_file_sets_on_one_day_stay_library_only(self):
        with patch("lectro.lecture_links._page", return_value=files_page([NEW])):
            refresh_lecture_links(self.db, NOW)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO lessons VALUES(?,?,?,?,1)", ("L7","2026-12-10T19:00:00Z",COURSE,"lecture"))
        library, _ = enrich_lecture_materials(self.db, [COURSE], [self.slot])
        self.assertIsNone(self.slot["materials"])
        self.assertEqual(library[0]["lecture_number"], 6)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DELETE FROM lessons WHERE lesson_key='L7'")
        with patch("lectro.lecture_links._page", return_value=files_page([NEW, NEW.replace("06.", "07.")])):
            refresh_lecture_links(self.db, NOW)
        library, _ = enrich_lecture_materials(self.db, [COURSE], [self.slot])
        self.assertIsNone(self.slot["materials"])
        self.assertEqual({e["lecture_number"] for e in library if e["date"] == "2026-12-10"}, {6, 7})

    def test_partial_or_failed_remote_snapshot_preserves_previous_files_and_check_time(self):
        initial, _ = enrich_lecture_materials(self.db, [COURSE], [])
        self.assertTrue(any(x["links"] for x in initial))
        with patch("lectro.lecture_links._page", return_value=files_page([NEW])):
            refresh_lecture_links(self.db, NOW)
        for result, error in [([files_page([TXT], 0, 2), files_page([], 1, 2)], ValueError),
                              ([files_page([TXT], 0, 2), OSError("offline")], OSError)]:
            with patch("lectro.lecture_links._page", side_effect=result), self.assertRaises(error):
                refresh_lecture_links(self.db, NOW + timedelta(days=1))
        library, checked = enrich_lecture_materials(self.db, [COURSE], [self.slot])
        self.assertTrue(library[0]["links"])
        self.assertEqual(datetime.fromisoformat(checked), NOW)
        self.assertEqual(enrich_lecture_materials(self.db, [], [self.slot])[0], [])
        self.assertIsNone(self.slot["materials"])
