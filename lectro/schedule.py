"""Read the course timetable from the public Google Sheets calendar grid."""

from __future__ import annotations

import csv
import hashlib
import io
import logging
import re
from dataclasses import dataclass, field
from http.client import HTTPException
from datetime import date, datetime, time
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo
from typing import Iterator

from .schedule_links import normalized_lines, read_grid, rich_sheet_url


DEFAULT_SCHEDULE_URL = (
    "https://docs.google.com/spreadsheets/d/"
    "1KhC6MmvjmeRA1uV54ZYmF5cb1FIWmhtbE8oh7OuB5CY/export?format=csv&gid=0"
)
MOSCOW = ZoneInfo("Europe/Moscow")
COURSE = "Нейросети и no-code разработка цифровых продуктов"
_MONTHS = (
    "январь", "февраль", "март", "апрель", "май", "июнь", "июль",
    "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
)
_WEEKDAYS = (
    "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье",
)
_COURSE = re.compile(
    r"нейросети\s+и\s+no[\s\-‐‑–—]*code\s+разработк[аи]\s+цифровых\s+продуктов",
    re.IGNORECASE,
)
_INTERVAL = re.compile(r"(?<!\d)(\d{1,2}:\d{2})\s*[-‐‑–—]\s*(\d{1,2}:\d{2})(?!\d)")
_MOVED = re.compile(r"\b(?:перенос\s+на|перен[её]с[её]н[аоы]?\s+на|отмен(?:а|яется|яются|[её]н[аоы]?))\b", re.I)
_GROUP = re.compile(r"(?:\b(\d+)\s*(?:-?я\s+)?групп[аыу]|групп[аыу]\s*№?\s*(\d+))\b", re.I)
_NUMBER_LIST = r"\d+(?:\s*(?:и|[,/])\s*\d+)*"
_GROUP_LIST = re.compile(rf"\b({_NUMBER_LIST})\s*(?:-?я\s+)?групп[ауы]\b|\bгрупп[ауы]\s*№?\s*({_NUMBER_LIST})\b", re.I)
_ROLE_IN_LINE = re.compile(r",\s*(?:(?:общий|общая)\s+)?(?:лекция|семинар|консультация|защита|письменн\w*|экзамен|тест|\d+\s+групп\w*)\b", re.I)
_PERSON = re.compile(r"^[А-ЯЁ][а-яё-]+\s+[А-ЯЁ][а-яё-]+(?:\s*[,(/].*|\s+и\s+.*)?$")
_ROLE = re.compile(r"^(?:(?:общий|общая)\s+)?(?:лекция|семинар|консультация|экзамен)(?:\s+(?:общий|общая|\d+\s+группа|группа\s+\d+))?$", re.I)
_RESIT = re.compile(r"\d+\s*[-‐‑–—]\s*я\s+пересдача", re.I)
_TOPIC = re.compile(r"^тем(?:а|ы)(?: семинаров)?\s*:\s*(.+)", re.I)
_AUXILIARY = re.compile(r"^(?:ссылка\b|https?://|код доступа\b|идентификатор\b|дедлайн\b|тема\b|темы\b|\d)", re.I)
_MAX_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class Lesson:
    key: str
    title: str
    kind: str
    group_id: int | None
    starts_at: datetime
    ends_at: datetime
    course: str
    join_url: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class _Line:
    text: str
    targets: tuple[str | None, ...]


def _parse_time(value: str) -> time:
    hour, minute = value.split(":")
    return time(int(hour), int(minute))


def _course_name(value: str) -> str:
    name = " ".join(value.split())
    if _COURSE.fullmatch(name):
        return COURSE
    # Keep display names and per-course preferences stable across casing changes.
    name = name.casefold().capitalize()
    # The same optional session is also listed without the suffix in the updated sheet.
    if name == "Продленка: встреча по математике":
        return "Продлёнка: встреча по математике (опц.)"
    return re.sub(r"\bpython\b", "Python", name, flags=re.I)


def _metadata(line: str) -> bool:
    return bool(_PERSON.fullmatch(line) or _ROLE_IN_LINE.search(line) or _ROLE.fullmatch(line)
                or _GROUP.fullmatch(line) or _RESIT.fullmatch(line))


def _course_heading(line: str, following: str) -> bool:
    if _metadata(line) or _AUXILIARY.match(line) or _MOVED.match(line) or _INTERVAL.search(line):
        return False
    return bool(_metadata(following) or _INTERVAL.match(following))


