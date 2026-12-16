"""Discover published course files and attach them only to unambiguous timetable slots."""

from __future__ import annotations

import json
import logging
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import PurePosixPath
from urllib.parse import unquote, urlencode, urlsplit
from urllib.request import Request, urlopen

from .database import connect_database
from .disk_catalog import _NUMBER, catalog_records, compatible_topic, source_folders
from .materials import DISK_ROOT, VERIFIED_ON, course_folders, library_for, materials_for
from .schedule import COURSE, MOSCOW


LOG = logging.getLogger("lectro")
_FOLDER = f"/2 модуль/{COURSE}/Лекции"
_ENDPOINT = "https://cloud-api.yandex.net/v1/disk/public/resources"
_PAGE = 100
_MAX_FILES = 1000
_MAX_BYTES = 512 * 1024
_SCHEMA = """CREATE TABLE IF NOT EXISTS lecture_link_snapshot (
             id INTEGER PRIMARY KEY CHECK(id=1), checked_at TEXT NOT NULL, payload TEXT NOT NULL)"""


def _page(offset, timeout, folder):
    params = {"public_key": DISK_ROOT, "path": folder, "limit": _PAGE, "offset": offset,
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
    if (not isinstance(obj, dict) or obj.get("type") != "dir" or obj.get("path") != folder
            or not isinstance(obj.get("_embedded"), dict)):
        raise ValueError("Не удалось подтвердить папку материалов")
    return obj["_embedded"]


def _fetch_files(folder, finish):
    files = []
    seen = set()
    total = None
    offset = 0
    while total is None or offset < total:
        seconds = finish - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("Не удалось прочитать все страницы каталога")
        page = _page(offset, min(8, seconds), folder)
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
                    or path != f"{folder}/{name}" or path in seen):
                raise ValueError("Некорректный или повторяющийся путь в каталоге")
            seen.add(path)
            if item.get("type") == "file":
                files.append((name, path))
        offset += len(items)
    return files


def _bundled_numbers(entry):
    numbers = set()
    for link in entry["links"]:
        name = PurePosixPath(unquote(urlsplit(link["url"]).path)).name
        match = _NUMBER.match(name.replace("_", " "))
        if not match:
            return None
        numbers.add((int(match[1]), int(match[2] or match[1])))
    return numbers.pop() if len(numbers) == 1 else None


def _shared_seminar(items):
    """A recording marked '02. 03.' covers both slots. Separate slides do not."""
    shared = None
    pair = set()
    singles = set()
    for entry in items:
        numbers = _bundled_numbers(entry)
        if not numbers:
            return None
        first, last = numbers
        if first == last:
            singles.add(first)
        elif last == first + 1 and shared is None:
            shared = entry
            pair = {first, last}
        else:
            return None
    return shared if singles <= pair else None


def _instant(value):
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, MOSCOW)
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if isinstance(value, datetime) and value.utcoffset() is not None:
        return value.astimezone(MOSCOW)
    return None


def _snapshot(db):
    row = db.execute("SELECT checked_at,payload FROM lecture_link_snapshot WHERE id=1").fetchone()
    if not row:
        return {}
    payload = json.loads(row[1])
    if isinstance(payload, list):
        # Before the multi-course importer this table contained no-code lectures only.
        records = [dict(e, course=COURSE, kind="lecture", group_id=None) for e in payload]
        return {_FOLDER: {"checked_at": row[0], "records": records}}
    return payload


