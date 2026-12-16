"""One private Google document per student, timetable slot, revision and selected group.

The browser grants drive.file only for this operation. Never persist an access
token. The random export ID doubles as an app-private Drive property so a lost
create response can be reconciled without blindly creating another document.
"""

from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPException
import json
import logging
import os
import re
import secrets
import sqlite3
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .database import connect_database
from .lecture_links import enrich_lecture_materials
from .study_sheet import study_sheet


LOG = logging.getLogger("lectro.study")
_DRIVE = "https://www.googleapis.com/drive/v3/files"
_DOCS = "https://docs.googleapis.com/v1/documents/"
_TYPE = "application/vnd.google-apps.document"
_ID = re.compile(r"[A-Za-z0-9_-]{1,200}")
_SCHEMA = """CREATE TABLE IF NOT EXISTS study_exports (
    export_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, lesson_key TEXT NOT NULL,
    revision INTEGER NOT NULL, selected_group INTEGER NOT NULL,
    ticket_hash TEXT UNIQUE, expires_at INTEGER, document_id TEXT,
    status TEXT NOT NULL, updated_at INTEGER NOT NULL,
    UNIQUE(user_id, lesson_key, revision, selected_group))"""


class ExportError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # Never forward a bearer token to another host.


class _GoogleFailure(Exception):
    def __init__(self, code=0):
        self.code = code


def _google(token, url, payload=None):
    req = Request(url, headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
                  data=json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None)
    try:
        with build_opener(_NoRedirect).open(req, timeout=5) as response:
            result = json.loads(response.read(1024 * 1024))
            if not isinstance(result, dict):
                raise _GoogleFailure()
            return result
    except HTTPError as exc:
        exc.close()
        raise _GoogleFailure(exc.code) from None
    except (ValueError, HTTPException, OSError):
        raise _GoogleFailure() from None


def _client_id():
    value = os.getenv("LECTRO_GOOGLE_CLIENT_ID", "").strip()
    return value if re.fullmatch(r"[a-zA-Z0-9_-]+\.apps\.googleusercontent\.com", value) else ""


def _link(doc_id):
    return "https://docs.google.com/document/d/" + doc_id + "/edit"


def source(store, user, key):
    """Derive the complete input on the server. No client-supplied links or document IDs."""
    lesson = store.study_lesson(user, key)
    if not lesson:
        raise ExportError(404, "Занятие недоступно. Проверьте предмет и группу.")
    course = lesson["course"]
    enrich_lecture_materials(store.path, [course], [lesson], {course: lesson["selected_group"]})
    if lesson["attended"] != 0 and not lesson.get("materials"):
        raise ExportError(404, "Материалы занятия пока недоступны.")
    return lesson, store.study_seminars(user).get(key)


