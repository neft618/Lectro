"""Discover published lecture files and attach them only to unambiguous timetable slots."""

from __future__ import annotations

import json
import re
import time
import unicodedata
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timezone
from http.client import HTTPException
from pathlib import PurePosixPath
from urllib.parse import quote, unquote, urlencode, urlsplit
from urllib.request import Request, urlopen

from .database import connect_database
from .materials import VERIFIED_ON, library_for, materials_for
from .schedule import COURSE, MOSCOW


_DISK = "https://disk.360.yandex.ru/d/YbxVVxAZgybeAQ"
_FOLDER = f"/2 модуль/{COURSE}/Лекции"
_ENDPOINT = "https://cloud-api.yandex.net/v1/disk/public/resources"
_PAGE = 100
_MAX_FILES = 1000
_MAX_BYTES = 512 * 1024
_MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
_DATE = re.compile(r"\b(\d{1,2})\s+(" + "|".join(_MONTHS) + r")\s+(20\d{2})\b", re.I)
_NUMBER = re.compile(r"^\s*(\d{1,3})[.)]\s*")
_ROLE = re.compile(r"^(?:(?:запись|презентация|расшифровка)\s+лекции|занятие\s*\d*)\s*", re.I)
_SCHEMA = """CREATE TABLE IF NOT EXISTS lecture_link_snapshot (
             id INTEGER PRIMARY KEY CHECK(id=1), checked_at TEXT NOT NULL, payload TEXT NOT NULL)"""


def _page(offset, timeout):
    params = {"public_key": _DISK, "path": _FOLDER, "limit": _PAGE, "offset": offset,
              "fields": "type,path,_embedded.total,_embedded.offset,_embedded.items.type,"
                        "_embedded.items.name,_embedded.items.path"}
    request = Request(f"{_ENDPOINT}?{urlencode(params)}", headers={"Accept": "application/json", "User-Agent": "Lectro/1.0"})
    try:
        with urlopen(request, timeout=timeout) as response:
            data = response.read(_MAX_BYTES + 1)
    except HTTPException as error:
        raise OSError("Не удалось прочитать каталог Яндекс Диска") from error
    if len(data) > _MAX_BYTES:
        raise ValueError("Слишком большой ответ каталога")
    obj = json.loads(data)
    if (not isinstance(obj, dict) or obj.get("type") != "dir" or obj.get("path") != _FOLDER
            or not isinstance(obj.get("_embedded"), dict)):
        raise ValueError("Не удалось подтвердить папку лекций")
    return obj["_embedded"]


def _fetch_files():
    files = []
    seen = set()
    total = None
    offset = 0
    finish = time.monotonic() + 24
    while total is None or offset < total:
        seconds = finish - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("Не удалось прочитать все страницы каталога")
        page = _page(offset, min(8, seconds))
        count, items = page.get("total"), page.get("items")
        if (type(count) is not int or not 0 <= count <= _MAX_FILES or not isinstance(items, list)
                or page.get("offset") != offset or len(items) > _PAGE or offset + len(items) > count
                or (total is not None and count != total) or (offset < count and not items)):
            raise ValueError("Неполная или изменившаяся выгрузка каталога")
        total = count
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("Неизвестный формат файла")
            name, path = item.get("name"), item.get("path")
            if (item.get("type") not in ("file", "dir") or not isinstance(name, str) or not name
                    or "/" in name or name in (".", "..")
                    or path != f"{_FOLDER}/{name}" or path in seen):
                raise ValueError("Некорректный или повторяющийся путь в каталоге")
            seen.add(path)
            if item.get("type") == "file":
                files.append((name, path))
        offset += len(items)
    return files


def _record(files, previous):
    groups = defaultdict(list)
    for name, path in files:
        clean = unicodedata.normalize("NFC", PurePosixPath(name).stem).replace("_", " ")
        prefix = _NUMBER.match(clean)
        if not prefix:
            continue
        suffix = PurePosixPath(name).suffix.lower()
        if suffix in (".txt", ".pdf", ".docx", ".vtt", ".srt") and "расшифровк" in clean.casefold():
            rank, label = 0, f"Расшифровка ({suffix[1:].upper()})"
        elif suffix in (".pdf", ".ppt", ".pptx") and re.search(r"презентаци|занятие|слайды", clean, re.I):
            rank, label = 1, f"Презентация ({suffix[1:].upper()})"
        elif suffix in (".mp4", ".mkv", ".webm", ".mov", ".m4v") and "запись" in clean.casefold():
            rank, label = 2, f"Запись лекции ({suffix[1:].upper()})"
        else:
            continue
        title = _ROLE.sub("", clean[prefix.end():]).strip(" ._-–—")
        match = _DATE.search(title)
        day = None
        if match:
            day = date(int(match[3]), _MONTHS.index(match[2].lower()) + 1, int(match[1])).isoformat()
            title = title[:match.start()].strip(" ._-–—")
        groups[int(prefix[1])].append((rank, label, name, path, day, " ".join(title.split())))
    records = []
    for number, assets in groups.items():
        dates = {a[4] for a in assets if a[4]}
        if len(dates) > 1:
            continue
        assets.sort()
        title = next((a[5] for a in assets if a[4] and a[5]), "")
        links = []
        for _, label, name, path, _, _ in assets:
            if sum(a[1] == label for a in assets) > 1:
                label += f" · {name}"
            links.append({"label": label, "url": _DISK + quote(path)})
        heading = f"Лекция № {number}" + (f". {title}" if title else "")
        if dates:
            day = dates.pop()
        else:
            # A known undated PDF may remain after removal of all its dated siblings.
            # Require both its lecture number and a surviving previously verified file.
            old = previous.get(number)
            if not old or not {a["url"] for a in old["links"]}.intersection(a["url"] for a in links):
                continue
            day, heading = old["date"], old["title"]
        records.append({"lecture_number": number, "date": day, "title": heading, "links": links})
    return records


