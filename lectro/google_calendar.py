"""Google Calendar drafts for everyone and optional bookings in a Lectro calendar."""

from contextlib import closing
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
from http.client import HTTPException
import json
import logging
import os
import re
import secrets
import sqlite3
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .database import connect_database
from .schedule import MOSCOW
from .storage import _PERSONAL_LESSONS, _utc


LOG = logging.getLogger("lectro.calendar")
_BASE = "https://www.googleapis.com/calendar/v3/calendars"
_ZONE = "Europe/Moscow"
_DESCRIPTION = "Подготовка к семинарам в Lectro"
_SECONDARY = re.compile(r"[a-zA-Z0-9._+-]{1,256}@group\.calendar\.google\.com")


class CalendarError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class _Failure(Exception):
    def __init__(self, code=0):
        self.code = code


def _api(token, method, path="", data=None, *, etag=None, **query):
    """Use a fixed HTTPS endpoint. Neither credentials nor error bodies enter the log."""
    url = _BASE + path + ("?" + urlencode(query) if query else "")
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    if etag:
        headers["If-Match"] = etag
    body = json.dumps(data, ensure_ascii=False).encode() if data is not None else None
    try:
        req = Request(url, method=method, headers=headers, data=body)
        with build_opener(_NoRedirect).open(req, timeout=15) as response:
            if response.status == 204:
                return {}
            result = json.loads(response.read(2 * 1024 * 1024))
            if not isinstance(result, dict):
                raise _Failure()
            return result
    except HTTPError as exc:
        exc.close()
        raise _Failure(exc.code) from None
    except (OSError, ValueError, HTTPException, RecursionError):
        raise _Failure() from None


def _client_id(*, required=True):
    value = os.getenv("LECTRO_GOOGLE_CLIENT_ID", "").strip()
    if not re.fullmatch(r"[a-zA-Z0-9_-]+\.apps\.googleusercontent\.com", value):
        if not required:
            return None
        raise CalendarError(503, "Подключение Google Календаря пока не настроено.")
    return value


def _stamp(value):
    dt = datetime.fromisoformat(value)
    if dt.utcoffset() is None:
        raise CalendarError(409, "Не удалось определить время занятия. Обновите расписание.")
    return {"dateTime": dt.astimezone(MOSCOW).isoformat(timespec="seconds"), "timeZone": _ZONE}


def _text(value):
    # The source timetable also contains conference details, which stay in Lectro.
    value = re.sub(r"(?:https?://|tg://|t\.me/)\S+", "", value or "", flags=re.I)
    return " ".join(value.split())[:400]


