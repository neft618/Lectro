import io
import json
import subprocess
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from lectro.quiz_extract import extract, fragments


LECTURE = """Выборку клиентов делят на экспериментальную и контрольную группы.
Случайное распределение помогает избежать систематических различий между ними.
Экспериментальной группе отправляют сообщение со скидкой, а контрольной оставляют прежние условия.
По завершении исследования сравнивают доли покупателей, совершивших заказ.
Если выросло только число открытий писем, это ещё не доказывает рост продаж.
Результат оценивают по заранее определённой метрике с учётом размера выборки."""


def archive(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as doc:
        for name, value in entries.items():
            doc.writestr(name, value)
    return buffer.getvalue()


class ExtractTests(unittest.TestCase):
    def test_text_formats_and_broken_inputs(self):
        for encoding in ("utf-8-sig", "utf-16", "cp1251", "cp866", "koi8-r"):
            with self.subTest(encoding=encoding):
                self.assertEqual(extract(LECTURE.encode(encoding), ".txt"), LECTURE)
        self.assertEqual(extract(LECTURE.encode(), ".md"), LECTURE)
        for raw, suffix in ((b"", ".txt"), (b"\x00\x01bad", ".txt"), (b"<html>Login</html>", ".txt"),
                            (b"PK\x03\x04broken", ".docx"), (b"not pdf", ".pdf"), (b"invalid", ".ipynb"),
                            (b"[]", ".ipynb"), (b" " * (3 * 1024 * 1024 + 1), ".md"), (b"data", ".mp4")):
            self.assertEqual(extract(raw, suffix), "")

    def test_captions_keep_spoken_words_only(self):
        body = "1\n00:00:00,000 --> 00:00:04,150\n<i>Добрый день.</i>\n"
        self.assertEqual(extract(body.encode(), ".srt"), "Добрый день.")
        vtt = ("WEBVTT\nKind: captions\nLanguage: ru\n\nNOTE details\nskip\n\n"
               "00:01.000 --> 00:05.000 align:start\n<v Иван Петров>Пример <00:02.321>вопроса.</v>\n")
        self.assertEqual(extract(vtt.encode(), ".vtt"), "Пример вопроса.")

    def test_notebook_only_returns_markdown_and_code_sources(self):
        notebook = {"cells": [
            {"cell_type": "markdown", "source": ["Итоги\n", "Анализ"], "attachments": {"image": "skip"}},
            {"cell_type": "code", "source": "print(1/0)", "outputs": [{"text": "skip"}]},
            {"cell_type": "raw", "source": "skip"}], "metadata": {"title": "skip"}}
        self.assertEqual(extract(json.dumps(notebook).encode(), ".ipynb"), "Итоги\nАнализ\nprint(1/0)")

    def test_office_runs_slides_and_auxiliary_files(self):
        docx = archive({"word/document.xml": '<w:document xmlns:w="urn:w"><w:p><w:r><w:t>При</w:t></w:r>'
                        '<w:r><w:t>мер</w:t></w:r></w:p><w:p><w:t>Задача</w:t></w:p></w:document>',
                        "word/comments.xml": "<p><t>skip</t></p>", "../word/document.xml": "skip"})
        self.assertEqual(extract(docx, ".docx"), "Пример\nЗадача")
        pptx = archive({f"ppt/slides/slide{i}.xml": f'<a:p xmlns:a="urn:a"><a:t>Слайд {i}</a:t></a:p>'
                        for i in [10, 2, 1]})
        self.assertEqual(extract(pptx, ".pptx").splitlines(), ["Слайд 1", "Слайд 2", "Слайд 10"])
        self.assertEqual(extract(pptx, ".docx"), "")

    def test_malformed_xml_dtd_and_zip_bomb_are_rejected(self):
        for payload in ("<p><t>unclosed", '<!DOCTYPE p [<!ENTITY x "skip">]><p><t>&x;</t></p>'):
            self.assertEqual(extract(archive({"word/document.xml": payload}), ".docx"), "")
        bomb = archive({"word/document.xml": "<p><t>" + "x" * 500_000 + "</t></p>"})
        with patch.object(zipfile.ZipFile, "open", side_effect=AssertionError("inflated zip bomb")):
            self.assertEqual(extract(bomb, ".docx"), "")

    @patch("lectro.quiz_extract._run")
    def test_pdf_prefers_text_layer_and_fails_closed(self, run):
        run.return_value = LECTURE.encode()
        self.assertEqual(extract(b"%PDF-1.6", ".pdf"), LECTURE)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][0], "pdftotext")
        run.side_effect = subprocess.TimeoutExpired("pdftotext", 7)
        self.assertEqual(extract(b"%PDF-1.6", ".pdf"), "")

    def test_scan_uses_at_most_six_pages_with_one_deadline(self):
        pages, deadlines = [], set()

        def fake(args, directory, deadline, data=b""):
            self.assertEqual(Path(directory, "lecture.pdf").read_bytes(), b"%PDF-1.6")
            deadlines.add(deadline)
            if args[0] == "pdftotext":
                return b"\x0c"
            if args[0] == "pdfinfo":
                return b"Pages: 101\n"
            if args[0] == "pdftoppm":
                pages.append(int(args[args.index("-f") + 1]))
                self.assertIn("-singlefile", args)
                return b"P5image"
            self.assertEqual(args[0], "tesseract")
            self.assertEqual(data, b"P5image")
            return f"Текст страницы {pages[-1]}".encode()

        with patch("lectro.quiz_extract._run", side_effect=fake):
            text = extract(b"%PDF-1.6", ".pdf")
        self.assertIn("Текст страницы 101", text)
        self.assertEqual(pages, [1, 21, 41, 61, 81, 101])
        self.assertEqual(len(deadlines), 1)

    def test_cleanup_repeated_sentences_contacts_speakers_and_credentials(self):
        lines = LECTURE.splitlines()
        text = (f"[00:00:01] Иван Петров: {lines[0]}\nСпикер 2: {lines[1]}\n"
                f"[00:00.500 --> 00:01.100] {lines[2]}\nАнна Соколова (00:04:30) {lines[3]}\n"
                "Имя Фамилия 19:30:45:\n"
                "Слайд 45\n[музыка]\n00:01:30.280 --> 00:01:39.620\n"
                "Почта ivan@example.org, телефон +7 (999) 123-45-67. Сайт https://example.net/post\n"
                "example.ru/doc @nickname\nOPENAI_API_KEY = 'skip'\n" + "\n".join(lines[:2] + lines[4:]))
        clean = " ".join(fragments(text))
        for item in lines:
            self.assertEqual(clean.count(item), 1)
        for unwanted in ("Иван", "Соколова", "Фамилия", "Спикер", "музыка", "Слайд",
                         "00:", "19:30", "@", "999", "example", "skip"):
            self.assertNotIn(unwanted, clean)

    def test_insufficient_and_repetitive_text(self):
        for text in ("", "Расписание", " ".join(["Повтор вопроса."] * 300), "один два три " * 200):
            self.assertEqual(fragments(text), [])

    def test_long_lectures_sample_the_beginning_middle_and_end(self):
        text = "\n".join(f"Раздел {i}. " + LECTURE.replace(".", f" ({i}).") for i in range(1, 301))
        chunks = fragments(text)
        self.assertEqual(len(chunks), 20)
        self.assertLessEqual(sum(map(len, chunks)), 20_000)
        self.assertTrue(all(0 < len(s) <= 1000 for s in chunks))
        self.assertIn("Раздел 1.", chunks[0])
        self.assertIn("(300).", chunks[-1])
        self.assertRegex(" ".join(chunks[8:12]), r"\(1[2-7][0-9]\)")