def refresh_lecture_links(db_path, now: datetime) -> int:
    """Refresh each source independently without keeping SQLite open during network I/O."""
    if now.utcoffset() is None:
        raise ValueError("Требуется время с часовым поясом")
    checked = now.astimezone(timezone.utc).isoformat(timespec="microseconds")
    active = defaultdict(set)
    with closing(connect_database(db_path, timeout=10)) as db:
        db.execute(_SCHEMA)
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lessons'").fetchone():
            for course, kind in db.execute("SELECT DISTINCT course,kind FROM lessons WHERE active=1"):
                active[course].add(kind)
    if not active:
        active[COURSE].add("lecture")
    sources = dict(source_folders(active))
    if not sources:
        return 0
    fetched = {}
    failure = None
    deadline = time.monotonic() + 24
    # The existing hourly background job has one shared time budget across all folders.
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {folder: pool.submit(_fetch_files, folder, deadline) for folder in sources}
        for folder, future in futures.items():
            try:
                fetched[folder] = future.result()
            except (OSError, ValueError) as error:
                failure = error
                LOG.warning("Не удалось обновить папку %s (%s)", folder, type(error).__name__)
    if not fetched and failure:
        raise failure
    with closing(connect_database(db_path, timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        snapshot = _snapshot(db)
        for folder, files in fetched.items():
            previous = snapshot.get(folder, {})
            if previous.get("checked_at", "") > checked:
                continue
            records = catalog_records(sources[folder], folder, files, previous.get("records", []))
            snapshot[folder] = {"checked_at": checked, "records": records}
        db.execute("""INSERT INTO lecture_link_snapshot VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET
                      checked_at=excluded.checked_at, payload=excluded.payload""",
                   (max(s["checked_at"] for s in snapshot.values()), json.dumps(snapshot, ensure_ascii=False)))
    return sum(len(snapshot[folder]["records"]) for folder in fetched)


def _scheduled(db, courses):
    """Match against the entire active timetable, including other weeks and groups."""
    columns = {r[1] for r in db.execute("PRAGMA table_info(lessons)")}
    result = defaultdict(list)
    if not columns:
        return result
    group = "group_id" if "group_id" in columns else "NULL"
    title = "title" if "title" in columns else "NULL"
    for key, start, course, kind, gid, topic in db.execute(
            f"SELECT lesson_key,starts_at,course,kind,{group},{title} FROM lessons WHERE active=1"):
        if course in courses:
            instant = _instant(start)
            result[course, kind, gid, instant.date().isoformat()].append((key, instant, topic))
    return result


def _library(courses, groups, snapshot):
    curated = library_for(courses)
    remote = []
    for source in snapshot.values():
        for entry in source["records"]:
            course = entry["course"]
            if course not in courses:
                continue
            if groups is not None and entry["group_id"] not in (None, groups.get(course)):
                continue
            remote.append({**entry, "bullets": [], "questions": []})
    for entry in curated:
        numbers = _bundled_numbers(entry)
        number = numbers[0] if numbers else None
        entry.update(kind="lecture", group_id=None, lecture_number=number)
        if _FOLDER in snapshot:
            # Successful refreshes remove deleted files, but never the verified notes.
            entry["links"] = []
            match = next((e for e in remote if e["course"] == entry["course"] and e["kind"] == "lecture"
                          and e["date"] == entry["date"] and e["lecture_number"] == number), None)
            if match:
                entry["links"] = match["links"]
                remote.remove(match)
    return sorted(curated + remote, key=lambda e: e["date"], reverse=True)


def enrich_lecture_materials(db_path, courses: list[str], lessons: list[dict],
                             groups: dict[str, int] | None = None) -> tuple[list[dict], str]:
    """Fill lesson materials in-place and return the library and last successful check (no network)."""
    selected = set(courses)
    with closing(connect_database(db_path, timeout=5)) as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lecture_link_snapshot'").fetchone()
        snapshot = _snapshot(db) if exists else {}
        scheduled = _scheduled(db, selected)

    library = _library(selected, groups, snapshot)
    entries = defaultdict(list)
    for entry in library:
        entries[entry["course"], entry["kind"], entry["group_id"], entry["date"]].append(entry)
    matched = {}
    for identity, items in entries.items():
        slots = scheduled[identity]
        if (len(slots) == 2 and identity[1] == "seminar" and identity[2] is not None
                and slots[0][1] != slots[1][1] and slots[0][2] == slots[1][2]):
            shared = _shared_seminar(items)
            if shared and compatible_topic(identity[0], slots[0][2], shared):
                # The library still has no single lesson key for this recording.
                for key, start, _ in slots:
                    matched[identity, start] = key, shared
            continue
        if len(slots) != 1 or len(items) != 1:
            continue
        key, start, topic = slots[0]
        entry = items[0]
        if not compatible_topic(identity[0], topic, entry):
            continue
        if entry["bullets"] and not materials_for({**entry, "starts_at": start}):
            continue
        entry["lesson_key"] = key
        entry["starts_at"] = start.astimezone(timezone.utc).isoformat(timespec="microseconds")
        matched[identity, start] = key, entry

    folders = {course: [{"label": f"Папка предмета · {f['module']}", "url": f["url"]}
                        for f in course_folders([course])] for course in selected}
    for lesson in lessons:
        lesson["materials"] = None
        lesson.pop("materials_fallback", None)
        course = lesson.get("course")
        if course not in selected:
            continue
        start = _instant(lesson.get("starts_at"))
        if start is None:
            continue
        identity = (course, lesson.get("kind"), lesson.get("group_id"), start.date().isoformat())
        match = matched.get((identity, start))
        if match and (not lesson.get("key") or lesson["key"] == match[0]):
            lesson["materials"] = {k: match[1][k] for k in ("title", "links", "bullets", "questions")}
        elif not scheduled[identity] and not lesson.get("group_id") and _FOLDER not in snapshot:
            lesson["materials"] = materials_for(lesson)
        if not (lesson["materials"] or {}).get("links") and folders[course]:
            lesson["materials_fallback"] = {"title": "Папка предмета", "links": folders[course],
                                            "bullets": [], "questions": []}
    return library, min((s["checked_at"] for s in snapshot.values()), default=VERIFIED_ON)
