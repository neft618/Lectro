import argparse
import logging
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from .bot import Telegram, TelegramError, TelegramProxyError, handle_update, telegram_message_date
from .class_reminders import dispatch_class_reminders
from .deadlines import refresh_deadlines
from .lecture_links import refresh_lecture_links
from .preparation import send_due_preparation
from .schedule import DEFAULT_SCHEDULE_URL, fetch_schedule
from .storage import Store


LOG = logging.getLogger("lectro")
SYNC_INTERVAL = 10 * 60
SYNC_RETRY = 60
MAX_SCHEDULE_AGE = 60 * 60
SOURCE_INTERVAL = 60 * 60
SOURCE_RETRY = 60
PREPARATION_INTERVAL = 5
CLASS_REMINDER_INTERVAL = 5


def utc_now():
    return datetime.now(timezone.utc)


def sync_schedule(store, url):
    now = utc_now()
    lessons = fetch_schedule(url, now)
    store.replace_schedule(lessons, now)
    return lessons


class SourceRefresh:
    """Keep one download in flight and retain the last snapshot on failure."""

    def __init__(self, label, fetch):
        self.label = label
        self.fetch = fetch
        self.future = None
        self.next_at = 0.0
        self.retry_delay = SOURCE_RETRY

    def tick(self, executor, db_path, tick):
        if self.future is not None and self.future.done():
            try:
                count = self.future.result()
            except (OSError, ValueError, sqlite3.Error) as error:
                LOG.warning("%s: ошибка обновления (%s), повтор через %d с.",
                            self.label, type(error).__name__, self.retry_delay)
                self.next_at = tick + self.retry_delay
                self.retry_delay = min(self.retry_delay * 2, SOURCE_INTERVAL)
            else:
                LOG.info("%s: обновлено записей %d", self.label, count)
                self.next_at = tick + SOURCE_INTERVAL
                self.retry_delay = SOURCE_RETRY
            self.future = None
        if self.future is None and tick >= self.next_at:
            self.future = executor.submit(self.fetch, db_path, utc_now())


class BackgroundJobs:
    """Keep source downloads and reminder delivery out of the Telegram update loop."""

    def __init__(self, executor, db_path, reminder_telegram, web_url, *, store=None, class_telegram=None):
        self.executor = executor
        self.db_path = db_path
        self.telegram = reminder_telegram
        self.web_url = web_url
        self.store = store
        self.class_telegram = class_telegram
        self.sources = [SourceRefresh("Дедлайны", refresh_deadlines), SourceRefresh("Лекции", refresh_lecture_links)]
        self.preparation = None
        self.next_preparation = 0.0
        self.classes = None
        self.next_classes = 0.0
        self.telegram_not_before = 0.0

    def tick(self, fresh_until=None):
        tick = time.monotonic()
        for source in self.sources:
            source.tick(self.executor, self.db_path, tick)

        if self.classes is not None and self.classes.done():
            try:
                self.classes.result()
            except (TelegramError, OSError, ValueError, sqlite3.Error) as error:
                LOG.warning("Не удалось обработать напоминания перед занятиями (%s)", type(error).__name__)
            self.classes = None
        if tick < self.telegram_not_before:
            fresh_until = None
        if (self.store is not None and self.class_telegram is not None and self.classes is None
                and fresh_until is not None and self.next_classes <= tick < fresh_until):
            self.classes = self.executor.submit(self._send_classes, fresh_until)
            self.next_classes = tick + CLASS_REMINDER_INTERVAL

        if self.preparation is not None and self.preparation.done():
            try:
                self.preparation.result()
            except (TelegramError, OSError, ValueError, sqlite3.Error) as error:
                LOG.warning("Не удалось обработать напоминание (%s)", type(error).__name__)
            self.preparation = None
            self.next_preparation = tick + PREPARATION_INTERVAL
        if (self.web_url and self.preparation is None and fresh_until is not None
                and self.next_preparation <= tick < fresh_until):
            self.preparation = self.executor.submit(self._send_preparation, fresh_until)

    def _send_preparation(self, fresh_until):
        if self.telegram_not_before <= time.monotonic() < fresh_until:
            send_due_preparation(self.db_path, self.telegram, self.web_url, utc_now())

    def _send_classes(self, fresh_until):
        if not self.telegram_not_before <= time.monotonic() < fresh_until:
            return
        delay = dispatch_class_reminders(self.store, self.class_telegram, self.web_url,
                                         fresh_until=fresh_until, clock=utc_now, monotonic=time.monotonic)
        if delay:
            # One class worker writes this deadline. Other send paths read it before starting a batch.
            self.telegram_not_before = time.monotonic() + delay


