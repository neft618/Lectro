"""Send a private preparation reminder for the first applicable seminar after a missed lecture."""

import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .bot import TelegramError
from .database import connect_database
from .schedule import MOSCOW
from .storage import _utc


LOG = logging.getLogger('lectro')
WINDOW = timedelta(hours=72)
_SCHEMA = '''CREATE TABLE IF NOT EXISTS preparation_reminders (
    user_id INTEGER NOT NULL,
    lecture_key TEXT NOT NULL,
    seminar_key TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('sending','sent','failed','unknown','retry')),
    claimed_at TEXT NOT NULL,
    sent_at TEXT,
    retry_at TEXT,
    PRIMARY KEY (user_id, lecture_key, seminar_key)
)'''

# Selecting the seminar relative to the lecture before applying the reminder
# window prevents an old absence from rolling forward to each subsequent seminar.
_DUE = '''SELECT m.user_id, l.lesson_key AS lecture_key, l.title, l.course,
                 sem.lesson_key AS seminar_key, sem.starts_at
          FROM lesson_marks m
          JOIN lessons l ON l.lesson_key=m.lesson_key AND l.active=1 AND l.kind='lecture'
          JOIN subscriptions s ON s.user_id=m.user_id AND s.course=l.course AND s.active=1
              AND (l.group_id IS NULL OR l.group_id=s.group_id)
          JOIN lessons sem ON sem.lesson_key=(
              SELECT c.lesson_key FROM lessons c
              WHERE c.active=1 AND c.course=l.course AND c.kind='seminar' AND c.starts_at>=l.ends_at
                AND (c.group_id IS NULL OR c.group_id=s.group_id)
              ORDER BY c.starts_at, (c.group_id IS NULL), c.lesson_key LIMIT 1)
          LEFT JOIN preparation_reminders r ON r.user_id=m.user_id AND r.lecture_key=l.lesson_key
              AND r.seminar_key=sem.lesson_key
          WHERE m.attended=0 AND l.ends_at<=? AND sem.starts_at>? AND sem.starts_at<=?
            AND NOT EXISTS (SELECT 1 FROM preparation_done d WHERE d.user_id=m.user_id AND d.lesson_key=l.lesson_key)
            AND (r.status IS NULL OR r.status='retry')
          ORDER BY sem.starts_at, m.user_id, l.lesson_key LIMIT 1'''


def _claim(db, now):
    instant = _utc(now)
    with db:
        db.execute('BEGIN IMMEDIATE')
        # An explicit Telegram rate limit applies to all preparation messages.
        if db.execute("SELECT 1 FROM preparation_reminders WHERE status='retry' AND retry_at>? LIMIT 1",
                      (instant,)).fetchone():
            return None
        row = db.execute(_DUE, (instant, instant, _utc(now + WINDOW))).fetchone()
        if row:
            db.execute('''INSERT INTO preparation_reminders(user_id,lecture_key,seminar_key,status,claimed_at)
                          VALUES (?,?,?,'sending',?) ON CONFLICT(user_id,lecture_key,seminar_key) DO UPDATE SET
                          status='sending', claimed_at=excluded.claimed_at, retry_at=NULL''',
                       (row['user_id'], row['lecture_key'], row['seminar_key'], instant))
        return row


def send_due_preparation(db_path, telegram, web_url, now: datetime) -> None:
    """Send at most one due reminder per tick. No claim is retried after ambiguous delivery."""
    if not web_url:
        return
    try:
        base = urlsplit(web_url)
        if base.scheme != 'https' or not base.hostname or base.username is not None or base.password is not None:
            return
        params = [(k, v) for k, v in parse_qsl(base.query, keep_blank_values=True) if k not in ('view', 'lesson', 'rid')]
        # Keep write locks short; a busy DB delays reminders until the next bot tick.
        with closing(connect_database(db_path, timeout=0.25)) as db:
            db.row_factory = sqlite3.Row
            db.execute(_SCHEMA)
            row = _claim(db, now)
            if row is None:
                return
            receipt = telegram.preparation_link_id(row['user_id'], row['lecture_key'], row['seminar_key'])
            query = urlencode([*params, ('view', 'prep'), ('lesson', row['lecture_key']), ('rid', receipt)])
            url = urlunsplit((base.scheme, base.netloc, base.path, query, ''))
            start = datetime.fromisoformat(row['starts_at']).astimezone(MOSCOW).strftime('%d.%m, %H:%M')
            lecture = row['title'][:600]
            course = row['course'][:400]
            name = lecture if lecture == course else f'{course} — {lecture}'
            message = (f'Вы отметили пропуск лекции «{name}». Ближайший к этой лекции семинар '
                       f'пройдёт {start} МСК. Откройте материалы для подготовки.')
            buttons = [[{'text': 'Открыть подготовку', 'web_app': {'url': url}}]]
            sent_at = retry_at = None
            try:
                telegram.send_message(row['user_id'], message, buttons)
            except TelegramError as error:
                if error.code == 429:
                    status = 'retry'
                    retry_at = _utc(now + timedelta(seconds=max(1, error.retry_after or 30)))
                elif error.code is not None and 400 <= error.code < 500:
                    status = 'failed'
                else:
                    status = 'unknown'
                LOG.warning('Напоминание о подготовке: %s, код Telegram %s', status, error.code)
            except OSError:
                # Transport cutoff may happen after Telegram already accepted the message.
                status = 'unknown'
                LOG.warning('Не удалось подтвердить доставку напоминания о подготовке')
            else:
                status = 'sent'
                sent_at = _utc(now)
            with db:
                db.execute('''UPDATE preparation_reminders SET status=?, sent_at=?, retry_at=?
                              WHERE user_id=? AND lecture_key=? AND seminar_key=? AND status='sending' ''',
                           (status, sent_at, retry_at, row['user_id'], row['lecture_key'], row['seminar_key']))
    except (sqlite3.Error, ValueError, OverflowError) as error:
        # The attendance bot must continue even if its optional reminder worker fails.
        LOG.warning('Подготовка временно недоступна (%s)', type(error).__name__)
