import csv
import html
import io
import unittest
from datetime import datetime, timedelta, timezone
from http.client import IncompleteRead
from unittest.mock import patch
from urllib.parse import urlencode

from lectro.schedule_links import conference_url
from lectro.schedule import COURSE, DEFAULT_SCHEDULE_URL, fetch_schedule, parse_schedule


NOW = datetime(2026, 12, 4, 17, tzinfo=timezone.utc)
WEEK = ["ПОНЕДЕЛЬНИК", "ВТОРНИК", "СРЕДА", "ЧЕТВЕРГ", "ПЯТНИЦА", "СУББОТА"]


def calendar(*rows):
    data = io.StringIO(newline="")
    csv.writer(data).writerows(rows)
    return data.getvalue()


def cell(kind, slot="19:40-21:00", topic=""):
    text = f"{COURSE}\nПреподаватель, {kind}\n{slot} ссылка"
    return text + (f"\n\nТема: {topic}" if topic else "")


class Response(io.BytesIO):
    headers = {}


class ScheduleTest(unittest.TestCase):
    def test_calendar_contains_past_and_future_and_separates_tracks(self):
        other = "Python для анализа данных\nПреподаватель, семинар 1 группа\n18:10-19:30 ссылка"
        rows = calendar(
            ["Декабрь 2026"], WEEK, ["", "1", "2", "3", "4", "5"],
            ["", other, "", other + "\n\n" + cell("лекция", topic="Создание микропродуктов"),
             cell("семинар 1 группа", topic="Telegram-боты")],
            WEEK, ["7", "8", "9", "10", "11", "12"],
            ["", "", cell("семинар 2 группа")],
        )
        lessons = parse_schedule(rows, NOW)
        self.assertEqual(2, sum(l.course == "Python для анализа данных" for l in lessons))
        lessons = [l for l in lessons if l.course == COURSE]
        self.assertEqual([(3, "lecture", None), (4, "seminar", 1), (9, "seminar", 2)],
                         [(l.starts_at.day, l.kind, l.group_id) for l in lessons])
        self.assertEqual(["Создание микропродуктов", "Telegram-боты", COURSE],
                         [l.title for l in lessons])
        self.assertTrue(all(l.starts_at.utcoffset() == timedelta(hours=3) for l in lessons))
        self.assertTrue(all(l.ends_at - l.starts_at == timedelta(minutes=80) for l in lessons))

    def test_transfer_requires_a_real_timed_destination(self):
        moved = cell("лекция") + "\nперенос на 21.11"
        rows = calendar(
            ["Ноябрь 2026"], WEEK, ["16", "17", "18", "19", "20", "21"],
            ["", "", "", "", "", cell("лекция", slot="18:10–19:30")],
            WEEK, ["23", "24", "25", "26 КОНФ'26", "27", "28"],
            ["", "", "", moved, cell("семинар 1 группа") + "\nперенос на 30.11",
             COURSE + "\nПреподаватель, защита проекта"],
        )
        lessons = parse_schedule(rows, NOW)
        self.assertEqual([(21, 18)], [(l.starts_at.day, l.starts_at.hour) for l in lessons])

    def test_key_ignores_row_number_topic_and_end_time_correction(self):
        original = calendar(["Декабрь 2026"], WEEK, ["", "1", "2", "3", "4", "5"],
                            ["", "", "", cell("лекция")])
        updated = calendar(["Примечание"], [], ["Декабрь 2026"], WEEK,
                           ["", "1", "2", "3", "4", "5"], [], ["", "", "",
                            cell("лекция", slot="19:40-21:10", topic="Добавленная тема")])
        self.assertEqual(parse_schedule(original, NOW)[0].key, parse_schedule(updated, NOW)[0].key)

    def test_shorter_math_meeting_name_keeps_previous_subscription_and_lesson_key(self):
        def parse(name):
            return parse_schedule(calendar(["Декабрь 2026"], WEEK, ["14", "15", "16", "17", "18", "19"],
                                           ["", "", "", "", "", f"{name}\n9:00-10:20 ссылка"]), NOW)[0]

        old = parse("Продлёнка: встреча по математике (опц.)")
        self.assertEqual(old, parse("Продленка: встреча по математике"))
        self.assertNotEqual(old.course, parse("Встреча по математике").course)

    def test_removing_first_of_two_slots_preserves_later_key(self):
        def read_slots(times):
            data = calendar(["Декабрь 2026"], WEEK, ["", "", "", "3"],
                            ["", "", "", cell("семинар 1 группа", slot=times)])
            return parse_schedule(data, NOW)

        first, later = read_slots("18:10-19:30\n19:40-21:00")
        remaining, = read_slots("19:40-21:00")
        self.assertEqual(later.key, remaining.key)
        self.assertNotEqual(first.key, remaining.key)

    def test_double_slot_and_new_group(self):
        rows = calendar(["Декабрь 2026"], WEEK, ["", "1", "2", "3", "4", "5"],
                        ["", "", "", cell("семинар 1 группа", slot="18:10-19:30\n19:40-21:00"),
                         cell("семинар 3 группа")])
        lessons = parse_schedule(rows, NOW)
        self.assertEqual(3, len({l.key for l in lessons}))
        self.assertEqual([1, 1, 3], [l.group_id for l in lessons])

    def test_named_group_ids_must_fit_the_database_and_exclude_the_common_setting(self):
        def parse_groups(label):
            source = calendar(["Декабрь 2026"], WEEK, ["", "", "", "3"],
                              ["", "", "", cell(f"семинар {label}")])
            return [lesson.group_id for lesson in parse_schedule(source, NOW)]

        largest = 2**63 - 1
        self.assertEqual(parse_groups(f"группы 1 и {largest}"), [1, largest])
        for label in ("0 группа", f"группы 1 и {largest + 1}"):
            with self.subTest(label=label), self.assertRaisesRegex(ValueError, "номер учебной группы"):
                parse_groups(label)

    def test_parallel_subjects_repeated_groups_and_common_activities(self):
        contents = (
            "Математика для анализа данных\nПётр Иванов, лекция 1 группа\n18:10-19:30 ссылка\n"
            "Олег Смирнов, лекция 2 группа\n19:40-21:00 ссылка\n\n"
            "Python для анализа данных\nОлег Смирнов, 2 группа\n18:10-19:30 ссылка\n\n"
            "Продлёнка: встреча по Python (опц.)\n18:10-19:30 ссылка"
        )
        rows = calendar(["Декабрь 2026"], WEEK, ["", "", "", "3"], ["", "", "", contents])
        lessons = parse_schedule(rows, NOW)
        self.assertEqual(4, len({l.key for l in lessons}))
        self.assertEqual([("Python для анализа данных", "class", 2),
                          ("Математика для анализа данных", "lecture", 1),
                          ("Продлёнка: встреча по Python (опц.)", "class", None),
                          ("Математика для анализа данных", "lecture", 2)],
                         [(l.course, l.kind, l.group_id) for l in lessons])

    def test_explicit_combined_groups_and_inline_cancellation(self):
        rows = calendar(["Декабрь 2026"], WEEK, ["", "", "", "3", "4"],
                        ["", "", "", cell("семинар 1 и 2 группы"),
                         cell("семинар 2 группа") + " — занятие отменено"])
        lessons = parse_schedule(rows, NOW)
        self.assertEqual([1, 2], [l.group_id for l in lessons])
        self.assertEqual([3, 3], [l.starts_at.day for l in lessons])

    def test_numbered_resit_before_parallel_classes_preserves_subjects_and_groups(self):
        # A separate assessment and five regular classes share a single calendar cell.
        subject = "Математика для анализа данных (1 модуль)"
        contents = (
            f"{subject}\n1-я пересдача\n9:30-12:30\n\n"
            "Программирование на Python (МагоЛего)\nПреподаватель, лекция\n13:00-14:20\n\n"
            "Преподаватель, 1 группа\n14:40-16:00\n\nПреподаватель, 2 группа\n16:20-17:40\n\n"
            "Управление продуктом\nПреподаватель, 2 группа\n14:40-16:00\n\n"
            "Преподаватель, 1 группа\n16:20-17:40"
        )

        def parse(value):
            return parse_schedule(calendar(["Январь 2027"], WEEK, ["18", "19", "20", "21", "22", "23"],
                                           ["", "", "", "", "", value]), NOW)

        exam, *lessons = parse(contents)
        self.assertEqual((subject, "class", None, "1-я пересдача"),
                         (exam.course, exam.kind, exam.group_id, exam.title))
        self.assertEqual("2027-01-23T09:30:00+03:00", exam.starts_at.isoformat())
        self.assertEqual(timedelta(hours=3), exam.ends_at - exam.starts_at)
        self.assertEqual(parse(contents.split("\n\n", 1)[1]), lessons)
        self.assertEqual([None, 1, 2, 2, 1], [lesson.group_id for lesson in lessons])
        with self.assertRaisesRegex(ValueError, "без названия предмета"):
            parse(contents.split("\n", 1)[1])

    def test_bad_sources_raise(self):
        cases = ["", '"незакрытая кавычка,', "<html>Войдите в аккаунт</html>",
                 calendar(["Декабрь 2026"], WEEK, ["", "", "", "2"], ["", "", "", cell("лекция")]),
                 calendar(["Декабрь 2026"], WEEK, ["", "", "", "3"], ["", "", "", cell("лекция", "TBD")])]
        for source in cases:
            with self.subTest(source=source), self.assertRaises(ValueError):
                parse_schedule(source, NOW)

    def test_per_slot_cancellation_does_not_remove_the_other_class(self):
        lesson = cell("семинар 1 группа", "18:10-19:30 — отменено\n19:40-21:00")
        cancelled = cell("лекция, отменена", "14:00-15:20")
        source = calendar(["Декабрь 2026"], WEEK, ["", "", "", "3", "4"],
                          ["", "", "", lesson, cancelled])
        parsed = parse_schedule(source, NOW)
        self.assertEqual([(3, 19, 40)], [(l.starts_at.day, l.starts_at.hour, l.starts_at.minute) for l in parsed])

    def test_fetch_decodes_utf8_and_rejects_an_error_page(self):
        data = calendar(["Декабрь 2026"], WEEK, ["", "", "", "3"], ["", "", "", cell("лекция")])
        with patch("lectro.schedule.urlopen", return_value=Response(data.encode("utf-8-sig"))):
            self.assertEqual("lecture", fetch_schedule("https://example.invalid/calendar.csv", NOW)[0].kind)
        with patch("lectro.schedule.urlopen", side_effect=IncompleteRead(b"part", 3)):
            with self.assertRaises(OSError):
                fetch_schedule(DEFAULT_SCHEDULE_URL, NOW)
        with patch("lectro.schedule.urlopen", return_value=Response(b"<html>Error</html>")):
            with self.assertRaises(ValueError):
                fetch_schedule(DEFAULT_SCHEDULE_URL, NOW)