def attach_documents(db_path, user, groups, rows):
    if not rows:
        return
    with closing(connect_database(db_path, timeout=3)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='study_exports'").fetchone():
            return
        ready = {(key, group): doc_id for key, group, doc_id in db.execute(
            """SELECT e.lesson_key,e.selected_group,e.document_id FROM study_exports e
               JOIN lessons l ON l.lesson_key=e.lesson_key AND l.revision=e.revision AND l.active=1
               WHERE e.user_id=? AND e.status='ready'""", (user,))}
    for row in rows:
        result = ready.get((row.get("lesson_key") or row.get("key"), groups.get(row["course"])))
        if result and _ID.fullmatch(result):
            row["document_url"] = _link(result)


def prepare(store, user, lesson, seminar, now):
    sheet = study_sheet(lesson, seminar)
    result = {k: sheet[k] for k in ("title", "html", "text")}
    if not _client_id():
        return result
    stamp = int(now.timestamp())
    slot = (user, lesson["key"], lesson["revision"], lesson["selected_group"])
    with closing(connect_database(store.path, timeout=3)) as db, db:
        db.execute(_SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        db.execute("""INSERT OR IGNORE INTO study_exports
            (export_id,user_id,lesson_key,revision,selected_group,status,updated_at)
            VALUES(?,?,?,?,?,'new',?)""", (secrets.token_hex(16), *slot, stamp))
        job, status, doc_id = db.execute("""SELECT export_id,status,document_id FROM study_exports
            WHERE user_id=? AND lesson_key=? AND revision=? AND selected_group=?""", slot).fetchone()
        if status == "ready":
            LOG.info("Лист %s: повтор, возвращён готовый документ", job)
            return {"document_url": _link(doc_id)}
        ticket = secrets.token_urlsafe(32)
        db.execute("UPDATE study_exports SET ticket_hash=?,expires_at=? WHERE export_id=?",
                   (sha256(ticket.encode()).hexdigest(), stamp + 600, job))
    LOG.info("Лист %s: подготовлен", job)
    return {**result, "ticket": ticket}


def _recover(token, job):
    query = "trashed=false and appProperties has { key='lectroExport' and value='" + job + "' }"
    result = _google(token, _DRIVE + "?" + urlencode({"q": query, "fields": "files(id)", "pageSize": 2}))
    files = result.get("files", [])
    if len(files) != 1:
        # A previous POST might have succeeded even if Drive cannot yet find it.
        raise ExportError(409, "Google пока не подтвердил создание файла. Повторите в том же аккаунте позже.")
    return files[0].get("id")


def _fill(token, doc_id, job, requests):
    url = _DOCS + doc_id
    doc = _google(token, url + "?fields=revisionId,namedRanges,body(content(endIndex))")
    marker = "lectro-" + job
    if marker in doc.get("namedRanges", {}):
        return  # The batch was committed, but its response was lost.
    content = doc.get("body", {}).get("content", [])
    if not doc.get("revisionId") or not content or content[-1].get("endIndex") != 2:
        raise ExportError(409, "В документе уже есть правки. Lectro сохранил их без изменений.")
    label = {"createNamedRange": {"name": marker, "range": requests[1]["updateParagraphStyle"]["range"]}}
    _google(token, url + ":batchUpdate",
            {"requests": [*requests, label], "writeControl": {"requiredRevisionId": doc["revisionId"]}})


def connect(store, data, now):
    """Redeem a short-lived handoff from the authenticated Mini App in an external browser."""
    ticket, token = data.get("ticket"), data.get("access_token")
    if not _client_id():
        raise ExportError(503, "Создание в Google Docs пока не настроено.")
    if not isinstance(ticket, str) or not re.fullmatch(r"[\w-]{43}", ticket, re.ASCII):
        raise ExportError(400, "Откройте лист подготовки из Lectro.")
    if token is not None and (not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,4096}", token)):
        raise ExportError(400, "Повторите вход в Google.")
    stamp = int(now.timestamp())
    with closing(connect_database(store.path, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        db.execute(_SCHEMA)
        row = db.execute("SELECT * FROM study_exports WHERE ticket_hash=? AND expires_at>?",
                         (sha256(ticket.encode()).hexdigest(), stamp)).fetchone()
        if not row:
            raise ExportError(410, "Ссылка истекла. Соберите материалы ещё раз в Lectro.")
        lesson, seminar = source(store, row["user_id"], row["lesson_key"])
        if (lesson["revision"], lesson["selected_group"]) != (row["revision"], row["selected_group"]):
            raise ExportError(409, "Расписание изменилось. Соберите материалы заново.")
        sheet = study_sheet(lesson, seminar)
        if token is None:
            return {"title": sheet["title"], "client_id": _client_id()}
        job, doc_id = row["export_id"], row["document_id"]
        # Claim in one write across Gunicorn workers. Never hold a SQLite
        # transaction over a Google request. Recover a dead worker after 60s.
        with db:
            changed = db.execute("""UPDATE study_exports SET status='busy',updated_at=?
                WHERE export_id=? AND ticket_hash=? AND status=? AND updated_at=?
                AND (status!='busy' OR updated_at<?)""",
                (stamp, job, row["ticket_hash"], row["status"], row["updated_at"], stamp-60))
            if not changed.rowcount:
                raise ExportError(409, "Запрос уже обрабатывается. Проверьте карточку в Lectro.")

        def save(status):
            with db:
                db.execute("""UPDATE study_exports SET status=?,document_id=?,updated_at=?,
                    ticket_hash=CASE WHEN ?='ready' THEN NULL ELSE ticket_hash END
                    WHERE export_id=? AND status='busy'""",
                           (status, doc_id, int(datetime.now(timezone.utc).timestamp()), status, job))
            LOG.info("Лист %s: %s", job, status)

        failure = "draft" if doc_id else "unknown"
        try:
            if not doc_id:
                if row["status"] in ("unknown", "busy"):
                    found = _recover(token, job)
                else:
                    try:
                        found = _google(token, _DRIVE + "?fields=id", {
                            "name": sheet["title"], "mimeType": _TYPE, "appProperties": {"lectroExport": job},
                        }).get("id")
                    except _GoogleFailure as error:
                        if 400 <= error.code < 500 and error.code != 408:
                            failure = "rejected"
                        raise
                if not isinstance(found, str) or not _ID.fullmatch(found):
                    raise _GoogleFailure()
                doc_id, failure = found, "draft"
                with db:
                    db.execute("UPDATE study_exports SET document_id=? WHERE export_id=?", (doc_id, job))
            _fill(token, doc_id, job, sheet["requests"])
        except _GoogleFailure as error:
            save(failure)
            LOG.warning("Лист %s: Google HTTP %s", job, error.code or "нет подтверждения")
            message = ("Проверьте аккаунт и разрешение Google на создание документа."
                       if error.code in (401, 403, 404) else "Google не подтвердил сохранение. Попробуйте ещё раз.")
            raise ExportError(502, message) from None
        except ExportError:
            save(failure)
            raise
        save("ready")
        return {"document_url": _link(doc_id)}
