"""Refresh deadlines from the public calendar and serve the last good SQLite snapshot."""

from __future__ import annotations

import csv
import io
import json
import re
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPException
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from .database import connect_database
from .materials import deadlines_for


_SHEET = "https://docs.google.com/spreadsheets/d/1KhC6MmvjmeRA1uV54ZYmF5cb1FIWmhtbE8oh7OuB5CY"
_GID = "1610240192"
DEADLINES_URL = f"{_SHEET}/edit#gid={_GID}"
_CSV_URL = f"{_SHEET}/export?format=csv&gid={_GID}"
_BUNDLED_CHECKED_AT = "2026-12-04T19:48:39+03:00"
_LIMIT = 2 * 1024 * 1024
_MOSCOW = ZoneInfo("Europe/Moscow")
_KNOWN = ("Нейросети и no-code разработка цифровых продуктов", "Python для анализа данных",
          "Математика для анализа данных", "Автоматизация маркетинга")
_MONTHS = "январь февраль март апрель май июнь июль август сентябрь октябрь ноябрь декабрь".split()
_MONTH_NAMES = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
_MONTH_HEADER = re.compile(r"([а-яё]+)\s+(\d{4})")
_MARK = re.compile(r"^[^\w]*дедлайн\s*[:\-–—]?\s*", re.I)
_WHEN = re.compile(r"(\d{1,2})\s+([а-яё]+)(?:\s+(\d{4})(?:\s*г\.?)?)?[\s,.]+(?:в\s+)?(\d{1,2}):(\d{2})\b", re.I)
_NUMERIC_WHEN = re.compile(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?[\s,]+(?:в\s+)?(\d{1,2}):(\d{2})\b", re.I)
_CLASS_TIME = re.compile(r"\b\d{1,2}:\d{2}\s*[-–—]\s*\d{1,2}:\d{2}\b")
_HOMEWORK = re.compile(r"(\d+)\s*(?:домашнее задание|домашка)\b(.*)", re.I)


def _title(line: str) -> str:
    clean = re.sub(r"^[^\w]+", "", line.replace("\ufe0f", "").replace("\u20e3", "")).strip()
    numbered = _HOMEWORK.fullmatch(clean)
    if numbered:
        return f"Домашнее задание № {numbered[1]}{numbered[2]}"
    return clean[:1].upper() + clean[1:].lower() if clean.isupper() else clean


def _due_at(value, period, row_index):
    moment = _NUMERIC_WHEN.match(value)
    if moment:
        month = int(moment[2])
    else:
        moment = _WHEN.match(value)
        if not moment or moment[2].casefold() not in _MONTH_NAMES:
            raise ValueError(f"Не распознан срок задания в строке {row_index}")
        month = _MONTH_NAMES.index(moment[2].casefold()) + 1
    if moment[3]:
        year = int(moment[3])
    elif period and month == period[1]:
        year = period[0]
    else:
        raise ValueError(f"Не определён год дедлайна в строке {row_index}")
    return datetime(year, month, int(moment[1]), int(moment[4]), int(moment[5]), tzinfo=_MOSCOW)


def _check_unfinished(course, lines, row_index):
    # The same calendar also lists exams and class sessions, with no due date.
    # Keep rejecting truncated assignments so they cannot erase a good snapshot.
    if course and not (lines and (re.search(r"\bэкзамен\b", lines[0], re.I)
                                  or any(_CLASS_TIME.search(s) for s in lines[:2]))):
        raise ValueError(f"Для задания в строке {row_index} не указан срок")


def _parse(csv_text: str, courses: set[str]) -> list[dict]:
    names = {" ".join(c.split()).casefold(): c for c in courses}
    period = None
    records = []
    for row_index, row in enumerate(csv.reader(io.StringIO(csv_text), strict=True), 1):
        nonempty = [c.strip() for c in row if c.strip()]
        if len(nonempty) == 1:
            heading = _MONTH_HEADER.fullmatch(nonempty[0].casefold())
            if heading and heading[1] in _MONTHS:
                period = (int(heading[2]), _MONTHS.index(heading[1]) + 1)
                continue
        for column, cell in enumerate(row[:7]):
            course = None
            lines = []
            for raw in cell.splitlines():
                line = raw.strip()
                if not line:
                    continue
                label = names.get(" ".join(line.split()).casefold())
                if label:
                    _check_unfinished(course, lines, row_index)
                    course, lines = label, []
                    continue
                if course is None:
                    continue
                mark = _MARK.match(line)
                if mark is None:
                    lines.append(line)
                    continue
                due = _due_at(line[mark.end():], period, row_index)
                title = _title(lines[0]) if lines else ""
                if not title:
                    raise ValueError(f"Отсутствует название задания в строке {row_index}")
                records.append({"course": course, "title": title, "due_at": due.isoformat(),
                                "source_url": f"{DEADLINES_URL}&range={chr(65+column)}{row_index}"})
                course, lines = None, []
            _check_unfinished(course, lines, row_index)
    if not records:
        raise ValueError("В листе не найдено ни одного дедлайна с подтверждёнными предметом, датой и временем")
    return sorted(records, key=lambda x: (x["due_at"], x["course"], x["title"]))


def _fetch() -> str:
    request = Request(_CSV_URL, headers={"Accept": "text/csv", "User-Agent": "Lectro/1.0"})
    try:
        with urlopen(request, timeout=8) as response:
            raw = response.read(_LIMIT + 1)
            declared = response.headers.get("Content-Length")
            if declared is not None and len(raw) != int(declared):
                raise OSError("Получена неполная выгрузка дедлайнов")
    except HTTPException as error:
        raise OSError("Не удалось получить лист дедлайнов") from error
    if len(raw) > _LIMIT:
        raise ValueError("Выгрузка дедлайнов слишком велика")
    return raw.decode("utf-8-sig")


def refresh_deadlines(db_path, now: datetime) -> int:
    """Fetch before acquiring a write lock. Raise on failure and leave the last snapshot intact."""
    if now.utcoffset() is None:
        raise ValueError("Нужно время проверки с часовым поясом")
    text = _fetch()
    verified = now.astimezone(timezone.utc).isoformat(timespec="microseconds")
    with closing(connect_database(db_path, timeout=10)) as db:
        courses = set(_KNOWN)
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lessons'").fetchone():
            courses.update(n for n, in db.execute("SELECT DISTINCT course FROM lessons"))
        try:
            records = _parse(text, courses)
        except csv.Error as error:
            raise ValueError("Повреждена CSV-выгрузка дедлайнов") from error
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS deadline_snapshot (
                          id INTEGER PRIMARY KEY CHECK(id=1), verified_at TEXT NOT NULL, payload TEXT NOT NULL)""")
            db.execute("""INSERT INTO deadline_snapshot VALUES(1,?,?)
                          ON CONFLICT(id) DO UPDATE SET verified_at=excluded.verified_at, payload=excluded.payload
                          WHERE excluded.verified_at >= deadline_snapshot.verified_at""",
                       (verified, json.dumps(records, ensure_ascii=False)))
    return len(records)


def read_deadlines(db_path, courses: list[str]) -> tuple[list[dict], str]:
    """Serve the database snapshot, or the bundled verified deadlines before first refresh."""
    with closing(connect_database(db_path, timeout=5)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deadline_snapshot'").fetchone():
            row = db.execute("SELECT verified_at, payload FROM deadline_snapshot WHERE id=1").fetchone()
            if row:
                selected = set(courses)
                return [item for item in json.loads(row[1]) if item["course"] in selected], row[0]
    return deadlines_for(courses), _BUNDLED_CHECKED_AT
