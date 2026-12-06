import csv
import io
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

from lectro.deadlines import read_deadlines, refresh_deadlines


NOW = datetime(2026, 12, 4, 17, tzinfo=timezone.utc)
PYTHON = "Python для анализа данных"
MATH = "Математика для анализа данных"
AI = "Нейросети и no-code разработка цифровых продуктов"


def grid(*entries):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Декабрь 2026"])
    writer.writerow(["Понедельник", "Вторник", "Среда", "Четверг", "Пятница"])
    writer.writerow(["7", "8", "9", "10", "11"])
    writer.writerow(["", "", "", "", "\n\n".join(entries)])
    return buf.getvalue()


class DeadlineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "lectro.sqlite3"

    @patch("lectro.deadlines._fetch")
    def test_multiple_entries_in_one_cell_with_verifiable_time_and_source(self, fetch):
        fetch.return_value = grid(
            f"{PYTHON}\n📎ПРОЕКТ\n👁️ Дедлайн: 11 декабря, 23:59",
            f"{MATH}\n8️⃣домашнее задание\nИнструкция\n👁️Дедлайн: 11 декабря, 18:00",
            f"{MATH}\nЛабораторная работа 2\nДедлайн: 13 декабря, 15:05",
            "Неизвестный предмет\nПроект\nДедлайн: 11 декабря, 22:00",
        )
        self.assertEqual(refresh_deadlines(self.db, NOW), 3)
        deadlines, verified = read_deadlines(self.db, [MATH])
        self.assertEqual(datetime.fromisoformat(verified), NOW)
        self.assertEqual([x["title"] for x in deadlines], ["Домашнее задание № 8", "Лабораторная работа 2"])
        self.assertEqual([x["due_at"] for x in deadlines],
                         ["2026-12-11T18:00:00+03:00", "2026-12-13T15:05:00+03:00"])
        self.assertTrue(all(x["source_url"].endswith("gid=1610240192&range=E4") for x in deadlines))
        self.assertEqual(read_deadlines(self.db, [PYTHON])[0][0]["title"], "Проект")
        fetch.assert_called_once()

    @patch("lectro.deadlines._fetch")
    def test_outage_and_bad_time_leave_previous_snapshot_in_place(self, fetch):
        bundled, verified = read_deadlines(self.db, [AI])
        self.assertIn("Командный MVP", bundled[0]["title"])
        self.assertTrue(datetime.fromisoformat(verified).utcoffset())
        fetch.assert_not_called()
        fetch.return_value = grid(f"{AI}\nДомашнее задание\nДедлайн: 6 декабря, 22:30")
        refresh_deadlines(self.db, NOW)
        saved = read_deadlines(self.db, [AI])
        fetch.side_effect = URLError("unavailable")
        with self.assertRaises(OSError):
            refresh_deadlines(self.db, NOW)
        self.assertEqual(read_deadlines(self.db, [AI]), saved)
        fetch.side_effect = None
        fetch.return_value = grid(f"{AI}\nДомашнее задание\nДедлайн: 6 декабря")
        with self.assertRaises(ValueError):
            refresh_deadlines(self.db, NOW)
        self.assertEqual(read_deadlines(self.db, [AI]), saved)

    @patch("lectro.deadlines._fetch")
    def test_discovers_courses_from_timetable_and_late_refresh_cannot_overwrite(self, fetch):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE lessons(course TEXT)")
            db.execute("INSERT INTO lessons VALUES ('Новый предмет')")
        fetch.return_value = grid("Новый предмет\nВыбор темы\nДедлайн: 7 декабря. 10:00")
        refresh_deadlines(self.db, NOW)
        fetch.return_value = grid("Новый предмет\nВыбор темы\nДедлайн: 9 декабря. 10:00")
        refresh_deadlines(self.db, NOW.replace(hour=16))
        self.assertEqual(read_deadlines(self.db, ["Новый предмет"])[0][0]["due_at"], "2026-12-07T10:00:00+03:00")


if __name__ == "__main__":
    unittest.main()
