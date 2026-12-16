"""Lesson-bound quizzes. Only questions derived from published notes leave the server."""

from collections import Counter
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets

from . import quiz_bank, quiz_provider
from .lecture_links import enrich_lecture_materials
from .database import connect_database
from .materials import library_for
from .schedule import COURSE


_PRACTICE = json.loads((Path(__file__).parent / "content" / "quiz_practice.json").read_text(encoding="utf-8"))
_NOTES = {row["date"]: row for row in library_for([COURSE]) if row["bullets"] and row["date"] in _PRACTICE}
_ATTEMPT_TTL = 2 * 3600
_CACHE_TTL = 7 * 86400
_USER_LIMIT = 8
_TOTAL_LIMIT = 50
_ATTEMPTS_PER_USER = 40
_SCHEMA = """
CREATE TABLE IF NOT EXISTS quiz_sets (
    fingerprint TEXT PRIMARY KEY, created INTEGER NOT NULL, questions TEXT, claim TEXT
);
CREATE TABLE IF NOT EXISTS quiz_requests (
    user_id INTEGER NOT NULL, created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS quiz_attempts (
    id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, created INTEGER NOT NULL,
    source TEXT NOT NULL, mode TEXT NOT NULL, difficulty TEXT NOT NULL,
    review INTEGER NOT NULL, questions TEXT NOT NULL, answers TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS quiz_expiry ON quiz_attempts(created);
CREATE INDEX IF NOT EXISTS quiz_owner ON quiz_attempts(user_id,created);
"""


class QuizError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _mode(user_id):
    return "ai" if user_id and quiz_provider.configured() else "practice"


def enabled():
    return os.getenv("LECTRO_QUIZ_ENABLED", "1") != "0"


def attach(user_id, library, lessons):
    """Offer the trainer only when the exact, published notes are present."""
    if not enabled():
        return
    mode = _mode(user_id)
    available = {quiz_bank.match(item) for item in library}
    for row in library + lessons:
        material = row.get("materials") or row
        source = quiz_bank.match(row)
        if source and source in available:
            entry = quiz_bank.catalog()[0][source]
            material["quiz"] = {"source": source, "mode": "ai", "prebuilt": True,
                                "practice_available": False, "title": entry["title"],
                                "material_label": entry["label"], "lengths": list(quiz_bank.LENGTHS),
                                "difficulties": list(quiz_bank.LEVELS)}
            continue
        if row.get("course") != COURSE or not material.get("bullets"):
            continue
        for date, notes in _NOTES.items():
            if material.get("title") == notes["title"] and material["bullets"] == notes["bullets"]:
                material["quiz"] = {"source": date, "mode": mode,
                                    "title": notes["title"].removeprefix("ИИ-конспект · "),
                                    "lengths": [5, 10, 15] if mode == "ai" else [5]}
                break


def _notes(source):
    if isinstance(source, str):
        return _NOTES.get(source) or quiz_bank.catalog()[0].get(source)
    return None


def _check_access(store, user_id, source):
    entry = _notes(source)
    if entry:
        course = entry["course"]
        groups = store.subscriptions(user_id) if user_id else None
        if course in store.courses() and (groups is None or course in groups):
            if source in _NOTES:
                return entry
            library, _ = enrich_lecture_materials(store.path, [course], [], groups)
            if any(quiz_bank.match(row) == source for row in library):
                return entry
    raise QuizError(404, "Материал недоступен. Проверьте выбор предмета и откройте лекцию заново.")


def notes(store, user_id, data, now):
    entry = _check_access(store, user_id, data.get("source"))
    return {"label": entry.get("label", "Конспект"), "fragments": entry["bullets"]}


