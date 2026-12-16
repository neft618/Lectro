"""Published study materials and manually verified deadline snapshot."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo


_CATALOG = json.loads((Path(__file__).parent / "content" / "catalog.json").read_text(encoding="utf-8"))
VERIFIED_ON = _CATALOG["verified_on"]
DISK_ROOT = _CATALOG["disk_root"]
# The public URLs must retain trailing spaces and decomposed characters from Disk.
COURSE_PATHS = {path: path.rsplit("/", 1)[1].strip() for path in _CATALOG["course_paths"]}
COURSE_PATHS["/2 модуль/Записи встреч"] = "Встреча с академическим руководителем"
# The timetable lists the first module resit separately. It has no new lecture files.
_RESIT = "Математика для анализа данных (1 модуль)"
_MOSCOW = ZoneInfo("Europe/Moscow")


def _materials(entry: dict) -> dict:
    return {
        "title": entry["title"],
        "bullets": list(entry["bullets"]),
        "questions": list(entry["questions"]),
        "links": [
            {"label": link["label"], "url": DISK_ROOT + quote(link["path"])}
            for link in entry["links"]
        ],
    }


def materials_for(lesson: dict) -> dict | None:
    """Return notes for the verified lecture slot. Other lessons have no attached notes."""
    if lesson.get("kind") != "lecture":
        return None
    start = lesson.get("starts_at")
    try:
        if isinstance(start, (int, float)):
            start = datetime.fromtimestamp(start, _MOSCOW)
        elif isinstance(start, str):
            start = datetime.fromisoformat(start.replace("Z", "+00:00"))
    except (ValueError, OverflowError, OSError):
        return None
    if not isinstance(start, datetime) or start.tzinfo is None:
        return None
    for entry in _CATALOG["lessons"]:
        if entry["course"] == lesson.get("course") and datetime.fromisoformat(entry["starts_at"]) == start:
            return _materials(entry)
    return None


def library_for(courses: list[str]) -> list[dict]:
    """Published notes for selected courses, newest first, independent of attendance."""
    selected = set(courses)
    return [
        {"course": entry["course"], "date": entry["starts_at"][:10], **_materials(entry)}
        for entry in sorted(_CATALOG["lessons"], key=lambda e: e["starts_at"], reverse=True)
        if entry["course"] in selected
    ]


def course_folders(courses: list[str]) -> list[dict]:
    selected = set(courses)
    folders = []
    for path, name in COURSE_PATHS.items():
        shared = path == "/1 модуль/Математика для анализа данных" and _RESIT in selected
        if shared and name not in selected:
            name = _RESIT
        if name in selected:
            folder = {"course": name, "module": path.split("/")[1], "url": DISK_ROOT + quote(path)}
            if shared and name != _RESIT:
                folder["aliases"] = [_RESIT]
            folders.append(folder)
    return folders


def deadlines_for(courses: list[str]) -> list[dict]:
    """Verified deadlines for selected courses, ordered by due time in Moscow."""
    selected = set(courses)
    return [
        {"title": row["title"], "course": row["course"], "due_at": row["due_at"],
         "source_url": f"{_CATALOG['deadlines_sheet']}&range={row['cell']}"}
        for row in sorted(_CATALOG["deadlines"], key=lambda r: r["due_at"])
        if row["course"] in selected
    ]
