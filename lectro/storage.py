"""SQLite persistence for subscriptions, schedule revisions and attendance polls."""

import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from .database import connect_database

if TYPE_CHECKING:
    from .schedule import Lesson


POLL_DELAY = timedelta(minutes=5)
CATCH_UP = timedelta(hours=6)


def _utc(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError('A timezone-aware timestamp is required')
    return value.astimezone(timezone.utc).isoformat(timespec='microseconds')


@dataclass(frozen=True)
class Poll:
    id: int
    user_id: int
    course: str
    title: str
    kind: str
    ends_at: datetime


_SCHEMA = '''
CREATE TABLE IF NOT EXISTS lessons (
    lesson_key TEXT PRIMARY KEY,
    course TEXT NOT NULL,
    title TEXT NOT NULL,
    kind TEXT NOT NULL,
    group_id INTEGER,
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    active INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    join_url TEXT
);
CREATE INDEX IF NOT EXISTS ix_lessons_due ON lessons (active, ends_at);
CREATE INDEX IF NOT EXISTS ix_lessons_start ON lessons (active, starts_at);
CREATE TABLE IF NOT EXISTS subscriptions (
    user_id INTEGER NOT NULL,
    course TEXT NOT NULL,
    group_id INTEGER NOT NULL,
    since TEXT NOT NULL,
    active INTEGER NOT NULL,
    PRIMARY KEY (user_id, course)
);
CREATE TABLE IF NOT EXISTS class_reminder_settings (
    user_id INTEGER PRIMARY KEY,
    enabled INTEGER NOT NULL CHECK(enabled IN (0,1))
);
CREATE TABLE IF NOT EXISTS class_reminders (
    user_id INTEGER NOT NULL,
    lesson_key TEXT NOT NULL REFERENCES lessons(lesson_key),
    status TEXT NOT NULL CHECK(status IN ('sending','sent','failed','unknown','retry')),
    claimed_at TEXT NOT NULL,
    sent_at TEXT,
    retry_at TEXT,
    PRIMARY KEY (user_id, lesson_key)
);
CREATE INDEX IF NOT EXISTS ix_class_reminders_retry ON class_reminders (retry_at) WHERE status='retry';
CREATE TABLE IF NOT EXISTS polls (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    course TEXT NOT NULL,
    lesson_key TEXT NOT NULL REFERENCES lessons(lesson_key),
    revision INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('sending','sent','failed','unknown','retry','cancelled')),
    UNIQUE(user_id, lesson_key, revision),
    FOREIGN KEY(user_id, course) REFERENCES subscriptions(user_id, course)
);
CREATE INDEX IF NOT EXISTS ix_polls_lesson ON polls (lesson_key, revision);
CREATE TABLE IF NOT EXISTS attendance (
    poll_id INTEGER PRIMARY KEY REFERENCES polls(id),
    attended INTEGER NOT NULL CHECK(attended IN (0,1)),
    answered_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS preparation_done (
    user_id INTEGER NOT NULL,
    lesson_key TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    PRIMARY KEY (user_id, lesson_key),
    FOREIGN KEY (user_id, lesson_key) REFERENCES lesson_marks(user_id, lesson_key) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS bot_state (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
'''


_LESSON_FIELDS = """l.lesson_key AS key, l.course, l.title, l.kind, l.group_id,
                    l.starts_at, l.ends_at, l.revision"""
_PERSONAL_SCOPE = """
    FROM lessons l
    JOIN subscriptions s ON s.course=l.course AND s.active=1
        AND (l.group_id IS NULL OR l.group_id=s.group_id)
    LEFT JOIN lesson_marks m ON m.lesson_key=l.lesson_key AND m.user_id=s.user_id
    WHERE l.active=1 AND s.user_id=?
"""
_PERSONAL_LESSONS = f"SELECT {_LESSON_FIELDS}, l.join_url, m.attended {_PERSONAL_SCOPE}"
_PREVIEW_LESSONS = f"""SELECT {_LESSON_FIELDS}, NULL AS join_url, NULL AS attended FROM lessons l
    WHERE l.active=1 AND (l.group_id=1 OR (l.group_id IS NULL AND l.kind='lecture'))"""


def _lesson_dicts(rows) -> list[dict]:
    lessons = []
    for row in rows:
        lesson = dict(row)
        if lesson['attended'] is not None:
            lesson['attended'] = bool(lesson['attended'])
        if 'prepared' in lesson:
            lesson['prepared'] = bool(lesson['prepared'])
        lessons.append(lesson)
    return lessons


def _catalog(db, selections: dict[str, int] | None) -> list[dict]:
    """The public preview only selects common classes and group 1."""
    courses = {}
    rows = db.execute("""SELECT DISTINCT course, group_id FROM lessons WHERE active=1
                         ORDER BY course, group_id""")
    for row in rows:
        name, group = row['course'], row['group_id']
        if name not in courses:
            selected = 0 if selections is None else selections.get(name)
            courses[name] = {'name': name, 'groups': [], 'selected': selected}
        if group is not None:
            courses[name]['groups'].append(group)
            if selections is None and group == 1:
                courses[name]['selected'] = 1
    return list(courses.values())


def _window(start: datetime, end: datetime) -> tuple[str, str]:
    start_at, end_at = _utc(start), _utc(end)
    if start_at >= end_at:
        raise ValueError('Конец диапазона должен быть позже начала')
    return start_at, end_at


def _migrate_users(db) -> None:
    tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'users' in tables:
        return
    db.execute('CREATE TABLE users (user_id INTEGER PRIMARY KEY CHECK(user_id > 0))')
    for table in ('subscriptions', 'class_reminder_settings', 'class_reminders', 'polls',
                  'lesson_marks', 'preparation_done', 'preparation_reminders', 'preparation_opens'):
        if table in tables:
            db.execute(f'INSERT OR IGNORE INTO users SELECT user_id FROM {table} WHERE user_id > 0')
    # Older bot/web processes can keep writing these preferences during a rolling update.
    for table in ('subscriptions', 'class_reminder_settings'):
        db.execute(f'''CREATE TRIGGER register_user_from_{table} AFTER INSERT ON {table} BEGIN
            INSERT INTO users(user_id) VALUES(NEW.user_id) ON CONFLICT(user_id) DO NOTHING;
        END''')


def _migrate_daily_metrics(db) -> None:
    # Install the triggers after legacy backfills. Existing records keep NULL
    # when the original day is unknown, even when a student visits again.
    clock = "strftime('%Y-%m-%dT%H:%M:%f000+00:00','now')"
    if not any(row["name"] == "first_seen_at" for row in db.execute("PRAGMA table_info(users)")):
        db.execute("ALTER TABLE users ADD COLUMN first_seen_at TEXT")
        db.execute(f"""CREATE TRIGGER date_first_registration AFTER INSERT ON users
                       WHEN NEW.first_seen_at IS NULL BEGIN
                           UPDATE users SET first_seen_at={clock} WHERE user_id=NEW.user_id;
                       END""")
        db.execute("CREATE INDEX ix_users_first_seen ON users(first_seen_at)")
    if not any(row["name"] == "sent_at" for row in db.execute("PRAGMA table_info(polls)")):
        db.execute("ALTER TABLE polls ADD COLUMN sent_at TEXT")
        # A previous-version polling process can still complete an in-flight send.
        db.execute(f"""CREATE TRIGGER date_sent_poll AFTER UPDATE OF status ON polls
                       WHEN NEW.status='sent' AND OLD.status!='sent' AND NEW.sent_at IS NULL BEGIN
                           UPDATE polls SET sent_at={clock} WHERE id=NEW.id;
                       END""")
        db.execute("CREATE INDEX ix_polls_sent_at ON polls(sent_at) WHERE delivery_confirmed=1")


class Store:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._db = connect_database(path, isolation_level=None, check_same_thread=False, timeout=10)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute('PRAGMA foreign_keys=ON')
            # Changing journal mode can return SQLITE_BUSY immediately when two
            # processes both open the same fresh, rollback-journal database.
            deadline = time.monotonic() + 10
            while True:
                try:
                    self._db.execute('PRAGMA journal_mode=WAL').fetchone()
                    break
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
            self._db.executescript(_SCHEMA)
            self._migrate()
        except BaseException:
            self._db.close()
            raise

    def _migrate(self) -> None:
        # All DDL and the backfill commit together. The original poll answers
        # stay intact as a record of what the student answered in the chat.
        with self._transaction() as db:
            _migrate_users(db)
            if not any(row["name"] == "delivery_confirmed" for row in db.execute("PRAGMA table_info(polls)")):
                # Cancellation invalidates the keyboard, but must not erase a
                # confirmed send. Historical cancelled rows without an answer
                # have no reliable delivery evidence.
                db.execute("""ALTER TABLE polls ADD COLUMN delivery_confirmed INTEGER NOT NULL
                              DEFAULT 0 CHECK(delivery_confirmed IN (0,1))""")
                db.execute("""UPDATE polls SET delivery_confirmed=1 WHERE status='sent'
                              OR id IN (SELECT poll_id FROM attendance)""")
                db.execute("""CREATE TRIGGER confirm_sent_poll AFTER UPDATE OF status ON polls
                              WHEN NEW.status='sent' AND NEW.delivery_confirmed=0 BEGIN
                                  UPDATE polls SET delivery_confirmed=1 WHERE id=NEW.id;
                              END""")
                db.execute("""CREATE TRIGGER confirm_answered_poll AFTER INSERT ON attendance BEGIN
                                  UPDATE polls SET delivery_confirmed=1
                                  WHERE id=NEW.poll_id AND delivery_confirmed=0;
                              END""")
            _migrate_daily_metrics(db)
            if not any(row["name"] == "join_url" for row in db.execute("PRAGMA table_info(lessons)")):
                db.execute("ALTER TABLE lessons ADD COLUMN join_url TEXT")
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lesson_marks'").fetchone():
                return
            db.execute('''CREATE TABLE lesson_marks (
                user_id INTEGER NOT NULL,
                lesson_key TEXT NOT NULL REFERENCES lessons(lesson_key),
                attended INTEGER NOT NULL CHECK(attended IN (0,1)),
                answered_at TEXT NOT NULL,
                PRIMARY KEY(user_id, lesson_key)
            )''')
            db.execute('''INSERT OR IGNORE INTO lesson_marks(user_id, lesson_key, attended, answered_at)
                          SELECT p.user_id, p.lesson_key, a.attended, a.answered_at
                          FROM attendance a JOIN polls p ON p.id=a.poll_id
                          ORDER BY a.answered_at, p.id''')
            # Also captures an in-flight reply from a polling process started
            # before upgrade. Subsequent clicks cannot overwrite a web correction.
            db.execute('''CREATE TRIGGER mark_from_poll AFTER INSERT ON attendance BEGIN
                INSERT INTO lesson_marks(user_id, lesson_key, attended, answered_at)
                SELECT p.user_id, p.lesson_key, NEW.attended, NEW.answered_at FROM polls p WHERE p.id=NEW.poll_id
                ON CONFLICT(user_id, lesson_key) DO NOTHING;
            END''')

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _transaction(self, *, read_only: bool = False):
        with self._lock:
            self._db.execute('BEGIN' if read_only else 'BEGIN IMMEDIATE')
            try:
                yield self._db
                self._db.commit()
            except BaseException:
                self._db.rollback()
                raise

    def replace_schedule(self, lessons: list['Lesson'], now: datetime) -> None:
        """Apply one complete snapshot; preserved lesson keys retain their attendance history."""
        incoming = {}
        for lesson in lessons:
            if not lesson.key or lesson.key in incoming:
                raise ValueError('Schedule contains an empty or duplicate lesson key')
            starts, ends = _utc(lesson.starts_at), _utc(lesson.ends_at)
            if ends <= starts:
                raise ValueError('Lesson ends before its start')
            incoming[lesson.key] = (lesson.course, lesson.kind, lesson.group_id, starts, ends,
                                    lesson.title, getattr(lesson, 'join_url', None))

        with self._transaction() as db:
            current = {row['lesson_key']: row for row in db.execute('SELECT * FROM lessons')}
            for key, fields in incoming.items():
                previous = current.get(key)
                if previous is None:
                    db.execute('''INSERT INTO lessons (lesson_key,course,kind,group_id,starts_at,ends_at,title,join_url,active,revision)
                                  VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 1)''', (key, *fields))
                    continue
                old_fields = tuple(previous[c] for c in ('course', 'kind', 'group_id', 'starts_at', 'ends_at', 'title', 'join_url'))
                if previous['active'] and fields == old_fields:
                    continue
                # Changes to the title or the room do not invalidate existing attendance buttons.
                changed = not previous['active'] or fields[:5] != old_fields[:5]
                db.execute('''UPDATE lessons SET course=?, kind=?, group_id=?, starts_at=?, ends_at=?, title=?, join_url=?,
                              active=1, revision=revision+? WHERE lesson_key=?''', (*fields, int(changed), key))
                if changed:
                    db.execute("UPDATE polls SET status='cancelled' WHERE lesson_key=? AND revision=?",
                               (key, previous['revision']))
            for key in current.keys() - incoming.keys():
                if current[key]['active']:
                    db.execute('UPDATE lessons SET active=0 WHERE lesson_key=?', (key,))
                    db.execute("UPDATE polls SET status='cancelled' WHERE lesson_key=? AND revision=?",
                               (key, current[key]['revision']))

    def register_user(self, user_id: int) -> None:
        with self._lock:
            # A routine refresh for a known user only needs a read. Concurrent
            # first visits in web and bot are deduplicated by the primary key.
            if self._db.execute('SELECT 1 FROM users WHERE user_id=?', (user_id,)).fetchone() is None:
                self._db.execute('INSERT INTO users(user_id) VALUES(?) ON CONFLICT(user_id) DO NOTHING',
                                 (user_id,))

    def courses(self) -> list[str]:
        with self._lock:
            rows = self._db.execute('SELECT DISTINCT course FROM lessons WHERE active=1 ORDER BY course')
            return [row['course'] for row in rows]

    def groups_for_course(self, course: str) -> list[int]:
        with self._lock:
            rows = self._db.execute('''SELECT DISTINCT group_id FROM lessons WHERE active=1 AND course=?
                                       AND group_id IS NOT NULL ORDER BY group_id''', (course,))
            return [row['group_id'] for row in rows]

    def subscriptions(self, user_id: int) -> dict[str, int]:
        with self._lock:
            rows = self._db.execute('''SELECT course, group_id FROM subscriptions
                                       WHERE user_id=? AND active=1 ORDER BY course''', (user_id,))
            return {row['course']: row['group_id'] for row in rows}

    def class_reminders_enabled(self, user_id: int) -> bool:
        with self._lock:
            row = self._db.execute('SELECT enabled FROM class_reminder_settings WHERE user_id=?',
                                   (user_id,)).fetchone()
            return row is None or bool(row['enabled'])

    def set_class_reminders_enabled(self, user_id: int, enabled: bool) -> None:
        with self._transaction() as db:
            db.execute('''INSERT INTO class_reminder_settings (user_id, enabled) VALUES (?, ?)
                          ON CONFLICT(user_id) DO UPDATE SET enabled=excluded.enabled''',
                       (user_id, int(enabled)))

    def subscribe(self, user_id: int, course: str, group_id: int, now: datetime) -> None:
        since = _utc(now)
        with self._transaction() as db:
            valid = db.execute('''SELECT 1 FROM lessons WHERE active=1 AND course=?
                                   AND (?=0 OR group_id=?) LIMIT 1''', (course, group_id, group_id)).fetchone()
            if valid is None:
                raise ValueError('Недоступный предмет или группа')
            previous = db.execute('SELECT active, group_id FROM subscriptions WHERE user_id=? AND course=?',
                                  (user_id, course)).fetchone()
            if previous and previous['active'] and previous['group_id'] == group_id:
                return
            if previous:
                db.execute("UPDATE polls SET status='cancelled' WHERE user_id=? AND course=? AND status!='cancelled'",
                           (user_id, course))
            db.execute('''INSERT INTO subscriptions (user_id,course,group_id,since,active) VALUES (?,?,?,?,1)
                          ON CONFLICT(user_id,course) DO UPDATE SET group_id=excluded.group_id,
                          since=excluded.since, active=1''', (user_id, course, group_id, since))

    def unsubscribe(self, user_id: int, course: str | None = None) -> None:
        with self._transaction() as db:
            where = 'WHERE user_id=? AND (? IS NULL OR course=?)'
            args = (user_id, course, course)
            db.execute('UPDATE subscriptions SET active=0 ' + where, args)
            db.execute("UPDATE polls SET status='cancelled' " + where + " AND status!='cancelled'", args)

    def group_for(self, user_id: int, course: str) -> int | None:
        with self._lock:
            row = self._db.execute('''SELECT group_id FROM subscriptions
                                      WHERE user_id=? AND course=? AND active=1''', (user_id, course)).fetchone()
            return row['group_id'] if row else None

    def claim_polls(self, now: datetime, limit: int = 30) -> list[Poll]:
        if limit <= 0:
            return []
        latest_end = _utc(now - POLL_DELAY)
        earliest_end = _utc(now - POLL_DELAY - CATCH_UP)
        claimed = []
        with self._transaction() as db:
            rows = db.execute('''
                SELECT s.user_id, l.course, l.lesson_key, l.revision, l.title, l.kind, l.ends_at, p.id
                FROM lessons l JOIN subscriptions s ON s.course=l.course AND (l.group_id IS NULL OR l.group_id=s.group_id)
                LEFT JOIN polls p ON p.lesson_key=l.lesson_key AND p.revision=l.revision AND p.user_id=s.user_id
                WHERE l.active=1 AND s.active=1 AND l.ends_at BETWEEN ? AND ? AND l.ends_at >= s.since
                  AND NOT EXISTS (SELECT 1 FROM lesson_marks m
                                  WHERE m.user_id=s.user_id AND m.lesson_key=l.lesson_key)
                  AND (p.id IS NULL OR p.status='retry')
                ORDER BY l.ends_at, l.lesson_key, s.user_id LIMIT ?''', (earliest_end, latest_end, limit)).fetchall()
            for row in rows:
                poll_id = row['id']
                if poll_id is None:
                    poll_id = db.execute('''INSERT INTO polls (user_id,course,lesson_key,revision,status)
                                            VALUES (?,?,?,?,'sending')''',
                                         (row['user_id'], row['course'], row['lesson_key'], row['revision'])).lastrowid
                else:
                    db.execute("UPDATE polls SET status='sending' WHERE id=?", (poll_id,))
                claimed.append(Poll(poll_id, row['user_id'], row['course'], row['title'], row['kind'],
                                    datetime.fromisoformat(row['ends_at'])))
        return claimed

    def finish_poll(self, poll_id: int, status: str, sent_at: datetime | None = None) -> None:
        if status not in ('sent', 'failed', 'unknown', 'retry'):
            raise ValueError('Unknown delivery status')
        # If interrupted after claim, 'sending' remains unclaimed across restarts. Only a definite
        # rejection may be marked 'retry' by the sender. A late result cannot revive a cancelled poll.
        with self._transaction() as db:
            if status == 'sent':
                db.execute("""UPDATE polls SET delivery_confirmed=1, sent_at=COALESCE(sent_at, ?),
                              status=CASE WHEN status='sending' THEN 'sent' ELSE status END
                              WHERE id=? AND (status='sending' OR delivery_confirmed=0 OR (? AND sent_at IS NULL))""",
                           (_utc(sent_at or datetime.now(timezone.utc)), poll_id, sent_at is not None))
            else:
                db.execute("UPDATE polls SET status=? WHERE id=? AND status='sending'", (status, poll_id))

    def answer(self, user_id: int, poll_id: int, attended: bool, now: datetime,
               sent_at: datetime | None = None) -> str:
        with self._transaction() as db:
            row = db.execute('''SELECT m.attended AS answered FROM polls p
                JOIN lessons l ON l.lesson_key=p.lesson_key AND l.revision=p.revision
                JOIN subscriptions s ON s.user_id=p.user_id AND s.course=p.course
                LEFT JOIN lesson_marks m ON m.lesson_key=l.lesson_key AND m.user_id=p.user_id
                WHERE p.id=? AND p.user_id=? AND l.active=1 AND s.active=1
                  AND (l.group_id IS NULL OR l.group_id=s.group_id)
                  AND p.status IN ('sending','sent','unknown')''', (poll_id, user_id)).fetchone()
            if row is None:
                return 'unavailable'
            # Telegram includes the original message date on accessible callback
            # messages. A later button press can establish this missing send date.
            if sent_at is not None:
                db.execute("UPDATE polls SET sent_at=? WHERE id=? AND sent_at IS NULL", (_utc(sent_at), poll_id))
            if row['answered'] is not None:
                # The student may have marked this lesson in the Mini App before
                # pressing the Telegram button on an ambiguously delivered poll.
                db.execute("UPDATE polls SET delivery_confirmed=1 WHERE id=? AND delivery_confirmed=0", (poll_id,))
                return 'already'
            db.execute('INSERT INTO attendance (poll_id,attended,answered_at) VALUES (?,?,?)', (poll_id, int(attended), _utc(now)))
            return 'saved'

    def web_state(self, user_id: int, start: datetime, end: datetime) -> dict:
        start_at, end_at = _window(start, end)
        with self._transaction(read_only=True) as db:
            courses = _catalog(db, self.subscriptions(user_id))
            rows = db.execute(_PERSONAL_LESSONS + """
                AND l.starts_at>=? AND l.starts_at<? ORDER BY l.starts_at, l.course, l.lesson_key
            """, (user_id, start_at, end_at))
            return {'courses': courses, 'lessons': _lesson_dicts(rows)}

    def preview_state(self, start: datetime, end: datetime) -> dict:
        start_at, end_at = _window(start, end)
        with self._transaction(read_only=True) as db:
            courses = _catalog(db, None)
            rows = db.execute(_PREVIEW_LESSONS + """
                AND l.starts_at>=? AND l.starts_at<? ORDER BY l.starts_at, l.course, l.lesson_key
            """, (start_at, end_at))
            return {'courses': courses, 'lessons': _lesson_dicts(rows)}

    def next_lesson(self, user_id: int | None, now: datetime) -> dict | None:
        scope, params = (_PREVIEW_LESSONS, ()) if user_id is None else (_PERSONAL_LESSONS, (user_id,))
        with self._lock:
            rows = self._db.execute(scope + """
                AND l.ends_at>? ORDER BY l.starts_at, l.course, l.lesson_key LIMIT 1
            """, (*params, _utc(now)))
            return next(iter(_lesson_dicts(rows)), None)

    def missed_lessons(self, user_id: int, *, lectures_only: bool = False) -> list[dict]:
        # Some courses (notably Python) consist entirely of classes or seminars.
        # Only lecture reminders depend on the lesson kind.
        restriction = "AND l.kind='lecture'" if lectures_only else ""
        with self._lock:
            rows = self._db.execute(f"""SELECT {_LESSON_FIELDS}, NULL AS join_url, m.attended,
                EXISTS (SELECT 1 FROM preparation_done d
                        WHERE d.user_id=s.user_id AND d.lesson_key=l.lesson_key) AS prepared
                {_PERSONAL_SCOPE}
                AND m.attended=0 {restriction} ORDER BY l.starts_at DESC, l.lesson_key
            """, (user_id,))
            return _lesson_dicts(rows)

    def missed_lectures(self, user_id: int) -> list[dict]:
        return self.missed_lessons(user_id, lectures_only=True)

    def study_lesson(self, user_id: int, key: str) -> dict | None:
        """Only selected subjects and the student's own group. No meeting links."""
        with self._lock:
            row = self._db.execute(f"""SELECT {_LESSON_FIELDS}, s.group_id AS selected_group, m.attended
                {_PERSONAL_SCOPE} AND l.lesson_key=?""", (user_id, key)).fetchone()
            return dict(row) if row else None

    def study_seminars(self, user_id: int) -> dict[str, dict]:
        """Use the same first matching seminar as preparation reminders, even for past lessons."""
        with self._lock:
            rows = self._db.execute("""SELECT l.lesson_key, sem.starts_at, sem.group_id, sem.title
                FROM lessons l JOIN subscriptions s ON s.course=l.course AND s.active=1
                JOIN lessons sem ON sem.lesson_key=(
                    SELECT c.lesson_key FROM lessons c
                    WHERE c.active=1 AND c.course=l.course AND c.kind='seminar' AND c.starts_at>=l.ends_at
                        AND (c.group_id IS NULL OR c.group_id=s.group_id)
                    ORDER BY c.starts_at, (c.group_id IS NULL), c.lesson_key LIMIT 1)
                WHERE l.active=1 AND s.user_id=? AND (l.group_id IS NULL OR l.group_id=s.group_id)
                """, (user_id,))
            return {k: {"starts_at": start, "group_id": group, "title": title}
                    for k, start, group, title in rows}

    def set_prepared(self, user_id: int, key: str, now: datetime, *, lectures_only: bool = True) -> bool:
        restriction = "AND l.kind='lecture'" if lectures_only else ""
        with self._transaction() as db:
            row = db.execute("SELECT 1 " + _PERSONAL_SCOPE + f"""
                             AND l.lesson_key=? AND m.attended=0 {restriction}""",
                             (user_id, key)).fetchone()
            if row is None:
                return False
            db.execute("""INSERT INTO preparation_done(user_id,lesson_key,completed_at) VALUES (?,?,?)
                          ON CONFLICT(user_id,lesson_key) DO NOTHING""", (user_id, key, _utc(now)))
            return True

    def mark_lesson(self, user_id: int, lesson_key: str, revision: int, attended: bool,
                    expected: bool | None, now: datetime) -> str:
        # Manual catch-up covers ended lessons before the original subscription.
        # The 'since' boundary applies only to unsolicited Telegram questions.
        instant = _utc(now)
        with self._transaction() as db:
            row = db.execute(_PERSONAL_LESSONS + ' AND l.lesson_key=? AND l.ends_at<=?',
                             (user_id, lesson_key, instant)).fetchone()
            if row is None:
                return 'unavailable'
            if row['revision'] != revision:
                return 'conflict'
            current = None if row['attended'] is None else bool(row['attended'])
            if current == attended:
                return 'already'
            if current != expected:
                return 'conflict'
            db.execute("""INSERT INTO lesson_marks (user_id,lesson_key,attended,answered_at)
                          VALUES (?,?,?,?) ON CONFLICT(user_id,lesson_key) DO UPDATE SET
                          attended=excluded.attended, answered_at=excluded.answered_at""",
                       (user_id, lesson_key, int(attended), instant))
            if attended:
                db.execute("DELETE FROM preparation_done WHERE user_id=? AND lesson_key=?", (user_id, lesson_key))
            return 'saved'

    def get_offset(self) -> int | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM bot_state WHERE name='next_update_id'").fetchone()
            return row['value'] if row else None

    def set_offset(self, value: int) -> None:
        with self._transaction() as db:
            db.execute("""INSERT INTO bot_state (name,value) VALUES ('next_update_id',?)
                          ON CONFLICT(name) DO UPDATE SET value=excluded.value""", (value,))
