"""Project statistics and authenticated preparation reminder attribution."""

import hashlib
import hmac
import json
import re
from contextlib import closing
from datetime import datetime, time, timedelta

from .database import connect_database
from .schedule import MOSCOW
from .storage import _utc


WINDOW_DAYS = 30
_OPEN_SCHEMA = """CREATE TABLE IF NOT EXISTS preparation_opens (
    user_id INTEGER NOT NULL,
    lecture_key TEXT NOT NULL,
    seminar_key TEXT NOT NULL,
    opened_at TEXT NOT NULL,
    PRIMARY KEY (user_id, lecture_key, seminar_key)
)"""


def reminder_token(bot_token: str, user_id: int, lecture_key: str, seminar_key: str) -> str:
    """Bind the button to a single private message task without putting user IDs in URLs."""
    if not bot_token:
        raise ValueError("Для ссылки напоминания необходим токен бота")
    fields = json.dumps([user_id, lecture_key, seminar_key], ensure_ascii=False, separators=(",", ":"))
    return hmac.new(bot_token.encode(), b"Lectro/preparation/open/v1\0" + fields.encode(), hashlib.sha256).hexdigest()


def record_open(db_path, user_id: int, lecture_key: str, rid: str, bot_token: str, now: datetime) -> bool:
    """The HTTP layer supplies the verified Telegram identity and server-side clock."""
    if not bot_token or not isinstance(rid, str) or re.fullmatch(r"[a-f0-9]{64}", rid) is None:
        return False
    instant = _utc(now)
    with closing(connect_database(db_path, timeout=5)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='preparation_reminders'").fetchone():
            return False
        candidates = db.execute("""SELECT r.seminar_key FROM preparation_reminders r
            JOIN lessons s ON s.lesson_key=r.seminar_key
            WHERE r.user_id=? AND r.lecture_key=? AND r.status='sent'
              AND r.sent_at<=? AND s.starts_at>?""", (user_id, lecture_key, instant, instant))
        for (seminar_key,) in candidates:
            expected = reminder_token(bot_token, user_id, lecture_key, seminar_key)
            if hmac.compare_digest(expected, rid):
                db.execute(_OPEN_SCHEMA)
                db.execute("""INSERT INTO preparation_opens(user_id,lecture_key,seminar_key,opened_at)
                              VALUES(?,?,?,?) ON CONFLICT(user_id,lecture_key,seminar_key) DO NOTHING""",
                           (user_id, lecture_key, seminar_key, instant))
                return True
        return False


def _daily_activity(db, tables, now: datetime):
    today = now.astimezone(MOSCOW).date()
    start = today - timedelta(days=WINDOW_DAYS - 1)
    buckets = {}
    for offset in range(WINDOW_DAYS):
        day = (start + timedelta(days=offset)).isoformat()
        buckets[day] = {"date": day, "new_users": 0, "notifications": 0}
    undated = {"users": 0, "notifications": 0}

    sources = []
    if "users" in tables:
        sources.append("SELECT 'new_users' AS series, first_seen_at AS instant FROM users")
    if "polls" in tables:
        sources.append("SELECT 'notifications' AS series, sent_at AS instant FROM polls WHERE delivery_confirmed=1")
    for table in ("class_reminders", "preparation_reminders"):
        if table in tables:
            sources.append(f"""SELECT 'notifications' AS series, sent_at AS instant FROM {table}
                               WHERE status='sent' AND sent_at IS NOT NULL""")
    if sources:
        def moscow_date(instant):
            return datetime.fromisoformat(instant).astimezone(MOSCOW).date().isoformat() if instant else None

        db.create_function("moscow_date", 1, moscow_date, deterministic=True)
        first_instant = _utc(datetime.combine(start, time.min, tzinfo=MOSCOW))
        rows = db.execute(f"""SELECT series, moscow_date(instant) AS day, COUNT(*)
                              FROM ({" UNION ALL ".join(sources)})
                              WHERE instant IS NULL OR instant BETWEEN ? AND ?
                              GROUP BY series, day""", (first_instant, _utc(now)))
        for series, day, count in rows:
            if day is None:
                undated["users" if series == "new_users" else "notifications"] = count
            else:
                buckets[day][series] = count
    return list(buckets.values()), undated


def metrics(db_path, now: datetime) -> dict:
    """Read project totals and the 30-day preparation funnel from one snapshot."""
    since = _utc(now - timedelta(days=WINDOW_DAYS))
    until = _utc(now)
    sent = opened = prepared = 0
    users = subscribed = before_class = questions = preparation = marked = present = 0
    with closing(connect_database(db_path, timeout=5)) as db:
        db.execute("BEGIN")
        tables = {name for (name,) in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        daily, undated = _daily_activity(db, tables, now)
        if "users" in tables:
            users, = db.execute("SELECT COUNT(*) FROM users").fetchone()
        if "subscriptions" in tables:
            subscribed, = db.execute(
                "SELECT COUNT(DISTINCT user_id) FROM subscriptions WHERE active=1"
            ).fetchone()
        if "class_reminders" in tables:
            before_class, = db.execute(
                "SELECT COUNT(*) FROM class_reminders WHERE status='sent' AND sent_at<=?", (until,)
            ).fetchone()
        if "polls" in tables:
            questions, = db.execute("SELECT COUNT(*) FROM polls WHERE delivery_confirmed=1").fetchone()
        if "lesson_marks" in tables:
            marked, present = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(attended), 0) FROM lesson_marks"
            ).fetchone()
        if "preparation_reminders" in tables:
            preparation, = db.execute(
                "SELECT COUNT(*) FROM preparation_reminders WHERE status='sent' AND sent_at<=?", (until,)
            ).fetchone()
            # Opening this report never creates schemas or synthetic events.
            open_count, open_join = "0", ""
            if "preparation_opens" in tables:
                open_count = "COUNT(o.opened_at)"
                open_join = """LEFT JOIN preparation_opens o ON o.user_id=r.user_id
                    AND o.lecture_key=r.lecture_key AND o.seminar_key=r.seminar_key
                    AND o.opened_at>=r.sent_at AND o.opened_at<s.starts_at AND o.opened_at<=:until"""
            sent, opened, prepared = db.execute(f"""
                SELECT COUNT(*), {open_count}, COUNT(d.completed_at)
                FROM preparation_reminders r
                LEFT JOIN lessons s ON s.lesson_key=r.seminar_key
                {open_join}
                LEFT JOIN preparation_done d ON d.user_id=r.user_id AND d.lesson_key=r.lecture_key
                    AND d.completed_at>=r.sent_at AND d.completed_at<s.starts_at AND d.completed_at<=:until
                WHERE r.status='sent' AND r.sent_at>=:since AND r.sent_at<=:until
            """, {"since": since, "until": until}).fetchone()
    return {
        "daily": daily, "undated": undated,
        "users": {"total": users, "subscribed": subscribed},
        "notifications": {"total": before_class + questions + preparation, "before_class": before_class,
                          "attendance": questions, "preparation": preparation},
        "attendance": {"marked": marked, "present": present, "absent": marked - present},
        "days": WINDOW_DAYS, "sent": sent, "opened": opened, "prepared": prepared,
        "open_pct": round(100 * opened / sent, 1) if sent else None,
        "prepared_pct": round(100 * prepared / sent, 1) if sent else None,
    }
