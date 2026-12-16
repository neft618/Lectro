import json
import unittest
from datetime import datetime
from io import BytesIO
from xml.etree import ElementTree
from zipfile import ZipFile

from lectro.materials import DISK_ROOT, materials_for
from lectro.schedule import COURSE
from lectro.study_docx import study_docx
from lectro.study_sheet import study_sheet


def _selected(text, request):
    span = request["range"]
    first, last = span["startIndex"] - 1, span["endIndex"] - 1
    return text.encode("utf-16-le")[first * 2:last * 2].decode("utf-16-le")


class StudySheetTests(unittest.TestCase):
    def setUp(self):
        self.lesson = {"course": COURSE, "kind": "lecture", "title": COURSE,
                       "starts_at": "2026-12-03T16:40:00Z", "key": "private-key"}
        self.lesson["materials"] = materials_for(self.lesson)
        self.seminar = {"starts_at": datetime.fromisoformat("2026-12-09T16:40:00Z"), "group_id": 2}

    def test_real_notes_seminar_and_sources_match_in_all_formats(self):
        doc = study_sheet(self.lesson, self.seminar)
        self.assertIn("API и ИИ-интеграции", doc["title"])
        requests = doc["requests"]
        self.assertEqual(requests[0]["insertText"]["location"], {"index": 1})
        native = requests[0]["insertText"]["text"]
        data = self.lesson["materials"]
        for content in [doc["text"], doc["html"], native]:
            for line in (COURSE, "Лекция — 3 декабря 2026, 19:40 МСК",
                         "Следующий семинар, группа 2 — 9 декабря 2026, 19:40 МСК",
                         *data["bullets"], *data["questions"]):
                self.assertIn(line, content)
        self.assertIn("<ol>", doc["html"])
        self.assertEqual(doc["text"].count("☐"), 3)
        styles = [item["updateTextStyle"] for item in requests if "updateTextStyle" in item]
        links = [(_selected(native, s), s["textStyle"]["link"]["url"]) for s in styles if s["fields"] == "link"]
        self.assertEqual(links, [(item["label"], item["url"]) for item in data["links"]])
        for _, url in links:
            self.assertIn(url, doc["text"])
            self.assertIn(f'href="{url}"', doc["html"])
        self.assertNotIn("private-key", json.dumps(doc))

    def test_ranges_are_utf16_stable_nonoverlapping_and_exclude_section_breaks(self):
        self.lesson["title"] = "🧩 API\t\nинтеграции\u0000\ue000"
        self.lesson["materials"]["bullets"] = ["🚲 Первая\nстрока", "Вторая"]
        self.lesson["materials"]["questions"] = ["❓ Вопрос", "Зачем?"]
        requests = study_sheet(self.lesson, self.seminar)["requests"]
        text = requests[0]["insertText"]["text"]
        self.assertTrue(text.startswith("🧩 API интеграции\n"))
        self.assertFalse(text.endswith("\n"))
        ranges = [item["updateParagraphStyle"] for item in requests if "updateParagraphStyle" in item]
        self.assertEqual("\n".join(_selected(text, r) for r in ranges), text)
        self.assertEqual(ranges[0]["paragraphStyle"]["namedStyleType"], "TITLE")
        for r in ranges:
            if r["paragraphStyle"]["namedStyleType"] == "HEADING_1":
                self.assertNotIn("\n", _selected(text, r))
                self.assertTrue(r["paragraphStyle"]["keepWithNext"])
        for item in requests:
            if "updateTextStyle" in item:
                self.assertIn(_selected(text, item["updateTextStyle"]), text.splitlines())
        check, questions, notes = [req["createParagraphBullets"] for req in requests[-3:]]
        self.assertEqual(check["bulletPreset"], "BULLET_CHECKBOX")
        self.assertEqual(len(_selected(text, check).splitlines()), 3)
        self.assertEqual(questions["bulletPreset"], "NUMBERED_DECIMAL_ALPHA_ROMAN")
        self.assertEqual(_selected(text, questions), "❓ Вопрос\nЗачем?")
        self.assertEqual(notes["bulletPreset"], "BULLET_DISC_CIRCLE_SQUARE")
        self.assertEqual(_selected(text, notes), "🚲 Первая строка\nВторая")
        self.assertLess(notes["range"]["endIndex"], questions["range"]["startIndex"])
        self.assertLess(questions["range"]["endIndex"], check["range"]["startIndex"])

    def test_folder_is_explicit_and_unpublished_notes_are_editable_prompts(self):
        url = DISK_ROOT + "/2%20module/Python%20"
        lesson = {"course": "Python", "title": "Списки", "kind": "class", "group_id": 1,
                  "starts_at": "2026-12-31T23:10:00Z", "materials": None,
                  "materials_fallback": {"links": [{"label": "Папка курса", "url": url}]}}
        doc = study_sheet(lesson, None)
        self.assertIn("01.01.2027 02:10", doc["title"])
        self.assertIn("Занятие, группа 1 — 1 января 2027, 02:10 МСК", doc["text"])
        self.assertIn("нет следующего семинара", doc["text"])
        self.assertIn("Папки предмета", doc["text"])
        self.assertIn("Мои заметки", doc["text"])
        self.assertNotIn("Краткий конспект", doc["text"])
        self.assertIn(url, doc["text"])
        self.assertIn("Ссылок на материалы", study_sheet({**lesson, "materials_fallback": None}, None)["text"])
        with self.assertRaises(ValueError):
            study_sheet({**lesson, "starts_at": "2026-01-01T04:05:00"}, None)

    def test_private_data_html_and_unsafe_urls_never_become_links(self):
        lesson = dict(self.lesson, title='<script>"Test"</script> https://meeting.example/id',
                      join_url="https://meeting.example/id", user_id=9876543210)
        url = DISK_ROOT + "/safe.pdf"
        bad = ["javascript:alert(1)", "https://meeting.example/id", "data:text/html,test",
               DISK_ROOT + ".fake/file", DISK_ROOT + "/%2E%2E/id", url + "?key=secret", url + '" onclick="test']
        lesson["materials"] = {"links": [{"label": "Ignore", "url": u} for u in bad] +
                                 [{"label": "A <b> & B", "url": url}, {"label": "duplicate", "url": url}]}
        doc = study_sheet(lesson, self.seminar)
        self.assertNotIn("<script>", doc["html"])
        self.assertIn("&lt;script&gt;", doc["html"])
        self.assertIn("A &lt;b&gt; &amp; B", doc["html"])
        self.assertEqual(doc["html"].count("<a "), 1)
        for token in ("meeting.example", "9876543210", "Ignore", "duplicate", *bad):
            self.assertNotIn(token, json.dumps(doc))

    def test_editable_docx_matches_google_content_and_link_targets(self):
        lesson = dict(self.lesson, title="Запросы <API> & ошибки\uffff", join_url="https://meeting.example/id")
        raw = study_docx(lesson, self.seminar)
        self.assertEqual(raw, study_docx(lesson, self.seminar))
        with ZipFile(BytesIO(raw)) as archive:
            self.assertIsNone(archive.testzip())
            parts = {path: ElementTree.fromstring(archive.read(path)) for path in archive.namelist()}
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
              "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships"}
        word = parts["word/document.xml"]
        native = study_sheet(lesson, self.seminar)["requests"][0]["insertText"]["text"]
        self.assertEqual([t.text for t in word.findall(".//w:t", ns)], native.splitlines())
        rels = parts["word/_rels/document.xml.rels"]
        external = {r.get("Id"): r.get("Target") for r in rels if r.get("TargetMode") == "External"}
        self.assertEqual(list(external.values()), [link["url"] for link in lesson["materials"]["links"]])
        for link in word.findall(".//w:hyperlink", ns):
            self.assertIn(link.get("{" + ns["r"] + "}id"), external)
        self.assertEqual(len(word.findall(".//w:hyperlink", ns)), len(external))
        self.assertEqual(len(word.findall(".//w:numPr", ns)), 5 + 2 + 3)
