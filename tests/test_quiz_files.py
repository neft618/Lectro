import hashlib
import io
import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, quote, urlsplit

from lectro import quiz_files
from lectro.materials import DISK_ROOT, library_for
from lectro.schedule import COURSE


NOTE = library_for([COURSE])[0]
DOCUMENT = "\n".join(NOTE["bullets"]).encode()
PATH = "/2 модуль/Предмет /Лекции/1. Тема.txt"
URL = DISK_ROOT + quote(PATH)
LINK = {"url": URL, "label": "Расшифровка (TXT)"}
FILE = "https://downloader.disk.yandex.ru/disk/example?inline=1"
CDN = "https://s10.storage.yandex.net/sample"


def response(data=b"", *, status=200, **headers):
    fp = io.BytesIO(data)
    fp.status = status
    fp.headers = headers
    return fp


def metadata(**overrides):
    fields = {"type": "file", "path": PATH, "file": FILE, "size": len(DOCUMENT),
              "sha256": hashlib.sha256(DOCUMENT).hexdigest()}
    return response(json.dumps(fields | overrides).encode())


class QuizFilesTests(unittest.TestCase):
    def setUp(self):
        self.open = self.enterContext(patch.object(quiz_files, "build_opener")).return_value.open
        self.open.side_effect = AssertionError("Unexpected network request")

    def test_only_canonical_disk_files_are_eligible_offline(self):
        for suffix in (".pdf", ".docx", ".pptx", ".txt", ".srt", ".VTT", ".md", ".ipynb"):
            self.assertTrue(quiz_files.eligible([{"url": URL[:-4] + suffix}]))
        for url in (None, "/tmp/test.txt", "https://example.net/test.pdf", URL + "?file=test.txt",
                    URL + "#test.pdf", DISK_ROOT + "other/a.pdf", DISK_ROOT + "/../test.txt",
                    DISK_ROOT + "/%2E%2E/test.txt", DISK_ROOT + "/%252Ftest.txt", URL + ".mp4",
                    DISK_ROOT + "/bad%FF.txt", DISK_ROOT + "/bad%00.txt", DISK_ROOT + "/a//test.txt"):
            with self.subTest(url=url):
                links = [None, {"url": url}]
                self.assertFalse(quiz_files.eligible(links))
                self.assertEqual(quiz_files.read(links), ("", []))
        self.open.assert_not_called()

    def test_exact_metadata_path_checked_redirect_and_extracted_text(self):
        self.open.side_effect = [
            metadata(), response(status=302, Location=CDN),
            response(DOCUMENT, **{"Content-Length": str(len(DOCUMENT))}),
        ]
        label, fragments = quiz_files.read([{"url": URL + ".pdf"}, LINK])
        self.assertEqual(label, "Расшифровка")
        self.assertIn("Вебхук", " ".join(fragments))
        meta, file, cdn = [call.args[0] for call in self.open.call_args_list]
        self.assertEqual(meta.full_url.split("?")[0], "https://cloud-api.yandex.net/v1/disk/public/resources")
        fields = parse_qs(urlsplit(meta.full_url).query)
        self.assertEqual((fields["public_key"], fields["path"]), ([DISK_ROOT], [PATH]))
        self.assertEqual((file.full_url, cdn.full_url), (FILE, CDN))
        self.assertTrue(all(0 < call.kwargs["timeout"] <= 8 for call in self.open.call_args_list))

    def test_metadata_must_match_before_download(self):
        for fields in ({"type": "dir"}, {"path": "/elsewhere.txt"}, {"size": True}, {"size": 0},
                       {"size": 32 * 1024 * 1024 + 1}, {"sha256": None}, {"file": None},
                       {"file": "https://unrelated.example/file"}):
            with self.subTest(fields=fields):
                self.open.side_effect = [metadata(**fields)]
                self.assertEqual(quiz_files.read([LINK]), ("", []))

    def test_redirects_stay_on_secure_approved_hosts(self):
        for location in ("http://downloader.disk.yandex.ru/foo", "https://untrusted.invalid",
                         "https://downloader.disk.yandex.ru.evil.invalid/a", "https://127.0.0.1/private",
                         "https://x.storage.yandex.net:8000/test", "https://guest@s1.storage.yandex.net/foo"):
            with self.subTest(location=location):
                self.open.side_effect = [metadata(), response(status=302, Location=location)]
                self.assertEqual(quiz_files.read([LINK]), ("", []))
        self.open.side_effect = [metadata()] + [response(status=307, Location=CDN) for _ in range(4)]
        self.assertEqual(quiz_files.read([LINK]), ("", []))
        self.open.side_effect = [response(status=302, Location=CDN)]
        self.assertEqual(quiz_files.read([LINK]), ("", []))

    @patch("lectro.quiz_files.extract", side_effect=AssertionError("Unverified file"))
    def test_size_and_digest_checked_before_parsing(self, extract):
        for bad in (response(DOCUMENT, **{"Content-Length": "abc"}), response(DOCUMENT[:-1]),
                    response(DOCUMENT + b"!"), response(b"?" * len(DOCUMENT)),
                    response(DOCUMENT, status=206), response(DOCUMENT, **{"Content-Encoding": "gzip"})):
            self.open.side_effect = [metadata(), bad]
            self.assertEqual(quiz_files.read([LINK]), ("", []))
        extract.assert_not_called()

    def test_falls_back_to_notes_if_transcript_is_unavailable_without_retrying_duplicates(self):
        notes = PATH[:-4] + ".md"
        self.open.side_effect = [TimeoutError(), metadata(path=notes), response(DOCUMENT)]
        label, fragments = quiz_files.read([LINK, LINK, {"url": DISK_ROOT + quote(notes)}])
        self.assertEqual(label, "Конспект")
        self.assertTrue(fragments)

    def test_insufficient_content_and_bad_metadata_are_not_returned(self):
        short = b"too short"
        self.open.side_effect = [metadata(sha256=hashlib.sha256(short).hexdigest(), size=len(short)),
                                 response(short)]
        self.assertEqual(quiz_files.read([LINK]), ("", []))
        for data in (b"{", b"[]", b"x" * 65537):
            self.open.side_effect = [response(data)]
            self.assertEqual(quiz_files.read([LINK]), ("", []))