@contextmanager
def _transaction(store):
    with closing(connect_database(store.path, timeout=5)) as db, db:
        db.executescript(_SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        yield db


def _encode(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def _ai_questions(store, user_id, now, notes, count, difficulty, focus, exclude):
    if not user_id or not quiz_provider.configured():
        raise QuizError(503, "Генерация временно недоступна. Попробуйте готовые вопросы.")
    # No identity or personal answers in the shared cache. Version the prompt with its inputs.
    config = [2, os.getenv("LECTRO_QUIZ_MODEL") or quiz_provider.DEFAULT_MODEL,
              notes["title"], notes["bullets"],
              count, difficulty, focus, exclude]
    key = hashlib.sha256(_encode(config).encode()).hexdigest()
    claim = secrets.token_hex(16)
    with _transaction(store) as db:
        db.execute("DELETE FROM quiz_sets WHERE created<?", (now - _CACHE_TTL,))
        cached = db.execute("SELECT questions,created FROM quiz_sets WHERE fingerprint=?", (key,)).fetchone()
        if cached and cached[0]:
            return json.loads(cached[0])
        if cached and cached[1] > now - 100:
            raise QuizError(409, "Такой тест уже создаётся. Попробуйте ещё раз через минуту.")
        # Count actual generation attempts, including failed requests. Never hold a lock over HTTPS.
        db.execute("DELETE FROM quiz_requests WHERE created<=?", (now - 86400,))
        total, personal = db.execute("SELECT COUNT(*), SUM(user_id=?) FROM quiz_requests", (user_id,)).fetchone()
        if total >= _TOTAL_LIMIT or (personal or 0) >= _USER_LIMIT:
            raise QuizError(429, "На сегодня лимит новых тестов исчерпан. Доступны готовые вопросы.")
        db.execute("INSERT INTO quiz_requests VALUES(?,?)", (user_id, now))
        db.execute("INSERT OR REPLACE INTO quiz_sets VALUES(?,?,NULL,?)", (key, now, claim))
    try:
        questions = quiz_provider.generate(notes["title"], notes["bullets"], count, difficulty,
                                           focus=focus, exclude=exclude)
    except quiz_provider.ProviderError:
        with _transaction(store) as db:
            db.execute("DELETE FROM quiz_sets WHERE fingerprint=? AND claim=?", (key, claim))
        raise
    with _transaction(store) as db:
        db.execute("UPDATE quiz_sets SET questions=?,claim=NULL WHERE fingerprint=? AND claim=?",
                   (_encode(questions), key, claim))
    return questions


def _public(question, index):
    return {"index": index, "text": question["text"], "choices": question["choices"]}


def _begin(store, user_id, now, source, mode, count, difficulty, focus=None, exclude=None):
    if source not in _NOTES:
        questions = quiz_bank.select(_notes(source), count, difficulty, focus, exclude)
    elif mode == "ai":
        questions = _ai_questions(store, user_id, now, _NOTES[source], count, difficulty, focus, exclude)
        _check_access(store, user_id, source)
    else:
        bank = _PRACTICE[source]
        questions = [bank[5+i] for i in focus] if focus else bank[:5]

    # Never mutate a cached question or its key. A repeat gets a new order.
    random = secrets.SystemRandom()
    shuffled = []
    for question in questions:
        indices = random.sample(range(4), 4)
        shuffled.append({**question, "choices": [question["choices"][i] for i in indices],
                         "correct": indices.index(question["correct"])})
    random.shuffle(shuffled)
    attempt = secrets.token_urlsafe(24)
    with _transaction(store) as db:
        db.execute("DELETE FROM quiz_attempts WHERE created<=?", (now - _ATTEMPT_TTL,))
        # Bound unauthenticated storage separately from real students' attempts.
        used = db.execute("SELECT COUNT(*) FROM quiz_attempts WHERE user_id=?", (user_id or 0,)).fetchone()[0]
        if used >= (_ATTEMPTS_PER_USER if user_id else 500):
            raise QuizError(429, "Сейчас много тренировок. Попробуйте позже.")
        db.execute("INSERT INTO quiz_attempts VALUES(?,?,?,?,?,?,?,?,?)",
                   (attempt, user_id or 0, now, source, mode, difficulty, int(bool(focus)), _encode(shuffled), "[]"))
    return {"attempt": attempt, "mode": mode, "count": len(shuffled), "question": _public(shuffled[0], 0)}


def start(store, user_id, data, now):
    source, count, difficulty = (data.get(key) for key in ("source", "count", "difficulty"))
    entry = _check_access(store, user_id, source)
    mode = "ai" if "levels" in entry else _mode(user_id)
    if data.get("mode") == "practice" and source in _PRACTICE:
        mode = "practice"
    elif data.get("mode", mode) != mode:
        raise QuizError(403, "Этот режим недоступен. Откройте конспект заново.")
    lengths = quiz_bank.LENGTHS if mode == "ai" else (5,)
    if type(count) is not int or count not in lengths or difficulty not in quiz_bank.LEVELS:
        raise QuizError(400, "Проверьте количество вопросов и уровень сложности.")
    return _begin(store, user_id, int(now.timestamp()), source, mode, count, difficulty)


def _load(db, user_id, attempt, now):
    if not isinstance(attempt, str) or len(attempt) != 32 or not attempt.isascii():
        raise QuizError(400, "Начните тест заново.")
    row = db.execute("""SELECT source,mode,difficulty,review,questions,answers FROM quiz_attempts
                        WHERE id=? AND user_id=? AND created>?""", (attempt, user_id or 0, now - _ATTEMPT_TTL)).fetchone()
    if not row or not _notes(row[0]):
        raise QuizError(404, "Попытка недоступна или истекла. Начните тест заново.")
    return (*row[:4], json.loads(row[4]), json.loads(row[5]))


def _weakest(questions, answers):
    errors = Counter(q["source_index"] for q, choice in zip(questions, answers) if q["correct"] != choice)
    return sorted(errors, key=lambda index: (-errors[index], index))[:3]


def _summary(questions, answers, is_review):
    topics = {}
    score = 0
    for q, choice in zip(questions, answers):
        correct = int(q["correct"] == choice)
        score += correct
        topic = topics.setdefault(q["source_index"], {"topic": q["topic"], "correct": 0, "total": 0})
        topic["total"] += 1
        topic["correct"] += correct
    focus = _weakest(questions, answers)
    if focus:
        subjects = ", ".join(f'«{topics[i]["topic"]}»' for i in focus)
        tip = f"Повторите {subjects}. Сверьтесь с конспектом и объясните правило своими словами."
    elif is_review:
        tip = "Вы справились с повторными вопросами. Попробуйте применить эти правила на семинаре."
    else:
        tip = "Все ответы верны. Попробуйте объяснить одну из тем на своём примере без конспекта."
    return {"score": score, "count": len(questions), "topics": list(topics.values()),
            "recommendation": tip, "review_count": 0 if is_review else len(focus)}


def answer(store, user_id, data, now):
    index, choice, attempt = (data.get(key) for key in ("index", "choice", "attempt"))
    if type(index) is not int or index < 0 or type(choice) is not int or not 0 <= choice < 4:
        raise QuizError(400, "Выберите один из вариантов ответа.")
    with _transaction(store) as db:
        source, _, _, is_review, questions, answers = _load(db, user_id, attempt, int(now.timestamp()))
        entry = _check_access(store, user_id, source)
        if index >= len(questions) or index > len(answers):
            raise QuizError(409, "Ответьте сначала на текущий вопрос.")
        if index == len(answers):
            answers.append(choice)
            db.execute("UPDATE quiz_attempts SET answers=? WHERE id=?", (_encode(answers), attempt))
        elif answers[index] != choice:
            raise QuizError(409, "Ответ на этот вопрос уже сохранён.")
        # An identical retry after a lost response must reproduce that step without scoring twice.
        q = questions[index]
        last = index == len(questions) - 1
        return {"correct": q["correct"], "explanation": q["explanation"], "topic": q["topic"],
                "source_label": entry.get("label", "Из конспекта"),
                "source_text": entry["bullets"][q["source_index"]],
                "next": None if last else _public(questions[index+1], index+1),
                "summary": _summary(questions, answers, is_review) if last else None}


def review(store, user_id, data, now):
    timestamp = int(now.timestamp())
    with _transaction(store) as db:
        source, mode, difficulty, is_review, questions, answers = _load(db, user_id, data.get("attempt"), timestamp)
    _check_access(store, user_id, source)
    if is_review or len(questions) != len(answers):
        raise QuizError(409, "Для повторения завершите основной тест.")
    focus = _weakest(questions, answers)
    if not focus:
        raise QuizError(409, "Все ответы верны. Ошибок для повторения нет.")
    exclude = sorted(q["text"] for q in questions)
    return _begin(store, user_id, timestamp, source, mode, len(focus), difficulty, focus, exclude)


ROUTES = {"/api/quiz-notes": notes, "/api/quiz-start": start, "/api/quiz-answer": answer, "/api/quiz-review": review}
