"""Published study materials and manually verified deadline snapshot."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo


_CATALOG = json.loads((Path(__file__).parent / "content" / "catalog.json").read_text(encoding="utf-8"))
VERIFIED_ON = _CATALOG["verified_on"]
_MOSCOW = ZoneInfo("Europe/Moscow")


def _materials(entry: dict) -> dict:
    return {
        "title": entry["title"],
        "bullets": list(entry["bullets"]),
        "questions": list(entry["questions"]),
        "links": [
            {"label": link["label"], "url": _CATALOG["disk_root"] + quote(link["path"])}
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
    for path in _CATALOG["course_paths"]:
        module, folder = path.strip("/").split("/", 1)
        name = folder.strip()
        if name in selected:
            folders.append({"course": name, "module": module, "url": _CATALOG["disk_root"] + quote(path)})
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
