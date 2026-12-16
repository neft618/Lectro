"""Authenticated Telegram Mini App API and its static frontend (WSGI)."""
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl
from zoneinfo import ZoneInfo

from . import google_calendar, google_docs, quiz, quiz_provider
from .deadlines import DEADLINES_URL, read_deadlines
from .analytics import metrics, record_open
from .lecture_links import enrich_lecture_materials
from .materials import course_folders
from .storage import Store
from .study_docx import study_docx

MOSCOW = ZoneInfo("Europe/Moscow")
STATIC = Path(__file__).with_name("static")
FILES = {"/": ("index.html", "text/html; charset=utf-8"),
         "/calendar": ("calendar.html", "text/html; charset=utf-8"),
         "/calendar.js": ("calendar.js", "text/javascript; charset=utf-8"),
         "/study": ("study.html", "text/html; charset=utf-8"),
         "/study.js": ("study.js", "text/javascript; charset=utf-8"),
         "/lectro-logo.png": ("lectro-logo.png", "image/png"),
         "/lectro-wordmark.png": ("lectro-wordmark.png", "image/png"),
         "/app.css": ("app.css", "text/css; charset=utf-8"),
         "/app.js": ("app.js", "text/javascript; charset=utf-8")}
FILES.update({"/" + font.name: (font.name, "font/woff2") for font in STATIC.glob("*.woff2")})
MAX_BODY = 8192