# Each user gets one dedicated secondary calendar. Confirmed times remain intact
# until Google has accepted a change. Only hashes of handoff tickets are stored.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS calendar_profiles (
    user_id INTEGER PRIMARY KEY, calendar_id TEXT, creating INTEGER NOT NULL DEFAULT 0,
    lease TEXT, busy_until INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS calendar_bookings (
    user_id INTEGER NOT NULL, seminar_key TEXT NOT NULL, event_id TEXT NOT NULL UNIQUE,
    starts_at TEXT, ends_at TEXT, url TEXT, ticket_hash TEXT UNIQUE, expires_at INTEGER,
    proposed_start TEXT, proposed_end TEXT, seminar_version TEXT,
    PRIMARY KEY (user_id, seminar_key)
);
"""
_BUSY = "Уже сохраняем подготовку. Проверьте карточку через минуту."
_EXPIRED = "Ссылка истекла или уже использована. Вернитесь в Lectro и выберите время заново."
_CHANGED = "Семинар или группа изменились. Обновите расписание и выберите время заново."


def _database(store):
    db = connect_database(store.path, timeout=4)
    db.row_factory = sqlite3.Row
    db.executescript(_SCHEMA)
    return db


def _instant(value):
    return datetime.fromisoformat(value).astimezone(MOSCOW)


def _times(start, end):
    return {"starts_at": start.isoformat(), "ends_at": end.isoformat()}


def _booked(row):
    return {**_times(_instant(row["starts_at"]), _instant(row["ends_at"])), "url": row["url"]}


def attach(store, user, now, lessons, materials):
    """Offer the next seminar even without an absence. Never advance an old absence twice."""
    with closing(_database(store)) as db:
        reservations = {r["seminar_key"]: _booked(r) for r in db.execute(
            "SELECT * FROM calendar_bookings WHERE user_id=? AND url IS NOT NULL", (user,))}
        upcoming = {}
        for row in db.execute(_PERSONAL_LESSONS + """
                AND l.kind='seminar' AND l.starts_at>?
                ORDER BY l.starts_at, (l.group_id IS NULL), l.course, l.lesson_key""", (user, _utc(now))):
            item = {k: row[k] for k in ("key", "course", "title", "starts_at", "group_id")}
            item["booking"] = reservations.get(item["key"])
            upcoming[item["key"]] = item
    # Keep the first lesson_key on a tie, just like Store.study_seminars.
    by_slot = {}
    for s in upcoming.values():
        by_slot.setdefault((s["course"], s["starts_at"], s["group_id"]), s)
    for lesson in lessons:
        lesson["calendar"] = upcoming.get(lesson["key"])
    for lesson in materials:
        seminar = lesson.get("seminar") or {}
        lesson["calendar"] = by_slot.get((lesson["course"], seminar.get("starts_at"), seminar.get("group_id")))
    return next(iter(upcoming.values()), None)


def _seminar(db, user, key, now):
    if not isinstance(key, str) or not 1 <= len(key) <= 200:
        raise CalendarError(400, "Выберите семинар.")
    row = db.execute(_PERSONAL_LESSONS + """
        AND l.lesson_key=? AND l.kind='seminar' AND l.starts_at>?""", (user, key, _utc(now))).fetchone()
    if not row:
        raise CalendarError(409, _CHANGED)
    return row


def _version(sem):
    data = [sem[k] for k in ("key", "revision", "starts_at", "group_id", "title", "course")]
    return sha256(json.dumps(data).encode()).hexdigest()


def _duration(minutes):
    if type(minutes) is not int or minutes not in (30, 45, 60, 90):
        raise CalendarError(400, "Выберите 30, 45, 60 или 90 минут.")
    return timedelta(minutes=minutes)


def _busy(db, user, key, start, end):
    """All subscribed courses, selected groups and existing Lectro bookings only."""
    bounds = (_utc(end), _utc(start))
    rows = db.execute(_PERSONAL_LESSONS + " AND l.starts_at<? AND l.ends_at>?", (user, *bounds))
    blocks = [(_instant(r["starts_at"]), _instant(r["ends_at"])) for r in rows]
    blocks.extend((_instant(a), _instant(b)) for a, b in db.execute("""
        SELECT starts_at,ends_at FROM calendar_bookings
        WHERE user_id=? AND seminar_key!=? AND url IS NOT NULL AND starts_at<? AND ends_at>?""",
        (user, key, *bounds)))
    return blocks


def _suggest(first, last, duration, busy, current):
    # Prefer the previous evening, then the morning of the seminar and an
    # earlier evening. Stay within daytime hours, and space alternatives apart.
    cutoff = last + duration
    day = cutoff.date()
    candidates = []
    for offset in range(8):
        d = day - timedelta(days=offset)
        moment = datetime.combine(d, time(8), MOSCOW)
        close = datetime.combine(d, time(22), MOSCOW)
        target = datetime.combine(d, time(19 if offset else 10), MOSCOW)
        while moment + duration <= close and moment <= last:
            end = moment + duration
            if moment >= first and (moment, end) != current and not any(moment < b and end > a for a, b in busy):
                padding = (cutoff-end < timedelta(minutes=15) or
                           any(moment < b+timedelta(minutes=10) and end > a-timedelta(minutes=10) for a,b in busy))
                candidates.append((padding, abs(offset - 1), abs(moment-target), moment))
            moment += timedelta(minutes=15)
    result = []
    for *_, start in sorted(candidates):
        if all(abs(start-other) >= duration + timedelta(minutes=15) for other in result):
            result.append(start)
            if len(result) == 3:
                break
    return [_times(start, start+duration) for start in sorted(result)]


def options(store, user, data, now):
    length = _duration(data.get("minutes"))
    with closing(_database(store)) as db:
        sem = _seminar(db, user, data.get("key"), now)
        end = _instant(sem["starts_at"])
        first = now.astimezone(MOSCOW).replace(second=0, microsecond=0) + timedelta(minutes=1)
        busy = _busy(db, user, sem["key"], max(first, end-timedelta(days=8)), end)
        # A move can overlap the old time but should never suggest the identical slot.
        booking = db.execute("""SELECT starts_at,ends_at FROM calendar_bookings
            WHERE user_id=? AND seminar_key=? AND url IS NOT NULL""", (user, sem["key"])).fetchone()
        current = tuple(map(_instant, booking)) if booking else None
    last = end-length
    # Leave enough time for choosing an account and completing consent.
    slots = _suggest(first+timedelta(minutes=4), last, length, busy, current)
    return {"slots": slots, "earliest": first.isoformat(), "latest": last.isoformat()}


def _validate(db, user, sem, start, end, now):
    if start <= now or end > _instant(sem["starts_at"]):
        raise CalendarError(409, "Выберите будущее время, чтобы закончить подготовку до семинара.")
    if _busy(db, user, sem["key"], start, end):
        raise CalendarError(409, "Это время занято парой или другой подготовкой в Lectro. Выберите другое.")


def prepare(store, user, data, now):
    length = _duration(data.get("minutes"))
    try:
        start = datetime.fromisoformat(data.get("starts_at"))
        if start.utcoffset() is None or start.second or start.microsecond:
            raise ValueError
        start = start.astimezone(MOSCOW)
        end = start + length
    except (ValueError, TypeError, OverflowError):
        raise CalendarError(400, "Укажите дату и время начала с часовым поясом.") from None
    stamp = int(now.timestamp())
    with closing(_database(store)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        sem = _seminar(db, user, data.get("key"), now)
        key = sem["key"]
        profile = db.execute("SELECT busy_until FROM calendar_profiles WHERE user_id=?", (user,)).fetchone()
        if profile and profile["busy_until"] > stamp:
            raise CalendarError(409, _BUSY)
        row = db.execute("SELECT * FROM calendar_bookings WHERE user_id=? AND seminar_key=?", (user,key)).fetchone()
        booked = bool(row and row["url"])
        if booked and row["starts_at"] == _utc(start) and row["ends_at"] == _utc(end):
            db.execute("UPDATE calendar_bookings SET ticket_hash=NULL WHERE event_id=?", (row["event_id"],))
            LOG.info("Подготовка %s: повтор", row["event_id"][:10])
            return _booked(row)
        _validate(db, user, sem, start, end, now)
        result = _handoff(sem, start, end, booked)
        if not _client_id(required=booked):
            if row:
                # The manual selection supersedes any earlier OAuth choice.
                db.execute("UPDATE calendar_bookings SET ticket_hash=NULL, expires_at=NULL WHERE event_id=?",
                           (row["event_id"],))
            return result
        # A ticket is only an option to use OAuth. No reservation exists until
        # Google confirms it, and opening a template never calls back here.
        if not profile:
            db.execute("INSERT INTO calendar_profiles(user_id) VALUES(?)", (user,))
        event_id = row["event_id"] if row else secrets.token_hex(16)
        if not row:
            db.execute("INSERT INTO calendar_bookings(user_id, seminar_key, event_id) VALUES(?,?,?)",
                       (user, key, event_id))
        ticket = secrets.token_urlsafe(32)
        db.execute("""UPDATE calendar_bookings SET proposed_start=?,proposed_end=?,seminar_version=?,
            ticket_hash=?,expires_at=? WHERE event_id=?""", (_utc(start), _utc(end), _version(sem),
            sha256(ticket.encode()).hexdigest(), stamp+600, event_id))
    LOG.info("Подготовка %s: выбрано время", event_id[:10])
    return {"ticket": ticket, **result}


def _calendar(db, user, profile, token, existing, lease):
    if profile["calendar_id"]:
        return profile["calendar_id"]

    def bind(calendar_id):
        # A late response from a previous worker must not replace a newer binding.
        with db:
            changed = db.execute("""UPDATE calendar_profiles SET calendar_id=?,creating=0
                WHERE user_id=? AND lease=?""", (calendar_id, user, lease))
            if not changed.rowcount:
                raise CalendarError(409, _BUSY)
        return calendar_id

    if existing:
        # app.created cannot enumerate private calendars. Verify just the
        # explicitly selected Lectro calendar before associating it.
        if not isinstance(existing, str) or not _SECONDARY.fullmatch(existing):
            raise CalendarError(422, "Нужен идентификатор календаря Lectro из настроек Google.")
        details = _api(token, "GET", "/" + quote(existing, safe=""), fields="id,summary,description")
        if (details.get("id"), details.get("summary"), details.get("description")) != (existing, "Lectro", _DESCRIPTION):
            raise CalendarError(422, "Этот календарь не удалось подтвердить как календарь Lectro.")
        return bind(existing)
    # calendars.insert, unlike events.insert, accepts no idempotency key.
    # After an ambiguous response never silently create a second calendar.
    if profile["creating"]:
        raise CalendarError(409, "Google не подтвердил создание календаря. Проверьте раздел «Мои календари» перед повтором.")
    with db:
        if not db.execute("UPDATE calendar_profiles SET creating=1 WHERE user_id=? AND lease=?",
                          (user, lease)).rowcount:
            raise CalendarError(409, _BUSY)
    try:
        calendar = _api(token, "POST", data={"summary": "Lectro", "timeZone": _ZONE,
                        "description": _DESCRIPTION}, fields="id")
    except _Failure as error:
        if 400 <= error.code < 500 and error.code != 408:
            with db:
                db.execute("UPDATE calendar_profiles SET creating=0 WHERE user_id=? AND lease=?", (user, lease))
        raise
    cal_id = calendar.get("id")
    if not isinstance(cal_id, str) or not _SECONDARY.fullmatch(cal_id):
        raise _Failure()
    return bind(cal_id)


def _event_text(sem):
    subject = _text(sem["course"])
    group = f'Группа {sem["group_id"]}' if sem["group_id"] else "Весь поток"
    seminar_time = _instant(sem["starts_at"]).strftime("%d.%m.%Y в %H:%M МСК")
    note = f"Семинар {seminar_time}. {group}."
    topic = _text(sem["title"])
    if topic and topic != subject:
        note += "\n" + topic
    note += "\n\nПовторить материалы и записать вопросы к семинару.\nhttps://t.me/lectro_bot"
    return {"summary": "Подготовка к семинару · " + subject, "description": note}


def _template_url(sem, start, end):
    dates = "/".join(dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ") for dt in (start, end))
    event = _event_text(sem)
    params = {"action": "TEMPLATE", "dates": dates, "stz": _ZONE, "etz": _ZONE,
              "text": event["summary"], "details": event["description"]}
    base = "https://calendar.google.com/calendar/r/eventedit?"
    url = base + urlencode(params, quote_via=quote)
    # Keep unusually long course titles and topics within mobile link limits.
    if len(url) > 2000:
        params["text"] = params["text"][:100]
        params["details"] = params["details"].splitlines()[0] + "\nhttps://t.me/lectro_bot"
        url = base + urlencode(params, quote_via=quote)
    return url


def _handoff(sem, start, end, booked):
    result = _times(start, end)
    # A template always creates a new event. Moving a booking must update it.
    if not booked:
        result["template_url"] = _template_url(sem, start, end)
    return result


def _event(sem, row):
    return {**_event_text(sem), "start": _stamp(row["proposed_start"]), "end": _stamp(row["proposed_end"]),
            "visibility": "private", "transparency": "opaque",
            "extendedProperties": {"private": {"lectroBooking": row["event_id"]}}}


def _our_event(event, identity):
    try:
        marker = event["extendedProperties"]["private"]["lectroBooking"]
    except (TypeError, KeyError):
        return False
    return event.get("id") == identity and event.get("status") != "cancelled" and marker == identity


def _event_times(event):
    try:
        times = tuple(datetime.fromisoformat(event[k]["dateTime"]) for k in ("start", "end"))
        if any(value.utcoffset() is None for value in times):
            raise ValueError
        return times
    except (KeyError, TypeError, ValueError, OverflowError):
        raise _Failure() from None


def _save_event(token, calendar_id, row, sem, before_write):
    path = "/" + quote(calendar_id, safe="") + "/events"
    identity = row["event_id"]
    url = path + "/" + identity
    payload = _event(sem, row)
    desired = _event_times(payload)
    fields = "id,htmlLink,status,etag,start,end,extendedProperties"
    if not row["url"]:
        before_write()
        try:
            event = _api(token, "POST", path, {"id": identity, **payload}, fields=fields, sendUpdates="none")
            return _event_link(event, identity, desired)
        except _Failure as error:
            if error.code != 409:
                raise
            # A previous POST succeeded but its response never reached us.
    event = _api(token, "GET", url, fields=fields)
    if not _our_event(event, identity) or not event.get("etag"):
        raise CalendarError(409, "Исходная бронь недоступна. Проверьте событие в календаре Lectro.")
    if _event_times(event) != desired:
        # Keep personal notes and notification choices on a move.
        before_write()
        event = _api(token, "PATCH", url, {k: payload[k] for k in ("start", "end")},
                     etag=event["etag"], fields=fields, sendUpdates="none")
    return _event_link(event, identity, desired)


def _event_link(event, identity, desired):
    url = event.get("htmlLink")
    if (not _our_event(event, identity) or _event_times(event) != desired or not isinstance(url, str) or
            not re.fullmatch(r"https://(?:www|calendar)\.google\.com/calendar/[^\s]+", url)):
        raise _Failure()
    return url


def _problem(code):
    if code in (401, 403, 404):
        return CalendarError(502, "Выберите тот же аккаунт Google и разрешите доступ к календарю Lectro.")
    if code in (410, 412):
        return CalendarError(409, "Событие изменилось в Google. Проверьте календарь и повторите выбор.")
    if code == 429:
        return CalendarError(503, "Google временно ограничил запросы. Повторите через минуту.")
    return CalendarError(502, "Нет подтверждения от Google. Повторите запрос в том же аккаунте.")


def _pending(db, digest, now):
    row = db.execute("SELECT * FROM calendar_bookings WHERE ticket_hash=? AND expires_at>?",
                     (digest, int(now.timestamp()))).fetchone()
    if not row:
        raise CalendarError(410, _EXPIRED)
    user, key = row["user_id"], row["seminar_key"]
    sem = _seminar(db, user, key, now)
    if _version(sem) != row["seminar_version"]:
        raise CalendarError(409, _CHANGED)
    start, end = _instant(row["proposed_start"]), _instant(row["proposed_end"])
    _validate(db, user, sem, start, end, now)
    profile = db.execute("SELECT * FROM calendar_profiles WHERE user_id=?", (user,)).fetchone()
    return row, sem, start, end, profile


def connect(store, data, now):
    """Preview or redeem a scoped, expiring ticket in the external browser."""
    began = monotonic()
    ticket, token = data.get("ticket"), data.get("access_token")
    if not isinstance(ticket, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", ticket):
        raise CalendarError(400, "Выберите время подготовки в Lectro.")
    if token is not None and (not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,4096}", token)):
        raise CalendarError(400, "Повторите вход в Google.")
    client_id = _client_id()
    stamp = int(now.timestamp())
    digest = sha256(ticket.encode()).hexdigest()
    lease = secrets.token_hex(16)
    with closing(_database(store)) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            row, sem, start, end, profile = _pending(db, digest, now)
            user = row["user_id"]
            if token is None:
                return {"client_id": client_id, "course": _text(sem["course"]), "seminar_at": sem["starts_at"],
                        "moving": bool(row["url"]), "uncertain": bool(profile["creating"]),
                        "linked": bool(profile["calendar_id"]), **_handoff(sem, start, end, bool(row["url"]))}
            if profile["busy_until"] > stamp:
                raise CalendarError(409, _BUSY)
            db.execute("UPDATE calendar_profiles SET lease=?,busy_until=? WHERE user_id=?", (lease, stamp+60, user))
            if profile["creating"] and data.get("confirm_new_calendar") is True and not data.get("calendar_id"):
                db.execute("UPDATE calendar_profiles SET creating=0 WHERE user_id=?", (user,))
                profile = db.execute("SELECT * FROM calendar_profiles WHERE user_id=?", (user,)).fetchone()
        def before_write():
            # A class, group or ticket can change while waiting for calendars.insert
            # or events.get. End the short snapshot before sending anything to Google.
            current = now + timedelta(seconds=monotonic()-began)
            with db:
                db.execute("BEGIN")
                *_, owner = _pending(db, digest, current)
                if owner["lease"] != lease or owner["busy_until"] <= current.timestamp():
                    raise CalendarError(409, _BUSY)

        job = row["event_id"][:10]
        try:
            calendar_id = _calendar(db, user, profile, token, data.get("calendar_id"), lease)
            event_url = _save_event(token, calendar_id, row, sem, before_write)
            with db:
                updated = db.execute("""UPDATE calendar_bookings SET starts_at=proposed_start, ends_at=proposed_end,
                    ticket_hash=NULL, expires_at=NULL, url=? WHERE ticket_hash=? AND EXISTS(
                    SELECT 1 FROM calendar_profiles WHERE user_id=? AND lease=?)""", (event_url, digest, user, lease))
                if not updated.rowcount:
                    raise CalendarError(409, _EXPIRED)
            LOG.info("Подготовка %s: %s", job, "перенесена" if row["url"] else "забронирована")
            return {"url": event_url, **_times(start, end)}
        except _Failure as error:
            LOG.warning("Подготовка %s: Google HTTP %s", job, error.code or "нет ответа")
            raise _problem(error.code) from None
        finally:
            with db:
                db.execute("UPDATE calendar_profiles SET lease=NULL,busy_until=0 WHERE user_id=? AND lease=?",
                           (user, lease))
