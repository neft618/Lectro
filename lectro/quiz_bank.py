"""Published quizzes are bound to the exact lecture file in the current catalog."""

from datetime import date
from functools import lru_cache
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import stat
from threading import Lock

from . import quiz_provider

LEVELS = ("basic", "medium", "hard")
LENGTHS = (5, 10, 15)
_LIVE_LOCK = Lock()
_MAX_BANK_BYTES = 32 * 1024 * 1024


def asset(url):
    return hashlib.sha256(url.encode()).hexdigest()


def source_id(entry):
    identity = [entry[k] for k in ("course", "date", "lecture_number", "asset", "bullets")]
    return "b" + asset(json.dumps(identity, ensure_ascii=False))[:32]


def missing_reviews(entry):
    """A full-length test must still leave a fresh question for each missed topic."""
    missing = set()
    for questions in entry["levels"].values():
        used = {quiz_provider._question_key(q["text"]) for q in questions}
        available = {q["source_index"] for q in all_questions(entry)
                     if quiz_provider._question_key(q["text"]) not in used}
        missing.update({q["source_index"] for q in questions} - available)
    return sorted(missing)


def all_questions(entry):
    for group in entry["levels"].values():
        yield from group
    yield from entry.get("review", [])


def validate(entry):
    if set(entry["levels"]) != set(LEVELS) or not entry["bullets"]:
        raise ValueError("Incomplete lecture")
    for group in entry["levels"].values():
        quiz_provider.validate_questions(group, entry["bullets"], max(LENGTHS))
    if entry.get("review"):
        quiz_provider.validate_questions(entry["review"], entry["bullets"], len(entry["review"]))
    topics = {}
    for question in all_questions(entry):
        key = quiz_provider._question_key(question["text"])
        if topics.setdefault(key, question["source_index"]) != question["source_index"]:
            raise ValueError("A question cannot stand for two different topics")
    if missing_reviews(entry):
        raise ValueError("Missing review questions")


def _index(rows, previous=None):
    """Validate a full publication before replacing either index."""
    if not isinstance(rows, list):
        raise ValueError("Invalid quiz catalog")
    old = previous[0] if previous else {}
    entries, files = {}, {}
    for entry in rows:
        if (not isinstance(entry, dict)
                or not all(isinstance(entry.get(k), str) and entry[k].strip()
                           and not re.search(r"[\x00-\x1f\ud800-\udfff]", entry[k])
                           for k in ("course", "date", "title", "label", "asset"))
                or not re.fullmatch(r"[a-f0-9]{64}", entry["asset"])
                or date.fromisoformat(entry["date"]).isoformat() != entry["date"]
                or type(entry.get("lecture_number")) is not int
                or not isinstance(entry.get("bullets"), list)
                or not all(isinstance(line, str) and line.strip() for line in entry["bullets"])
                or not isinstance(entry.get("levels"), dict)
                or not isinstance(entry.get("review", []), list)):
            raise ValueError("Invalid lecture metadata")
        source = source_id(entry)
        key = entry["course"], entry["asset"]
        if source in entries or key in files:
            raise ValueError("Ambiguous quiz source")
        if source in old:
            # source_id does not include questions, answers or display metadata.
            if old[source] != entry:
                raise ValueError("Cannot replace a published quiz")
            entry = old[source]
        else:
            validate(entry)
        entries[source] = entry
        files[key] = source
    if not old.keys() <= entries.keys():
        raise ValueError("Missing previously published quizzes")
    return entries, files


@lru_cache(maxsize=2)
def _load(path):
    return _index(json.loads(Path(path).read_text(encoding="utf-8"))) if path else ({}, {})


class _LiveBank:
    """One last-good, append-only snapshot per pair of configured paths, per worker."""

    def __init__(self, path):
        self.path = Path(path)
        self.base = None

    @staticmethod
    def _version(info):
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size

    def read(self, base):
        if self.base is not base:
            self.base = self.current = base
            self.version = None
        try:
            info = self.path.stat()
            version = self._version(info)
            if version == self.version or not stat.S_ISREG(info.st_mode):
                return self.current
            if not 0 < info.st_size <= _MAX_BANK_BYTES:
                raise ValueError("Invalid quiz file size")
            with self.path.open("rb") as stream:
                # The producer may have renamed the file between stat() and open().
                version = self._version(os.fstat(stream.fileno()))
                raw = stream.read(_MAX_BANK_BYTES + 1)
            if len(raw) > _MAX_BANK_BYTES:
                raise ValueError("Invalid quiz file size")
            self.current = _index(json.loads(raw.decode("utf-8")), self.current)
        except OSError:
            # A temporary read error may recover without changing the file.
            return self.current
        except (ValueError, KeyError, TypeError, RecursionError, quiz_provider.ProviderError):
            logging.getLogger(__name__).warning("Отклонено обновление банка вопросов. Сохранена рабочая версия.")
        # A bad publication is checked once, not once per lecture on every page load.
        self.version = version
        return self.current


@lru_cache(maxsize=2)
def _live(base_path, live_path):
    return _LiveBank(live_path)


def catalog():
    base = os.getenv("LECTRO_QUIZ_BANK", "")
    live = os.getenv("LECTRO_QUIZ_LIVE_BANK", "")
    if not live:
        return _load(base)
    with _LIVE_LOCK:
        return _live(base, live).read(_load(base))


def match(row):
    if row.get("kind") != "lecture" or row.get("group_id") is not None:
        return None
    entries, files = catalog()
    if not files:
        return None
    material = row.get("materials") or row
    matches = {files.get((row.get("course"), asset(link["url"])))
               for link in material.get("links", []) if link.get("url")}
    matches.discard(None)
    if len(matches) != 1:
        return None
    source = matches.pop()
    entry = entries[source]
    if material is row and any(row.get(k) != entry[k] for k in ("date", "lecture_number")):
        return None
    return source


def select(entry, count, level, focus=None, exclude=None):
    random = secrets.SystemRandom()
    pool = entry["levels"][level]
    if not focus:
        return random.sample(pool, count)
    excluded = {quiz_provider._question_key(text) for text in exclude}
    result = []
    for index in focus:
        def fresh(group):
            return [q for q in group if q["source_index"] == index
                    and quiz_provider._question_key(q["text"]) not in excluded]
        question = random.choice(fresh(pool) or fresh(all_questions(entry)))
        result.append(question)
        excluded.add(quiz_provider._question_key(question["text"]))
    return result