def dispatch_polls(store, telegram, now, limit=20):
    """Reserve each question immediately before sending. Return a rate-limit delay."""
    for _ in range(limit):
        polls = store.claim_polls(now, limit=1)
        if not polls:
            break
        poll = polls[0]
        try:
            message = telegram.send_poll(poll)
        except TelegramError as error:
            if error.code == 429:
                # Telegram explicitly rejected the request. It is safe to retry.
                store.finish_poll(poll.id, "retry")
                return max(1, error.retry_after or 30)
            if error.code == 401:
                store.finish_poll(poll.id, "retry")
                raise
            if error.code == 403:
                store.unsubscribe(poll.user_id)
            known_rejection = error.code is not None and 400 <= error.code < 500
            status = "failed" if known_rejection else "unknown"
            store.finish_poll(poll.id, status)
            LOG.warning("Вопрос %d: результат %s, код Telegram %s", poll.id, status, error.code)
        else:
            store.finish_poll(poll.id, "sent", sent_at=telegram_message_date(message))
    return 0


def process_updates(store, telegram, updates):
    for update in updates:
        try:
            handle_update(update, telegram, store, utc_now())
        except TelegramError as error:
            if error.code is None or error.code >= 500 or error.code in {401, 409, 429}:
                raise
            # A deleted message or expired callback must not block later updates.
            LOG.warning("Telegram отклонил ответ на обновление %s, код %s",
                        update["update_id"], error.code)
        store.set_offset(update["update_id"] + 1)


def run(store, telegram, url, background=None):
    next_sync = 0.0
    last_sync = None
    next_dispatch = 0.0
    polling_started = False
    while True:
        if time.monotonic() >= next_sync:
            try:
                lessons = sync_schedule(store, url)
            except (OSError, ValueError, sqlite3.Error) as error:
                LOG.warning("Не удалось обновить расписание (%s). Повтор через минуту.",
                            type(error).__name__)
                next_sync = time.monotonic() + SYNC_RETRY
            else:
                LOG.info("Расписание обновлено, занятий: %d, со ссылкой на пару: %d",
                         len(lessons), sum(bool(lesson.join_url) for lesson in lessons))
                last_sync = time.monotonic()
                next_sync = last_sync + SYNC_INTERVAL

        if background is not None:
            fresh_until = None
            if polling_started and last_sync is not None and time.monotonic() >= next_dispatch:
                fresh_until = last_sync + MAX_SCHEDULE_AGE
            background.tick(fresh_until)
        try:
            updates = telegram.get_updates(store.get_offset(), timeout=10)
            if not polling_started:
                LOG.info("Telegram подтвердил получение обновлений через long polling.")
                polling_started = True
            process_updates(store, telegram, updates)
            tick = time.monotonic()
            if background is not None:
                next_dispatch = max(next_dispatch, background.telegram_not_before)
            if last_sync is not None and tick - last_sync < MAX_SCHEDULE_AGE and tick >= next_dispatch:
                delay = dispatch_polls(store, telegram, utc_now())
                next_dispatch = time.monotonic() + delay
        except TelegramError as error:
            if error.code == 401:
                LOG.error("Telegram отклонил токен. Проверьте TELEGRAM_BOT_TOKEN.")
                return 1
            if error.code == 409:
                LOG.error("Получение обновлений занято. Проверьте webhook и другие экземпляры бота.")
                return 1
            polling_started = False
            delay = max(1, error.retry_after or 5)
            LOG.warning("Telegram временно недоступен, код %s. Повтор через %d с.", error.code, delay)
            time.sleep(delay)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Lectro — учёт посещаемости через Telegram")
    parser.add_argument("command", nargs="?", choices=("run", "sync"), default="run",
                        help="run — запустить бота; sync — один раз загрузить расписание")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if args.command == "run" and not token:
        parser.exit(2, "Для запуска задайте TELEGRAM_BOT_TOKEN в окружении. Для проверки расписания используйте sync.\n")
    db_path = Path(os.environ.get("LECTRO_DB", "data/lectro.sqlite3"))
    url = os.environ.get("LECTRO_SCHEDULE_URL") or DEFAULT_SCHEDULE_URL
    try:
        store = Store(str(db_path))
        if args.command == "sync":
            lessons = sync_schedule(store, url)
            print(f"Занятий с указанным временем: {len(lessons)}. Предметов: {len(store.courses())}.")
            for course in store.courses():
                groups = ", ".join(str(group) for group in store.groups_for_course(course))
                print(f"  {course} — " + (f"группы {groups}" if groups else "общие занятия"))
            return 0
        proxy = os.environ.get("LECTRO_TELEGRAM_PROXY") or None
        telegram = Telegram(token, proxy_url=proxy)
        # urllib openers are not shared across threads. At most one future of each
        # kind is submitted, so requests cannot pile up while an endpoint is slow.
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="lectro") as executor:
            jobs = BackgroundJobs(executor, db_path, Telegram(token, proxy_url=proxy),
                                  os.environ.get("LECTRO_MINIAPP_URL", ""),
                                  store=store, class_telegram=Telegram(token, proxy_url=proxy))
            return run(store, telegram, url, jobs)
    except KeyboardInterrupt:
        return 0
    except TelegramProxyError as error:
        LOG.error("%s", error)
        return 1
    except (OSError, ValueError, sqlite3.Error) as error:
        LOG.error("Ошибка источника или базы данных: %s", type(error).__name__)
        return 1