def _course_blocks(lines: list[_Line]) -> Iterator[tuple[str, list[_Line]]]:
    """A new course has its own heading; within it, a new teacher/group can omit it."""
    course = None
    content = []
    for index, line in enumerate(lines):
        following = lines[index + 1].text if index + 1 < len(lines) else ""
        if _course_heading(line.text, following):
            if course:
                yield course, content
            course = _course_name(line.text)
            content = []
        else:
            if course is None and _INTERVAL.search(line.text) and "дедлайн" not in line.text.casefold():
                raise ValueError("Найдена пара без названия предмета")
            content.append(line)
    if course:
        yield course, content


def _teaching_blocks(lines: list[_Line]) -> Iterator[tuple[str, list[_Line]]]:
    metadata = ""
    content = []
    for line in lines:
        if _metadata(line.text):
            if content:
                yield metadata, content
            metadata, content = line.text.casefold(), []
        else:
            content.append(line)
    if content:
        yield metadata, content


def _room_by_interval(lines: list[_Line]) -> dict[int, str | None]:
    intervals = {}
    pending = []
    pos = 0
    while pos < len(lines):
        line = lines[pos]
        if _INTERVAL.match(line.text):
            # Two intervals on one physical line have ambiguous link scope.
            if len(_INTERVAL.findall(line.text)) != 1:
                pending = []
            elif "ссылка" in line.text.casefold():
                targets = set(line.targets)
                intervals[pos] = next(iter(targets)) if len(targets) == 1 else None
                pending = []
            else:
                pending.append(pos)
        elif line.text.casefold().rstrip(".") == "ссылка":
            targets = set()
            first = pos
            while pos < len(lines) and lines[pos].text.casefold().rstrip(".") == "ссылка":
                targets.update(lines[pos].targets or (None,))
                pos += 1
            url = next(iter(targets)) if len(targets) == 1 else None
            if pending:
                # A shared label on its own line follows one or two consecutive
                # bare intervals in the very same course and teaching group.
                for slot in pending:
                    intervals[slot] = url
            elif first - 1 in intervals and intervals[first - 1] != url:
                intervals[first - 1] = None
            pending = []
            continue
        else:
            pending = []
        pos += 1
    return intervals


def _slots(cell: str, day: date, targets: dict):
    raw_lines = [line.strip() for line in cell.splitlines() if line.strip()]
    lines = [_Line(text, targets.get(i, ())) for i, text in enumerate(raw_lines)]
    for course, lines_for_course in _course_blocks(lines):
        for metadata, chunk in _teaching_blocks(lines_for_course):
            content = [line.text for line in chunk]
            rooms = _room_by_interval(chunk)
            if _MOVED.search(metadata) or any(
                (_MOVED.search(line) or "дедлайн" in line.casefold())
                for line in content if not _TOPIC.match(line) and not _INTERVAL.match(line)
            ):
                continue
            groups = {int(num) for a, b in _GROUP_LIST.findall(metadata) for num in re.findall(r"\d+", a or b)}
            # Zero is the subscription setting for common classes. Named groups
            # must be positive and fit SQLite's signed INTEGER before import.
            if any(not 0 < group < 2**63 for group in groups):
                raise ValueError(f"Недопустимый номер учебной группы за {day}")
            if "групп" in metadata and not groups and "общ" not in metadata:
                raise ValueError(f"Неизвестный формат учебной группы за {day}")
            kind = "class"
            if "лекци" in metadata:
                kind = "lecture"
            elif "семинар" in metadata or course.casefold().startswith("семинар "):
                kind = "seminar"
            title = metadata if _RESIT.fullmatch(metadata) else course
            for line in content:
                topic = _TOPIC.match(line)
                if topic:
                    title = topic[1].strip()
                    break
            for pos, line in enumerate(content):
                # Interval lines begin with time. Ignore dates and times in topic prose.
                if not _INTERVAL.match(line) or _MOVED.search(line) or "дедлайн" in line.casefold():
                    continue
                for match in _INTERVAL.finditer(line):
                    start = datetime.combine(day, _parse_time(match[1]), MOSCOW)
                    end = datetime.combine(day, _parse_time(match[2]), MOSCOW)
                    if end <= start:
                        raise ValueError(f"Некорректный интервал времени за {day}")
                    for group in sorted(groups) or [None]:
                        yield start, end, course, kind, group, title, rooms.get(pos)


