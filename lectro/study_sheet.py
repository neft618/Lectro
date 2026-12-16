"""Build a Google Docs batch for an empty document and matching clipboard content."""

import re
from datetime import datetime
from html import escape
from urllib.parse import unquote

from .materials import DISK_ROOT
from .schedule import MOSCOW


_MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
_KINDS = {"lecture": "Лекция", "seminar": "Семинар", "class": "Занятие"}
_HEADINGS = {"TITLE": ("h1", 22), "SUBTITLE": ("p", 13), "HEADING_1": ("h2", 18)}
_BULLETS = {
    "notes": "BULLET_DISC_CIRCLE_SQUARE",
    "questions": "NUMBERED_DECIMAL_ALPHA_ROMAN",
    "checklist": "BULLET_CHECKBOX",
}


def _clean(text):
    # Docs strips these on insertion, invalidating any precomputed offsets. Each
    # source item must also remain a single paragraph, even in a list.
    text = re.sub(r"[\x00-\x1f\x7f\ud800-\uf8ff\ufffe\uffff]", " ", text or "")
    text = re.sub(r"(?:https?://|tg://|t\.me/)\S+", "", text, flags=re.I)
    return " ".join(text.split())


def _links(material):
    seen = set()
    for link in material.get("links", []):
        url = link.get("url")
        # Only the public course catalog can supply links. Never copy a meeting
        # URL, query string or arbitrary HTML from the timetable into the sheet.
        if not isinstance(url, str) or not url.startswith(DISK_ROOT + "/"):
            continue
        path = url[len(DISK_ROOT) + 1:]
        if (not re.fullmatch(r"(?:[\w./~-]|%[0-9a-fA-F]{2})+", path, re.ASCII)
                or any(p in (".", "..") for p in unquote(path).split("/")) or url in seen):
            continue
        seen.add(url)
        yield _clean(link.get("label")) or "Открыть материал", url


def _local_time(record):
    start = record["starts_at"]
    if isinstance(start, str):
        start = datetime.fromisoformat(start)
    if start.utcoffset() is None:
        raise ValueError("Для занятия требуется время с часовым поясом.")
    return start.astimezone(MOSCOW)


def _when(kind, record):
    start = _local_time(record)
    group = f", группа {record['group_id']}" if record.get("group_id") else ""
    return f"{kind}{group} — {start.day} {_MONTHS[start.month - 1]} {start:%Y}, {start:%H:%M} МСК"


def _units(text):
    return len(text.encode("utf-16-le")) // 2


def _pt(size):
    return {"magnitude": size, "unit": "PT"}


def sheet_content(lesson: dict, seminar: dict | None) -> tuple[str, list]:
    """Render a server-selected lesson, its materials and the group's next seminar."""
    data = lesson.get("materials") or {}
    course = _clean(lesson["course"])
    topic = _clean(lesson.get("title"))
    if not topic or topic == course:
        topic = _clean(data.get("title")).removeprefix("ИИ-конспект · ") or course or "Лист подготовки"
    title = f"Подготовка — {topic} — {_local_time(lesson):%d.%m.%Y %H:%M}"
    notes = [s for item in data.get("bullets", []) if (s := _clean(item))]
    questions = [s for item in data.get("questions", []) if (s := _clean(item))]
    links = list(_links(data))
    folders = [] if links else list(_links(lesson.get("materials_fallback") or {}))

    blocks = []

    def block(lines, role="NORMAL_TEXT", url=None):
        blocks.append((role, lines, url))

    block([topic], "TITLE")
    if course and topic != course:
        block([course], "SUBTITLE")
    block([_when(_KINDS.get(lesson["kind"], "Занятие"), lesson)])
    block([_when("Следующий семинар", seminar) if seminar else "В расписании пока нет следующего семинара."])
    if links or folders:
        block(["Материалы занятия" if links else "Папки предмета"], "HEADING_1")
        for label, url in links or folders:
            block([label], url=url)
    else:
        block(["Ссылок на материалы этого занятия пока нет."])

    block(["Краткий конспект" if notes else "Мои заметки"], "HEADING_1")
    block(notes or ["Главная мысль — …", "Пример из занятия — …"], "notes")
    block(["Самопроверка"], "HEADING_1")
    block(questions or ["Как объяснить тему своими словами?", "Где можно применить это на практике?"],
          "questions")
    block(["План подготовки"], "HEADING_1")
    block(["Повторить основные идеи" if notes else "Записать основные идеи и пример",
           "Ответить на вопросы без подсказок", "Записать, что нужно уточнить у преподавателя"],
          "checklist")
    return title, blocks


def study_sheet(lesson: dict, seminar: dict | None) -> dict:
    """Format the lesson for Google Docs and the clipboard."""
    title, blocks = sheet_content(lesson, seminar)
    paragraphs, plain, rich = [], [], []
    styles, lists = [], []
    index = 1

    for role, lines, url in blocks:
        text = "\n".join(lines)
        span = {"startIndex": index, "endIndex": index + _units(text)}
        index = span["endIndex"] + 1
        paragraphs.append(text)
        heading = role in _HEADINGS
        style = {"namedStyleType": role if heading else "NORMAL_TEXT",
                 "spaceBelow": _pt(4 if heading else 6), "keepWithNext": heading}
        if role == "HEADING_1":
            style["spaceAbove"] = _pt(10)
        styles.append({"updateParagraphStyle": {"range": span, "paragraphStyle": style,
                                                 "fields": ",".join(style)}})
        if heading:
            tag, size = _HEADINGS[role]
            styles.append({"updateTextStyle": {"range": span, "textStyle": {"fontSize": _pt(size)},
                                                "fields": "fontSize"}})
            rich.append(f'<{tag} style="font-size:{size}pt">{escape(text)}</{tag}>')
            plain.append(text)
        elif url:
            styles.append({"updateTextStyle": {"range": span, "textStyle": {"link": {"url": url}},
                                                "fields": "link"}})
            rich.append(f'<p><a href="{escape(url)}">{escape(text)}</a></p>')
            plain.append(f"{text} — {url}")
        elif role in _BULLETS:
            lists.append({"createParagraphBullets": {"range": span, "bulletPreset": _BULLETS[role]}})
            tag = "ol" if role == "questions" else "ul"
            items = "".join(f"<li>{escape(item)}</li>" for item in lines)
            if role == "checklist":
                rich.extend(f"<p>☐ {escape(item)}</p>" for item in lines)
            else:
                rich.append(f"<{tag}>{items}</{tag}>")
            for n, line in enumerate(lines, 1):
                mark = {"notes": "•", "checklist": "☐", "questions": f"{n}."}[role]
                plain.append(f"{mark} {line}")
        else:
            rich.append(f"<p>{escape(text)}</p>")
            plain.append(text)

    # No trailing newline: Docs already provides the last paragraph break.
    # Create lists last, from the end, because list conversion can change indexes.
    insert = {"insertText": {"location": {"index": 1}, "text": "\n".join(paragraphs)}}
    return {"title": title, "requests": [insert, *styles, *reversed(lists)],
            "html": "\n".join(rich), "text": "\n".join(plain)}
