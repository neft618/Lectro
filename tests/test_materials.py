import unittest
from datetime import datetime
from urllib.parse import unquote, urlsplit

from lectro.materials import VERIFIED_ON, deadlines_for, library_for, materials_for


COURSE = "Нейросети и no-code разработка цифровых продуктов"


class MaterialsTests(unittest.TestCase):
    def test_imported_slot_matches_across_timezones_and_encodings(self):
        lesson = {"course": COURSE, "kind": "lecture"}
        start = datetime.fromisoformat("2026-12-03T19:40:00+03:00")
        for instant in [start, start.isoformat(), "2026-12-03T16:40:00Z", int(start.timestamp())]:
            with self.subTest(instant=instant):
                notes = materials_for({**lesson, "starts_at": instant})
                self.assertIn("API", notes["title"])
                self.assertEqual(len(notes["questions"]), 2)
                self.assertEqual(len(notes["bullets"]), 5)
        for other in ({"starts_at": "2026-12-03T19:40"}, {"starts_at": "bad date"},
                      {"course": "Python"}, {"kind": "seminar"}, {"starts_at": "2026-12-03T20:40:00+03:00"}):
            self.assertIsNone(materials_for({**lesson, "starts_at": start, **other}))

    def test_library_has_stable_file_links_and_handles_partial_material_sets(self):
        library = library_for([COURSE])
        self.assertEqual([x["date"] for x in library], ["2026-12-03", "2026-11-19"])
        for item, extensions in zip(library, [{"txt", "pdf"}, {"txt", "pdf", "mp4"}]):
            paths = [urlsplit(link["url"]) for link in item["links"]]
            self.assertEqual({url.path.rsplit(".", 1)[-1] for url in paths}, extensions)
            for url in paths:
                self.assertEqual((url.scheme, url.netloc, url.query), ("https", "disk.360.yandex.ru", ""))
                self.assertIn("/Лекции/", unquote(url.path))
        library[0]["bullets"].clear()
        self.assertTrue(library_for([COURSE])[0]["bullets"])
        self.assertEqual(library_for([]), [])

    def test_deadlines_filter_and_keep_two_tasks_in_one_sheet_cell(self):
        self.assertEqual(VERIFIED_ON, "2026-12-04")
        deadlines = deadlines_for([COURSE])
        self.assertEqual([d["due_at"] for d in deadlines],
                         ["2026-12-06T23:59:00+03:00"] + ["2026-12-16T23:59:00+03:00"] * 2)
        self.assertTrue(deadlines[0]["source_url"].endswith("gid=1610240192&range=G27"))
        self.assertNotEqual(deadlines[1]["title"], deadlines[2]["title"])
        self.assertTrue(all(d["course"] == COURSE for d in deadlines))
        self.assertEqual(deadlines_for([]), [])


if __name__ == "__main__":
    unittest.main()