def parse_schedule(text: str, now: datetime, *, link_html: str | None = None) -> list[Lesson]:
    """Parse all dated lessons, including completed classes. Caller filters by time."""
    # The source declares explicit years. Never substitute today's date or drop
    # historic classes: their keys may already be referenced by attendance.
    try:
        rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"), newline=""), strict=True))
    except csv.Error as exc:
        raise ValueError("Повреждён CSV расписания") from exc
    rich = read_grid(link_html) if link_html is not None else {}
    linked_grid_slots = {coord for coord, cell in rich.items() if any(_INTERVAL.search(line) for line in cell.lines)}
    matched = set()
    visible_rows = {r for r, _ in rich}
    month = year = None
    weekdays = {}
    days = {}
    expect_dates = False
    slots = {}
    for row_no, row in enumerate(rows):
        cells = [cell.strip() for cell in row]
        if not any(cells):
            continue
        heading = re.fullmatch(r"([а-яё]+)\s+(\d{4})", cells[0].casefold())
        if heading and heading[1] in _MONTHS:
            month = _MONTHS.index(heading[1]) + 1
            year = int(heading[2])
            days = {}
            expect_dates = False
            continue
        if any(cell.casefold() in _WEEKDAYS for cell in cells):
            weekdays = {i: _WEEKDAYS.index(c.casefold()) for i, c in enumerate(cells) if c.casefold() in _WEEKDAYS}
            days = {}
            expect_dates = True
            continue
        if expect_dates:
            expect_dates = False
            if month is None or year is None:
                raise ValueError("В календаре отсутствует месяц и год")
            for column, weekday in weekdays.items():
                if column >= len(cells) or not cells[column]:
                    continue
                match = re.match(r"^(\d{1,2})\b", cells[column])
                if match is None:
                    raise ValueError("Не удалось прочитать строку с датами")
                day = date(year, month, int(match[1]))
                if day.weekday() != weekday:
                    raise ValueError(f"День недели не совпадает с датой {day}")
                days[column] = day
            continue
        for column, cell in enumerate(cells):
            if not _INTERVAL.search(cell):
                continue
            if column not in days:
                raise ValueError("Занятие найдено вне датированной колонки")
            targets = {}
            coord = (row_no, column)
            if coord in rich:
                if normalized_lines(cell) != rich[coord].lines:
                    raise ValueError("CSV и HTML расписания относятся к разным версиям")
                matched.add(coord)
                targets = rich[coord].targets
            elif row_no in visible_rows:
                raise ValueError("CSV и HTML расписания относятся к разным версиям")
            for start, end, course, kind, group, title, room in _slots(cell, days[column], targets):
                key = (start, course, group)
                value = (end, title, kind, room)
                if key in slots:
                    if slots[key][:3] != value[:3]:
                        raise ValueError(f"Две разные пары одного предмета и группы за {start}")
                    if slots[key][3] != room:
                        value = (end, title, kind, None)
                slots[key] = value

    if link_html is not None and (not matched or linked_grid_slots - matched):
        raise ValueError("Не удалось совместить CSV и HTML расписания")
    if not slots:
        raise ValueError("В календаре не найдены занятия с указанным временем")
    lessons = []
    # One attendance mark per actual slot. Removing an earlier double lesson
    # never moves its mark to the later slot. A rescheduled start is a new slot.
    for (start, course, group), (end, title, kind, room) in sorted(
        slots.items(), key=lambda item: (*item[0][:2], item[0][2] or 0)
    ):
        course_id = hashlib.sha256(course.casefold().encode("utf-8")).hexdigest()[:16]
        key = f"{course_id}:{start:%Y-%m-%dT%H:%M}:{group or 'all'}"
        lessons.append(Lesson(key, title, kind, group, start, end, course, room))
    return lessons


def _fetch_text(url: str, content_type: str) -> str:
    request = Request(url, headers={"Accept": content_type, "User-Agent": "Lectro/1.0"})
    try:
        with urlopen(request, timeout=20) as response:
            payload = response.read(_MAX_BYTES + 1)
            declared_size = response.headers.get("Content-Length")
            if declared_size is not None and len(payload) < int(declared_size):
                raise OSError("Получена неполная выгрузка расписания")
    except HTTPException as exc:
        raise OSError("Не удалось полностью получить CSV расписания") from exc
    if len(payload) > _MAX_BYTES:
        raise ValueError("Выгрузка расписания превышает допустимый размер")
    return payload.decode("utf-8-sig")


def fetch_schedule(url: str, now: datetime) -> list[Lesson]:
    """Publish the complete CSV schedule; omit rooms if its rich companion is unavailable."""
    csv_text = _fetch_text(url, "text/csv")
    base = parse_schedule(csv_text, now)
    html_url = rich_sheet_url(url)
    if html_url:
        try:
            return parse_schedule(csv_text, now, link_html=_fetch_text(html_url, "text/html"))
        except (ValueError, OSError) as exc:
            logging.getLogger("lectro").warning("Ссылки на конференции временно недоступны (%s)", type(exc).__name__)
    return base
