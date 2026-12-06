"""Private, opt-out Telegram reminders immediately before subscribed classes."""

import logging
import math
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from .bot import TelegramError
from .schedule import MOSCOW
from .schedule_links import conference_url
from .storage import _utc


WINDOW = timedelta(minutes=10)
MAX_BATCH = 20
LOG = logging.getLogger("lectro")

_ELIGIBLE = """
    SELECT s.user_id, l.lesson_key, l.course, l.title, l.kind, l.starts_at, l.join_url
    FROM lessons l JOIN subscriptions s ON s.course=l.course AND s.active=1
        AND (l.group_id IS NULL OR l.group_id=s.group_id)
    LEFT JOIN class_reminder_settings pref ON pref.user_id=s.user_id
    LEFT JOIN class_reminders r ON r.user_id=s.user_id AND r.lesson_key=l.lesson_key
    WHERE l.active=1 AND s.since<=:now AND COALESCE(pref.enabled,1)=1
        AND l.starts_at>:now AND l.starts_at<=:window_end
"""


def _now():
    return datetime.now(timezone.utc)


def _bounds(now):
    return {"now": _utc(now), "window_end": _utc(now + WINDOW)}


def _claim(store, now):
    with store._transaction() as db:
        params = _bounds(now)
        until = db.execute("""SELECT MAX(retry_at) FROM class_reminders
                              WHERE status='retry' AND retry_at>?""", (params["now"],)).fetchone()[0]
        if until:
            return None, max(1, math.ceil((datetime.fromisoformat(until) - now).total_seconds()))
        row = db.execute(_ELIGIBLE + """
            AND (r.status IS NULL OR (r.status='retry' AND r.retry_at<=:now))
            ORDER BY l.starts_at, l.lesson_key, s.user_id LIMIT 1
        """, params).fetchone()
        if not row:
            return None, 0
        key = (row["user_id"], row["lesson_key"])
        db.execute("""INSERT INTO class_reminders(user_id,lesson_key,status,claimed_at)
                      VALUES(?,?,'sending',?) ON CONFLICT(user_id,lesson_key) DO UPDATE SET
                      status='sending',claimed_at=excluded.claimed_at,retry_at=NULL""", (*key, params["now"]))
        return key, 0


def _release(db, key):
    # No request was attempted, so another tick may claim the slot if eligible again.
    db.execute("DELETE FROM class_reminders WHERE user_id=? AND lesson_key=? AND status='sending'", key)


def _recheck(store, key, now, fresh):
    with store._transaction() as db:
        if fresh:
            row = db.execute(_ELIGIBLE + """
                AND r.status='sending' AND s.user_id=:user AND l.lesson_key=:lesson
                AND NOT EXISTS (SELECT 1 FROM class_reminders cooldown WHERE cooldown.status='retry'
                                AND cooldown.retry_at>:now)
            """, {**_bounds(now), "user": key[0], "lesson": key[1]}).fetchone()
            if row:
                return row
        _release(db, key)
        return None


def _web_button(url):
    try:
        parts = urlsplit(url or "")
        if (parts.scheme == "https" and parts.hostname and parts.username is None and parts.password is None
                and not any(c.isspace() or ord(c) < 32 or c == "\\" for c in url)):
            return [[{"text": "Открыть расписание", "web_app": {"url": url}}]]
    except ValueError:
        pass
    return None


def _message(row, miniapp_url):
    kind = {"lecture": "лекция", "seminar": "семинар"}.get(row["kind"], "занятие")
    start = datetime.fromisoformat(row["starts_at"]).astimezone(MOSCOW)
    text = f'Скоро начнётся {kind} · {start:%d.%m, %H:%M} МСК\n{row["course"][:400]}'
    if row["title"] and row["title"] != row["course"]:
        text += "\n" + row["title"][:600]
    room = conference_url(row["join_url"] or "")
    if room:
        buttons = [[{"text": "Подключиться", "url": room}]]
    else:
        text += "\n\nСсылка для подключения пока недоступна."
        buttons = _web_button(miniapp_url)
    return text + "\n\nНастройки напоминаний — /settings", buttons


def dispatch_class_reminders(store, telegram, miniapp_url, *, fresh_until: float, clock=_now,
                             monotonic=time.monotonic, limit: int = MAX_BATCH) -> int:
    """Return a queue-wide retry delay in seconds, or zero. Never retry ambiguous sends."""
    for _ in range(min(limit, MAX_BATCH)):
        if monotonic() >= fresh_until:
            break
        key, delay = _claim(store, clock())
        if key is None:
            return delay
        row = _recheck(store, key, clock(), monotonic() < fresh_until)
        if row is None:
            continue
        text, buttons = _message(row, miniapp_url)
        starts_at = datetime.fromisoformat(row["starts_at"])
        if monotonic() >= fresh_until or not starts_at - WINDOW <= clock() < starts_at:
            with store._transaction() as db:
                _release(db, key)
            continue

        status, delay = "sent", 0
        try:
            telegram.send_message(key[0], text, buttons)
        except TelegramError as error:
            if error.code == 429:
                status, delay = "retry", max(1, error.retry_after or 30)
            elif error.code is not None and 400 <= error.code < 500:
                status = "failed"
            else:
                status = "unknown"
            LOG.warning("Напоминание о занятии: %s, код Telegram %s", status, error.code)
        except OSError:
            status = "unknown"
            LOG.warning("Не удалось подтвердить доставку напоминания о занятии")

        finished = clock()
        with store._transaction() as db:
            db.execute("""UPDATE class_reminders SET status=?, sent_at=?, retry_at=?
                          WHERE user_id=? AND lesson_key=? AND status='sending'""",
                       (status, _utc(finished) if status == "sent" else None,
                        _utc(finished + timedelta(seconds=delay)) if delay else None, *key))
        if delay:
            return delay
    return 0