class Problem(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def require_metrics_password(header):
    verifier = os.getenv("LECTRO_METRICS_PASSWORD_SHA256", "")
    if not re.fullmatch(r"[a-fA-F0-9]{64}", verifier):
        raise Problem(503, "Статистика временно недоступна.")
    scheme, _, password = header.partition(" ")
    if scheme.lower() == "bearer" and 0 < len(password) <= 512 and password.isascii():
        supplied = hashlib.sha256(password.encode("ascii")).hexdigest()
        if hmac.compare_digest(supplied, verifier.lower()):
            return
        reviewer = os.getenv("LECTRO_METRICS_REVIEW_PASSWORD_SHA256", "")
        if re.fullmatch(r"[a-fA-F0-9]{64}", reviewer) and hmac.compare_digest(supplied, reviewer.lower()):
            return
    raise Problem(401, "Для просмотра статистики нужен верный пароль.")


def telegram_identity(header, token, now):
    if not token or not header.startswith("tma ") or len(header) > 16384:
        raise Problem(401, "Откройте приложение из меню бота в Telegram.")
    try:
        pairs = parse_qsl(header[4:], strict_parsing=True, keep_blank_values=True, max_num_fields=40)
        values = dict(pairs)
        if len(values) != len(pairs):
            raise ValueError
        signature = values.pop("hash")
        message = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
        secret = hmac.digest(b"WebAppData", token.encode(), "sha256")
        calculated = hmac.new(secret, message.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated, signature):
            raise ValueError
        age = now.timestamp() - int(values["auth_date"])
        if age < -60 or age > 86400:
            raise ValueError
        user = json.loads(values["user"])
        user_id = user["id"]
        if type(user_id) is not int or not 0 < user_id < 2**63:
            raise ValueError
    except (ValueError, KeyError, TypeError, RecursionError):
        raise Problem(401, "Сеанс Telegram истёк или недействителен. Откройте приложение заново.") from None
    return user_id


@lru_cache(maxsize=1)
def database():
    return Store(os.environ.get("LECTRO_DB", "data/lectro.sqlite3"))


def body(env):
    if env.get("CONTENT_TYPE", "").split(";")[0].strip() != "application/json":
        raise Problem(415, "Ожидается запрос в формате JSON.")
    try:
        size = int(env.get("CONTENT_LENGTH") or "0")
        if not 0 < size <= MAX_BODY:
            raise Problem(413 if size > MAX_BODY else 400, "Некорректный размер запроса.")
        data = json.loads(env["wsgi.input"].read(size))
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (ValueError, RecursionError):
        raise Problem(400, "Не удалось прочитать данные.") from None


def state(store, user_id, query, now):
    today = now.astimezone(MOSCOW).date()
    try:
        chosen = date.fromisoformat(parse_qs(query, max_num_fields=4).get("date", [today.isoformat()])[0])
        if not date(2000, 1, 1) <= chosen <= date(2100, 12, 31):
            raise ValueError
    except ValueError:
        raise Problem(400, "Укажите корректную дату.") from None
    monday = chosen - timedelta(days=chosen.weekday())
    start = datetime.combine(monday, time.min, tzinfo=MOSCOW)
    end = start + timedelta(days=7)
    if user_id is None:
        result = store.preview_state(start, end)
        missed = []
    else:
        result = store.web_state(user_id, start, end)
        result["class_reminders_enabled"] = store.class_reminders_enabled(user_id)
        missed = store.missed_lessons(user_id)
    groups = {c["name"]: c["selected"] for c in result["courses"] if c["selected"] is not None}
    selected = list(groups)
    next_lesson = store.next_lesson(user_id, now)
    items = result["lessons"] + missed + ([next_lesson] if next_lesson else [])
    library, links_checked_at = enrich_lecture_materials(store.path, selected, items, groups)
    quiz.attach(user_id, library, items)
    if user_id is not None:
        seminars = store.study_seminars(user_id)
        for item in missed + library:
            item["seminar"] = seminars.get(item.get("lesson_key") or item.get("key"))
        result["next_seminar"] = google_calendar.attach(store, user_id, now, result["lessons"], missed + library)
        google_docs.attach_documents(store.path, user_id, groups, missed + library)
    deadlines, checked_at = read_deadlines(store.path, selected)
    result.update(demo=user_id is None, today=today.isoformat(), now=now.isoformat(),
                  week_start=monday.isoformat(), preparation=missed,
                  library=library, materials_checked_at=links_checked_at, course_folders=course_folders(selected),
                  deadlines=deadlines, deadlines_checked_at=checked_at, deadlines_url=DEADLINES_URL,
                  next_lesson=next_lesson, bot_url="https://t.me/lectro_bot")
    return result


def update(store, user_id, route, data, now):
    if route == "/api/calendar-options":
        return google_calendar.options(store, user_id, data, now)
    if route == "/api/calendar-prepare":
        return google_calendar.prepare(store, user_id, data, now)
    if route == "/api/subscription":
        course, group = data.get("course"), data.get("group")
        if not isinstance(course, str) or not course or len(course) > 250 or "group" not in data:
            raise Problem(400, "Выберите предмет и группу.")
        if group is None:
            store.unsubscribe(user_id, course)
        elif type(group) is int and 0 <= group <= 999:
            try:
                store.subscribe(user_id, course, group, now)
            except ValueError:
                raise Problem(409, "Список групп изменился. Обновите расписание.") from None
        else:
            raise Problem(400, "Неизвестная учебная группа.")
    elif route == "/api/class-reminders":
        enabled = data.get("enabled")
        if type(enabled) is not bool:
            raise Problem(400, "Укажите, включить ли напоминания о занятиях.")
        store.set_class_reminders_enabled(user_id, enabled)
        return {"enabled": enabled}
    elif route == "/api/attendance":
        key, rev, value, expected = (data.get(k) for k in ("key", "revision", "attended", "expected"))
        if (not isinstance(key, str) or not 0 < len(key) <= 200 or type(rev) is not int
                or not 0 < rev < 2**63 or type(value) is not bool or "expected" not in data
                or (expected is not None and type(expected) is not bool)):
            raise Problem(400, "Укажите занятие и отметку о посещении.")
        result = store.mark_lesson(user_id, key, rev, value, expected, now)
        if result == "unavailable":
            raise Problem(404, "Занятие недоступно для отметки.")
        if result == "conflict":
            raise Problem(409, "Отметка или занятие изменились. Проверьте обновлённое расписание.")
    elif route == "/api/prep-open":
        key, receipt = data.get("key"), data.get("rid")
        if not isinstance(key, str) or not 0 < len(key) <= 200 or not isinstance(receipt, str) or not 0 < len(receipt) <= 128:
            raise Problem(400, "Некорректная ссылка на подготовку.")
        if not record_open(store.path, user_id, key, receipt, os.environ["TELEGRAM_BOT_TOKEN"], now):
            raise Problem(404, "Напоминание недоступно.")
    elif route in ("/api/prepared", "/api/study-sheet"):
        key = data.get("key")
        if not isinstance(key, str) or not 0 < len(key) <= 200:
            raise Problem(400, "Выберите занятие.")
        if route == "/api/study-sheet":
            lesson, seminar = google_docs.source(store, user_id, key)
            result = google_docs.prepare(store, user_id, lesson, seminar, now)
            if not result.get("document_url"):
                result["docx"] = base64.b64encode(study_docx(lesson, seminar)).decode("ascii")
            return result
        if not store.set_prepared(user_id, key, now, lectures_only=False):
            raise Problem(404, "Пропущенное занятие недоступно.")
    return {"ok": True}


def json_bytes(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()


def application(env, start_response):
    path = env.get("PATH_INFO", "/")
    method = env.get("REQUEST_METHOD", "GET")
    content_type = "application/json; charset=utf-8"
    status = 200
    try:
        if path in FILES and method in ("GET", "HEAD"):
            name, content_type = FILES[path]
            payload = (STATIC / name).read_bytes()
        elif path == "/healthz" and method == "GET":
            payload = json_bytes({"ok": True})
        elif path == "/api/metrics" and method == "GET":
            require_metrics_password(env.get("HTTP_AUTHORIZATION", ""))
            payload = json_bytes(metrics(database().path, datetime.now(timezone.utc)))
        elif path == "/api/state" and method == "GET":
            now = datetime.now(timezone.utc)
            header = env.get("HTTP_AUTHORIZATION", "")
            user = telegram_identity(header, os.getenv("TELEGRAM_BOT_TOKEN"), now) if header else None
            store = database()
            payload = json_bytes(state(store, user, env.get("QUERY_STRING", ""), now))
            if user is not None:
                store.register_user(user)
        elif method == "POST" and path == "/api/study-google":
            payload = json_bytes(google_docs.connect(database(), body(env), datetime.now(timezone.utc)))
        elif method == "POST" and path == "/api/calendar-google":
            payload = json_bytes(google_calendar.connect(database(), body(env), datetime.now(timezone.utc)))
        elif method == "POST" and path in quiz.ROUTES and quiz.enabled():
            now = datetime.now(timezone.utc)
            header = env.get("HTTP_AUTHORIZATION", "")
            user = telegram_identity(header, os.getenv("TELEGRAM_BOT_TOKEN"), now) if header else None
            payload = json_bytes(quiz.ROUTES[path](database(), user, body(env), now))
        elif method == "POST" and path in {
            "/api/subscription", "/api/attendance", "/api/prepared", "/api/prep-open", "/api/class-reminders",
            "/api/study-sheet", "/api/calendar-prepare", "/api/calendar-options",
        }:
            now = datetime.now(timezone.utc)
            user = telegram_identity(env.get("HTTP_AUTHORIZATION", ""), os.getenv("TELEGRAM_BOT_TOKEN"), now)
            store = database()
            payload = json_bytes(update(store, user, path, body(env), now))
            store.register_user(user)
        else:
            raise Problem(404, "Страница не найдена.")
    except (Problem, google_docs.ExportError, google_calendar.CalendarError,
            quiz.QuizError, quiz_provider.ProviderError) as error:
        status = error.status
        payload = json_bytes({"error": str(error)})
    except (sqlite3.Error, OSError):
        logging.getLogger("lectro.web").error("Хранилище или файлы приложения недоступны.")
        status = 503
        payload = json_bytes({"error": "Сервис временно недоступен. Попробуйте ещё раз."})
    policy = ("default-src 'self'; script-src 'self' https://telegram.org; "
              "style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
              "frame-ancestors 'self' https://telegram.org https://*.telegram.org; "
              "base-uri 'none'; object-src 'none'; form-action 'none'")
    google_page = path in ("/study", "/calendar")
    if google_page:
        # Google login is isolated from the Telegram SDK and its initData.
        policy = ("default-src 'self'; script-src 'self' https://accounts.google.com/gsi/client; "
                  "style-src 'self' 'unsafe-inline' https://accounts.google.com/gsi/style; "
                  "frame-src https://accounts.google.com/gsi/; connect-src 'self' https://accounts.google.com/gsi/; "
                  "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'none'")
    headers = [("Content-Type", content_type), ("Content-Length", str(len(payload))),
               ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
               ("Content-Security-Policy", policy),
               ("Referrer-Policy", "strict-origin-when-cross-origin" if google_page else "no-referrer")]
    if google_page:
        headers.append(("Cross-Origin-Opener-Policy", "same-origin-allow-popups"))
    if path == "/api/metrics":
        headers.append(("Vary", "Authorization"))
        if status == 401:
            headers.append(("WWW-Authenticate", 'Bearer realm="Lectro statistics"'))
    start_response(f"{status} {HTTPStatus(status).phrase}", headers)
    return [] if method == "HEAD" else [payload]