class RoomLinkTests(unittest.TestCase):
    # Synthetic room IDs; no real connection details in fixtures or failure output.
    rooms = [f"https://my.mts-link.ru/j/0000/{n:04}" for n in range(1, 7)]

    def anchor(self, url, label="ссылка"):
        wrapper = "https://www.google.com/url?" + urlencode({"q": url, "sa": "D"})
        return f'<a href="{html.escape(wrapper, quote=True)}">{label}</a>'

    @staticmethod
    def grid(rows):
        cols = "".join(f'<th id="0C{c}"></th>' for c in range(6))
        body = "".join(f'<tr><th id="0R{r}"></th>{cells}</tr>' for r, cells in rows)
        return f'<table class="waffle grid-minimized"><thead><tr>{cols}</tr></thead><tbody>{body}</tbody></table>'

    def test_december_parallel_groups_match_independent_rooms_and_preserve_keys(self):
        parts = [
            ("Автоматизация маркетинга", "семинар 2 группа", "18:10-19:30"),
            ("", "семинар 1 группа", "19:40-21:00"),
            ("Python для анализа данных", "1 группа", "18:10-19:30"),
            (COURSE, "семинар 2 группа", "19:40-21:00"),
        ]
        plain, rich = [], []
        for i, (name, role, time) in enumerate(parts):
            lines = ([name] if name else []) + ["Преподаватель, " + role, time + " "]
            plain.append("\n".join(lines) + "ссылка")
            rich.append("<br>".join(lines) + self.anchor(self.rooms[i], "ссылка<br>"))
        data = calendar(["Декабрь 2026"], WEEK, ["7","8","9","10","11","12"],
                        ["", "", "\n\n".join(plain)])
        page = self.grid([(0, '<td colspan="3">Декабрь 2026</td>'),
                          (2, '<td rowspan="2"></td><td>8</td><td>9</td>'),
                          (3, '<td></td><td>' + "<br>".join(rich) + '</td>')])
        controls = parse_schedule(data, NOW)
        records = parse_schedule(data, NOW, link_html=page)
        self.assertEqual([x.key for x in controls], [x.key for x in records])
        self.assertEqual(4, len(records))
        for i, (name, _, time) in enumerate(parts):
            name = name or parts[0][0]
            match = next(x for x in records if x.course == name and x.starts_at.strftime("%H:%M") == time[:5])
            self.assertEqual(self.rooms[i], match.join_url)
            self.assertNotIn(match.join_url, repr(match))

    def test_double_slot_shared_anchor_missing_and_changed_urls(self):
        day = "3"
        source = cell("семинар 1 группа", "18:10-19:30\n19:40-21:00\n").replace("\n ссылка", "\nссылка")
        data = calendar(["Декабрь 2026"], WEEK, ["","","",day], ["","","",source])
        base = source.replace("\n","<br>")
        for room in [self.rooms[0], self.rooms[1], None]:
            value = base.replace("ссылка", self.anchor(room) if room else "ссылка")
            page = self.grid([(3,'<td colspan="3"></td><td>'+value+'</td>')])
            result = parse_schedule(data, NOW, link_html=page)
            self.assertEqual([room, room], [r.join_url for r in result])

    def test_conflicting_targets_and_external_domains_are_unavailable(self):
        text = cell("лекция", "19:40-21:00") + " ссылка"
        data = calendar(["Декабрь 2026"], WEEK, ["","","","3"], ["","","",text])
        for bad in [self.rooms[1], "https://example.invalid/not-a-meeting"]:
            first, _, _ = text.rpartition("ссылка ссылка")
            value = first.replace("\n","<br>") + self.anchor(self.rooms[0]) + " " + self.anchor(bad)
            page = self.grid([(3,'<td colspan="3"></td><td>'+value+'</td>')])
            self.assertIsNone(parse_schedule(data,NOW,link_html=page)[0].join_url)
        for url in ["http://my.mts-link.ru/j/0000/0001", "https://zoom.us.example.invalid/j/0000",
                    "https://user@my.mts-link.ru/j/0000/0001", "https://my.mts-link.ru/redirect"]:
            self.assertIsNone(conference_url(url))

    def test_changed_html_or_failed_room_transport_keeps_csv_attendance(self):
        day = cell("лекция")
        data = calendar(["Декабрь 2026"], WEEK, ["","","","3"], ["","","",day])
        updated = day.replace("19:40", "18:10").replace("\n", "<br>")
        page = self.grid([(3,'<td colspan="3"></td><td>'+updated+'</td>')])
        with self.assertRaises(ValueError):
            parse_schedule(data, NOW, link_html=page)
        for response in [Response(page.encode()), OSError("test"), Response(b"<html>not a sheet</html>")]:
            with patch("lectro.schedule.urlopen", side_effect=[Response(data.encode()), response]), self.assertLogs("lectro"):
                actual = fetch_schedule(DEFAULT_SCHEDULE_URL, NOW)
                self.assertEqual(parse_schedule(data,NOW), actual)
                self.assertIsNone(actual[0].join_url)
        with patch("lectro.schedule.urlopen", return_value=Response(b"not CSV")):
            with self.assertRaises(ValueError):
                fetch_schedule(DEFAULT_SCHEDULE_URL, NOW)



if __name__ == "__main__":
    unittest.main()