def refresh_lecture_links(db_path, now: datetime) -> int:
    """Replace the snapshot only after the entire directory was successfully read."""
    if now.utcoffset() is None:
        raise ValueError("Требуется время с часовым поясом")
    files = _fetch_files()
    checked = now.astimezone(timezone.utc).isoformat(timespec="microseconds")
    with closing(connect_database(db_path, timeout=10)) as db, db:
        db.execute(_SCHEMA)
        old = db.execute("SELECT payload FROM lecture_link_snapshot WHERE id=1").fetchone()
        previous = {e["lecture_number"]: e for e in json.loads(old[0])} if old else {}
        records = _record(files, previous)
        db.execute("""INSERT INTO lecture_link_snapshot VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET
                      checked_at=excluded.checked_at, payload=excluded.payload
                      WHERE excluded.checked_at>=lecture_link_snapshot.checked_at""",
                   (checked, json.dumps(records, ensure_ascii=False)))
    return len(records)


def _bundled_number(entry):
    for link in entry["links"]:
        name = PurePosixPath(unquote(urlsplit(link["url"]).path)).name
        match = _NUMBER.match(name)
        if match:
            return int(match[1])
    return None


def _instant(value):
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, MOSCOW)
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if isinstance(value, datetime) and value.utcoffset() is not None:
        return value.astimezone(MOSCOW)
    return None


def enrich_lecture_materials(db_path, courses: list[str], lessons: list[dict]) -> tuple[list[dict], str]:
    """Fill lesson materials in-place and return the library and last successful check (no network)."""
    curated = library_for(courses)
    with closing(connect_database(db_path, timeout=5)) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                         "AND name IN ('lecture_link_snapshot','lessons')")}
        row = None
        if "lecture_link_snapshot" in tables:
            row = db.execute("SELECT checked_at,payload FROM lecture_link_snapshot WHERE id=1").fetchone()
        scheduled = defaultdict(list)
        if "lessons" in tables and COURSE in courses:
            for key, start in db.execute("SELECT lesson_key,starts_at FROM lessons WHERE course=? AND kind='lecture' AND active=1",
                                         (COURSE,)):
                instant = _instant(start)
                scheduled[instant.date().isoformat()].append((key, instant))

    if row is None:
        for lesson in lessons:
            lesson["materials"] = materials_for(lesson)
            if lesson["materials"] and lesson.get("course") == COURSE:
                day = _instant(lesson["starts_at"]).date().isoformat()
                if COURSE not in courses or len(scheduled[day]) > 1:
                    lesson["materials"] = None
        return curated, VERIFIED_ON

    records = {(e["date"], e["lecture_number"]): e for e in json.loads(row[1])}
    by_day = defaultdict(list)
    library = []
    for entry in curated:
        if entry["course"] == COURSE:
            number = _bundled_number(entry)
            remote = records.pop((entry["date"], number), None)
            # Keep the verified notes themselves, but never resurrect removed links.
            entry["links"] = remote["links"] if remote else []
            entry["lecture_number"] = number
            by_day[entry["date"]].append(entry)
        library.append(entry)
    if COURSE in courses:
        for entry in records.values():
            material = {**entry, "course": COURSE, "bullets": [], "questions": []}
            by_day[entry["date"]].append(material)
            library.append(material)

    for lesson in lessons:
        if lesson.get("course") != COURSE:
            lesson["materials"] = materials_for(lesson)
            continue
        lesson["materials"] = None
        if lesson.get("kind") != "lecture" or COURSE not in courses:
            continue
        start = _instant(lesson.get("starts_at"))
        if start is None:
            continue
        day = start.date().isoformat()
        slots, entries = scheduled[day], by_day[day]
        if (len(slots) == 1 and len(entries) == 1 and start == slots[0][1]
                and (not lesson.get("key") or lesson["key"] == slots[0][0])):
            entry = entries[0]
            lesson["materials"] = {key: entry[key] for key in ("title", "links", "bullets", "questions")}
    return sorted(library, key=lambda e: e["date"], reverse=True), row[0]
