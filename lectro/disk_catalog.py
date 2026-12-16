"""Known timetable directories on the public Disk and conservative filename matching."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from datetime import date
from pathlib import PurePosixPath
from urllib.parse import quote

from .materials import COURSE_PATHS, DISK_ROOT
from .schedule import _GROUP_LIST


_PYTHON = "Python для анализа данных"
_PROGRAMMING = "Программирование на Python"
_MENTOR = "Семинар наставника"
_MATH = "Математика для анализа данных"
_MEETING = "Встреча с академическим руководителем"
_TYPES = {"lecture": "Лекция", "seminar": "Семинар", "class": "Занятие"}
_MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
_DATE = re.compile(r"\b(\d{1,2})\s+(" + "|".join(_MONTHS) + r")\s+(20\d{2})\b", re.I)
_NUMBER = re.compile(r"^\s*(\d{1,3})[.)]\s*(?:(\d{1,3})[.)]\s*)?")
_ROLE = re.compile(r"^(?:(?:запись|презентация|расшифро[вф]ка)(?:\s+(?:общего\s+)?"
                   r"(?:лекции|семинара|занятия|встречи))?|занятие|лекция|семинары?|встреча|слайды)\b", re.I)


def source_folders(active):
    """Use a bounded list of verified paths, without recursively crawling the disk."""
    for root, course in COURSE_PATHS.items():
        kinds = active.get(course, set())
        if not kinds:
            continue
        if course in (_PYTHON, _MENTOR, _MEETING) or (course == _MATH and root.startswith("/2 модуль/")):
            # There is no separate Лекции folder for second-module mathematics.
            yield root, course
            continue
        if "lecture" in kinds and course != _PROGRAMMING:
            yield root + "/Лекции", course
        if "seminar" in kinds:
            seminars = root if course == _PROGRAMMING else root + "/Семинары"
            if course in (_MATH, _PROGRAMMING, "Маркетинговый анализ и исследования"):
                yield seminars, course
            for group in (1, 2):
                yield f"{seminars}/{group} группа", course


def _kind(course, folder, role, group):
    if course == _MENTOR:
        return "seminar"
    if course == _MEETING:
        return "class" if "встреч" in role else None
    if course == _PYTHON:
        if "семинар" not in role:
            return None
        return "class" if group is not None else "seminar"
    if folder.endswith("/Лекции"):
        return "lecture" if "семинар" not in role and group is None else None
    if course == _MATH and "/Семинары" not in folder:
        if "лекци" in role and group is None:
            return "lecture"
        if "семинар" not in role:
            return None
    return "seminar" if "лекци" not in role else None


def _asset(name, course, folder):
    file = PurePosixPath(name)
    text = unicodedata.normalize("NFC", file.stem).replace("_", " ")
    prefix = _NUMBER.match(text)
    if not prefix:
        return None
    text = re.sub(r"\.(?:txt|mp4)$", "", text[prefix.end():].strip(), flags=re.I)
    role = _ROLE.match(text)
    if not role:
        return None
    category = role[0].casefold()
    suffix = file.suffix.lower()
    if suffix in (".mp4", ".mkv", ".webm", ".mov", ".m4v"):
        # A few recordings on Disk are named «Расшифровка ... .mp4».
        rank, label = 2, "Запись"
    elif suffix in (".txt", ".pdf", ".docx", ".vtt", ".srt") and category.startswith("расшифро"):
        rank, label = 0, "Расшифровка"
    elif suffix in (".pdf", ".ppt", ".pptx") and not category.startswith("запись"):
        rank, label = 1, "Презентация"
    else:
        return None

    # Marketing has a Latin 'c' in 'cентября'. Dates occur before or after the topic.
    title = re.sub(r"\bcентября\b", "сентября", text[role.end():], flags=re.I)
    matches = list(_DATE.finditer(title))
    if len(matches) > 1:
        return None
    day = None
    if matches:
        match = matches[0]
        try:
            day = date(int(match[3]), _MONTHS.index(match[2].lower()) + 1, int(match[1])).isoformat()
        except ValueError:
            return None
        title = _DATE.sub(" ", title)
    # Read the folder and filename separately. In "2026_группа №2" the year
    # must not be interpreted as a group number. Conflicting labels stay unlinked.
    # One no-code transcript has the group glued to the topic ("презентации1 группа").
    title = re.sub(r"(?<=[^\W\d_])(?=\d+\s*(?:-?я\s+)?групп[ауы]\b)", " ", title, flags=re.I)
    groups = {int(g) for part in (title, folder.rsplit("/", 1)[-1])
              for a, b in _GROUP_LIST.findall(part) for g in re.findall(r"\d+", a or b)}
    if len(groups) > 1 or any(not 0 < g < 2**63 for g in groups):
        return None
    group = next(iter(groups), None)
    kind = _kind(course, folder, category, group)
    if not kind:
        return None
    if rank == 2:
        label += {"lecture": " лекции", "seminar": " семинара", "class": " занятия"}[kind]
    label += f" ({suffix[1:].upper()})"
    title = _GROUP_LIST.sub(" ", title)
    title = " ".join(title.split()).strip(" ._-–—")
    if category in ("лекция", "занятие", "семинар", "семинары") or category.endswith("семинара"):
        title = re.sub(r"^\d{1,2}\b[\s.—–-]*", "", title)
    number, last = int(prefix[1]), int(prefix[2] or prefix[1])
    return (kind, group, number, last), day, (rank, label, name, title)


def _topic(text):
    return tuple(re.findall(r"\w+", text.casefold()))


def _python_handouts(files):
    """Unnumbered or mismatched code, notes and slides remain available via the folder."""
    handouts = defaultdict(list)
    labels = {".ipynb": "Код", ".md": "Конспект", ".pdf": "Презентация"}
    for name, path in files:
        file = PurePosixPath(name)
        suffix = file.suffix.lower()
        text = unicodedata.normalize("NFC", file.stem).replace("_", " ")
        prefix = _NUMBER.match(text)
        if not prefix or prefix[2] or suffix not in labels:
            continue
        title = re.sub(r"^(?:код|ко[н]?спект)\.\s*|\s+конспект$", "", text[prefix.end():], flags=re.I)
        label = f"{labels[suffix]} ({suffix[1:].upper()})"
        handouts[int(prefix[1]), _topic(title)].append({"label": label, "url": DISK_ROOT + quote(path)})
    return handouts


def catalog_records(course, folder, files, previous):
    """Group only siblings from one source, type, group, number and confirmed date."""
    grouped = defaultdict(lambda: defaultdict(list))
    for name, path in files:
        parsed = _asset(name, course, folder)
        if parsed:
            identity, day, asset = parsed
            grouped[identity][day].append((*asset, DISK_ROOT + quote(path)))

    handouts = _python_handouts(files) if course == _PYTHON else {}
    records = []
    for (kind, group, number, last), dated in grouped.items():
        undated = dated.pop(None, [])
        previous_title = None
        if len(dated) == 1:
            next(iter(dated.values())).extend(undated)
        elif not dated:
            # Keep surviving handouts only if a dated sibling previously proved this identity.
            urls = {a[-1] for a in undated}
            matches = [e for e in previous if e["kind"] == kind and e["group_id"] == group
                       and e["lecture_number"] == number and any(a["url"] in urls for a in e["links"])]
            if len(matches) == 1:
                dated[matches[0]["date"]] = undated
                previous_title = matches[0]["title"]
            else:
                continue
        for day, assets in dated.items():
            assets.sort()
            links = []
            for _, label, name, _, url in assets:
                if sum(a[1] == label for a in assets) > 1:
                    label += f" · {name}"
                links.append({"label": label, "url": url})
            title = next((a[3] for a in assets if a[3] and not a[3].isdigit()), "")
            heading = f"{_TYPES[kind]} № {number}"
            if last != number:
                heading += f"–{last}"
            if group:
                heading += f" · {group} группа"
            if title:
                heading += f". {title}"
            if course == _MEETING:
                heading = course
            if handouts and title and last == number:
                links.extend(handouts.get((number, _topic(title)), []))
            records.append({"course": course, "kind": kind, "group_id": group, "lecture_number": number,
                            "date": day, "title": previous_title or heading, "links": links})
    return records


def compatible_topic(course, title, entry):
    # Some Python group filenames are shifted by one topic relative to the timetable.
    if course != _PYTHON or not title or title == course:
        return True
    topic = entry["title"].partition(". ")[2]
    return not topic or _topic(topic) == _topic(title)
