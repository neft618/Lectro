import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

from lectro.disk_catalog import catalog_records
from lectro.lecture_links import _FOLDER, _SCHEMA, enrich_lecture_materials, refresh_lecture_links
from lectro.materials import DISK_ROOT, course_folders
from lectro.schedule import COURSE, Lesson
from lectro.storage import Store


MATH = "Математика для анализа данных"
MATH1 = f"/1 модуль/{MATH}/Лекции"
MATH2 = f"/2 модуль/{MATH} "
PYTHON = "Python для анализа данных"
PROGRAMMING = "Программирование на Python"
AUTO = "Автоматизация маркетинга"
NOW = datetime(2026, 12, 14, 16, 40, tzinfo=timezone.utc)


def files(folder, *names):
    return [(name, f"{folder}/{name}") for name in names]


def slot(key, course, kind="lecture", group=None, title=None, start=NOW):
    return Lesson(key, title or course, kind, group, start, start + timedelta(minutes=80), course)


class DiskCatalogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "lectro.sqlite3"
        self.store = Store(self.db)
        self.addCleanup(self.store.close)

    def test_same_date_and_number_are_isolated_by_course_kind_and_folder(self):
        lessons = [slot("auto", AUTO), slot("math", MATH), slot("sem", MATH, "seminar", start=NOW.replace(hour=18))]
        self.store.replace_schedule(lessons, NOW)
        paths = {
            MATH1: ["07. Запись лекции_7 сентября 2026.mp4"],
            MATH2: ["07. Запись лекции_Матрицы_14 декабря 2026.mp4",
                    "07. Лекция 1_Матрицы.pdf",
                    "07. Расшифровка семинара_Матрицы_14 декабря 2026.txt",
                    "07. Презентация семинара_Матрицы_14 декабря 2026.pptx"],
            f"/2 модуль/{AUTO}/Лекции": ["07. Запись лекции_CRM_14 декабря 2026.txt.mp4",
                                          "07. Презентация лекции_CRM_14 декабря 2026.pptx"],
        }
        def fetch(folder, deadline):
            return files(folder, *paths.get(folder, []))

        with patch("lectro.lecture_links._fetch_files", side_effect=fetch):
            self.assertEqual(refresh_lecture_links(self.db, NOW), 4)
        rows = [vars(l).copy() for l in lessons]
        with patch("lectro.lecture_links.urlopen", side_effect=AssertionError("network on page load")):
            library, _ = enrich_lecture_materials(self.db, [MATH, AUTO], rows)
        self.assertEqual({e["lesson_key"] for e in library if "lesson_key" in e}, {"auto", "math", "sem"})
        self.assertEqual({e["lesson_key"]: datetime.fromisoformat(e["starts_at"])
                          for e in library if "lesson_key" in e},
                         {l.key: l.starts_at for l in lessons})
        self.assertEqual([len(l["materials"]["links"]) for l in rows], [2, 2, 2])
        self.assertTrue(all("CRM" in unquote(a["url"]) for a in rows[0]["materials"]["links"]))
        self.assertTrue(all("семинар" not in unquote(a["url"]) and MATH2 in unquote(a["url"])
                            for a in rows[1]["materials"]["links"]))
        self.assertTrue(all("семинар" in unquote(a["url"]) for a in rows[2]["materials"]["links"]))
        self.assertEqual(len(course_folders([MATH])), 2)

    def test_correct_group_or_common_only_and_no_guesses_on_double_slots(self):
        base = f"/2 модуль/{COURSE}/Семинары"
        lessons = [slot("first", COURSE, "seminar", 1), slot("second", COURSE, "seminar", 2),
                   slot("double", COURSE, "seminar", 2, start=NOW.replace(hour=18))]
        self.store.replace_schedule(lessons, NOW)
        def fetch(folder, deadline):
            if folder == base + "/1 группа":
                return files(folder, "01. Запись семинара_14 декабря 2026.mp4",
                             "01. Презентация семинара_2 группа_14 декабря 2026.pdf")
            return files(folder, "01. Расшифровка семинара_2 группа_14 декабря 2026.mp4")

        with patch("lectro.lecture_links._fetch_files", side_effect=fetch):
            refresh_lecture_links(self.db, NOW)
        for group in (0, 1, 2):
            rows = [vars(l).copy() for l in lessons]
            library, _ = enrich_lecture_materials(self.db, [COURSE], rows, {COURSE: group})
            self.assertTrue(all(e["group_id"] in (None, group) for e in library))
            self.assertEqual(len([e for e in library if e["kind"] == "seminar"]), int(group != 0))
            self.assertEqual(bool(rows[0]["materials"]), group == 1)
            if group == 1:
                self.assertEqual(len(rows[0]["materials"]["links"]), 1)
            for lesson in rows[1:]:
                self.assertIsNone(lesson["materials"])
                self.assertTrue(lesson["materials_fallback"]["links"][0]["label"].startswith("Папка предмета"))
            self.assertFalse(any(e.get("lesson_key") in ("second", "double") for e in library))

    def test_library_tracks_a_time_change_even_when_lesson_key_and_date_stay_the_same(self):
        lesson = slot("auto", AUTO)
        self.store.replace_schedule([lesson], NOW)
        folder = f"/2 модуль/{AUTO}/Лекции"
        with patch("lectro.lecture_links._fetch_files",
                   return_value=files(folder, "07. Запись лекции_CRM_14 декабря 2026.mp4")):
            refresh_lecture_links(self.db, NOW)
        before, _ = enrich_lecture_materials(self.db, [AUTO], [])
        moved = slot(lesson.key, AUTO, start=NOW + timedelta(hours=1))
        self.store.replace_schedule([moved], NOW + timedelta(minutes=5))
        rows = [vars(l).copy() for l in (lesson, moved)]
        after, _ = enrich_lecture_materials(self.db, [AUTO], rows)
        self.assertEqual(before[0]["lesson_key"], after[0]["lesson_key"])
        self.assertNotEqual(before[0]["starts_at"], after[0]["starts_at"])
        self.assertEqual(datetime.fromisoformat(after[0]["starts_at"]), moved.starts_at)
        self.assertIsNone(rows[0]["materials"])
        self.assertTrue(rows[1]["materials"]["links"])

    def test_group_variants_are_not_common_or_overridden_by_the_folder(self):
        for marker in ("группа 2", "группа №2", "2-я группа", "2 группа"):
            with self.subTest(marker=marker):
                name = f"01. Запись семинара_14 декабря 2026_{marker}_Матрицы.mp4"
                rows = catalog_records(MATH, MATH2, files(MATH2, name), [])
                self.assertEqual([(r["group_id"], r["title"]) for r in rows],
                                 [(2, "Семинар № 1 · 2 группа. Матрицы")])
                wrong = MATH1.removesuffix("/Лекции") + "/Семинары/1 группа"
                self.assertEqual(catalog_records(MATH, wrong, files(wrong, name), []), [])
        ambiguous = "02. Запись семинара_группы 1 и 2_14 декабря 2026.mp4"
        self.assertEqual(catalog_records(MATH, MATH2, files(MATH2, ambiguous), []), [])
        attached = "04. Расшифровка семинара_Презентации1 группа_27 ноября 2026.txt"
        row, = catalog_records(MATH, MATH2, files(MATH2, attached), [])
        self.assertEqual((row["group_id"], row["title"]), (1, "Семинар № 4 · 1 группа. Презентации"))

    def test_shared_recording_with_explicit_pair_number_appears_in_both_slots(self):
        lessons = [slot("a", PROGRAMMING, "seminar", 2),
                   slot("b", PROGRAMMING, "seminar", 2, start=NOW + timedelta(minutes=90)),
                   slot("other", PROGRAMMING, "seminar", 1)]
        self.store.replace_schedule(lessons, NOW)
        folder = f"/1 модуль/{PROGRAMMING} /2 группа"
        recording = "02. 03. Запись семинара_2 группа_14 декабря 2026.mp4"
        slides = ["02. Презентация семинара_2 группа_14 декабря 2026.pdf",
                  "03. Презентация семинара_2 группа_14 декабря 2026.pdf"]
        rows = [vars(l).copy() for l in lessons]
        for index, (names, share) in enumerate([
            ([recording], True), ([recording, *slides], True), (slides, False),
            ([recording.replace("03.", "04.")], False),
            ([recording, slides[0].replace("02.", "07.")], False),
        ]):
            with self.subTest(names=names):
                def fetch(path, deadline):
                    return files(path, *names) if path == folder else []

                with patch("lectro.lecture_links._fetch_files", side_effect=fetch):
                    refresh_lecture_links(self.db, NOW + timedelta(hours=index))
                library, _ = enrich_lecture_materials(self.db, [PROGRAMMING], rows, {PROGRAMMING: 2})
                self.assertTrue(all("lesson_key" not in e and "starts_at" not in e for e in library))
                for row in rows[:2]:
                    links = (row["materials"] or {}).get("links", [])
                    self.assertEqual([unquote(a["url"]).split("/")[-1] for a in links],
                                     [recording] if share else [])
                self.assertIsNone(rows[2]["materials"])

    def test_python_topics_repeated_number_and_undated_handouts(self):
        lessons = [slot("a", PYTHON, "class", 1, "Чистка данных"),
                   slot("b", PYTHON, "class", 1, "Другая тема", NOW + timedelta(days=1))]
        self.store.replace_schedule(lessons, NOW)
        folder = f"/2 модуль/{PYTHON}"
        assets = files(folder, "06. Расшифровка семинара_1 группа_Чистка данных_14 декабря 2026.txt",
                       "06. Расшифровка семинара_1 группа_Чистка данных_15 декабря 2026.txt",
                       "06. Код. Чистка_данных.ipynb", "06. Конспект. Чистка_данных.md",
                       "06. Чистка данных.pdf", "06. Код. Метрики.ipynb", "06. Данные.zip")
        with patch("lectro.lecture_links._fetch_files", return_value=assets):
            self.assertEqual(refresh_lecture_links(self.db, NOW), 2)
        rows = [vars(l).copy() for l in lessons]
        library, _ = enrich_lecture_materials(self.db, [PYTHON], rows, {PYTHON: 1})
        self.assertEqual([e["date"] for e in library], ["2026-12-15", "2026-12-14"])
        self.assertEqual({a["url"].split(".")[-1] for a in rows[0]["materials"]["links"]},
                         {"txt", "pdf", "ipynb", "md"})
        self.assertIsNone(rows[1]["materials"])
        self.assertNotIn("lesson_key", library[0])
        self.assertIn("materials_fallback", rows[1])

    def test_partial_refresh_preserves_legacy_files_without_resurrecting_deleted_links(self):
        self.store.replace_schedule([slot("math", MATH), slot("nocode", COURSE)], NOW)
        old = [{"lecture_number": 5, "title": "Лекция № 5", "date": "2026-12-03",
                "links": [{"label": "Презентация", "url": DISK_ROOT + "/05.pdf"}]}]
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(_SCHEMA)
            db.execute("INSERT INTO lecture_link_snapshot VALUES(1,?,?)", (NOW.isoformat(), json.dumps(old)))

        def fetch(folder, deadline):
            if folder == _FOLDER:
                raise OSError("offline")
            if folder == MATH2:
                return files(folder, "18. Запись лекции_SVD_14 декабря 2026.mp4")
            return []

        with patch("lectro.lecture_links._fetch_files", side_effect=fetch):
            self.assertEqual(refresh_lecture_links(self.db, NOW + timedelta(hours=1)), 1)
        library, checked = enrich_lecture_materials(self.db, [MATH, COURSE], [])
        self.assertEqual(datetime.fromisoformat(checked), NOW)
        self.assertEqual(library[0]["lesson_key"], "math")
        self.assertEqual(library[1]["links"], old[0]["links"])
        self.assertTrue(library[1]["questions"])
        with patch("lectro.lecture_links._fetch_files", return_value=[]):
            refresh_lecture_links(self.db, NOW + timedelta(hours=2))
        library, _ = enrich_lecture_materials(self.db, [MATH, COURSE], [])
        self.assertEqual(len(library), 2)
        self.assertTrue(all(e["questions"] and not e["links"] for e in library))

    def test_mixed_spelling_and_malformed_date_do_not_change_real_path(self):
        course = "Маркетинг в цифровой среде"
        folder = f"/1 модуль/{course}/Лекции"
        video = "04. Запись лекции_29 cентября 2026_Контекстный маркетинг.mp4"
        rows = catalog_records(course, folder, files(folder, video, "04. Расшифровка_29 сентября_2026.txt",
                                                     "04. Запись семинара_29 сентября 2026.mp4",
                                                     "05. Презентация лекции_31 сентября 2026.pdf"), [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "Лекция № 4. Контекстный маркетинг")
        self.assertEqual(rows[0]["date"], "2026-09-29")
        self.assertEqual(len(rows[0]["links"]), 2)
        self.assertTrue(unquote(rows[0]["links"][1]["url"]).endswith(video))

    def test_resit_gets_its_module_only_and_unrelated_elective_is_not_crossmatched(self):
        resit = MATH + " (1 модуль)"
        elective = "Программирование на Python (маголего)"
        courses = [MATH, resit, elective]
        rows = [vars(slot(str(i), c, "class")).copy() for i, c in enumerate(courses)]
        enrich_lecture_materials(self.db, courses, rows)
        self.assertEqual(len(course_folders(courses)), 2)
        self.assertEqual([f["module"] for f in course_folders(courses) if resit in f.get("aliases", [])],
                         ["1 модуль"])
        self.assertEqual(len(rows[0]["materials_fallback"]["links"]), 2)
        links = rows[1]["materials_fallback"]["links"]
        self.assertEqual(len(links), 1)
        self.assertEqual(unquote(links[0]["url"]), DISK_ROOT + "/1 модуль/" + MATH)
        self.assertNotIn("materials_fallback", rows[2])
