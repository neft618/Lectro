"""Telegram transport and private-chat attendance interactions."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone
from http.client import HTTPException
from typing import TYPE_CHECKING
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from .storage import Poll, Store


MOSCOW = ZoneInfo("Europe/Moscow")
ATTENDANCE_BUTTON = re.compile(r"att:([1-9][0-9]{0,18}):([01])")
COURSE_BUTTON = re.compile(r"sub:([a-f0-9]{24})(?::(off|[0-9]{1,9}))?")
MENU_BUTTON = re.compile(r"courses:(0|[1-9][0-9]{0,5})")
COURSES_PER_PAGE = 10


class TelegramError(Exception):
    """A safe error for logging, without the token-bearing request URL."""

    def __init__(self, code: int | None = None, retry_after: int | None = None):
        self.code = code
        self.retry_after = retry_after
        super().__init__(f"Telegram API error ({code})" if code else "Telegram connection or response error")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TelegramProxyError(ValueError):
    def __init__(self):
        super().__init__("Для LECTRO_TELEGRAM_PROXY укажите адрес HTTP-прокси без логина и пароля.")


class Telegram:
    def __init__(self, token: str, proxy_url: str | None = None):
        self._token = token
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())
        self._proxy_host = None
        if proxy_url:
            try:
                proxy = urlsplit(proxy_url)
                host = proxy.hostname
                port = proxy.port
            except ValueError:
                raise TelegramProxyError() from None
            if (proxy.scheme != "http" or not host or port == 0 or proxy.path not in ("", "/")
                    or proxy.username is not None or proxy.query or proxy.fragment):
                raise TelegramProxyError()
            host = f"[{host}]" if ":" in host else host
            self._proxy_host = f"{host}:{port or 80}"

    def _call(self, method: str, payload: dict, timeout: int = 15):
        request = Request(
            f"https://api.telegram.org/bot{self._token}/{method}",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        if self._proxy_host:
            # Keep the application-layer Host on Telegram. urllib sends CONNECT to the
            # selected proxy and wraps the tunnel in TLS verified for api.telegram.org.
            request.add_unredirected_header("Host", request.host)
            request.set_proxy(self._proxy_host, "http")
        http_status = None
        try:
            try:
                response = self._opener.open(request, timeout=timeout)
            except HTTPError as exc:
                http_status = exc.code
                response = exc
            with response:
                result = json.load(response)
        except (OSError, URLError, HTTPException, ValueError):
            raise TelegramError(http_status) from None

        if not isinstance(result, dict):
            raise TelegramError(http_status)
        if http_status is not None or result.get("ok") is not True:
            code = result.get("error_code", http_status)
            parameters = result.get("parameters") or {}
            retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
            raise TelegramError(
                code if isinstance(code, int) else http_status,
                retry_after if isinstance(retry_after, int) and retry_after >= 0 else None,
            )
        if "result" not in result:
            raise TelegramError()
        return result["result"]

    def get_updates(self, offset: int | None, timeout: int = 15) -> list[dict]:
        payload = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        result = self._call("getUpdates", payload, timeout=timeout + 10)
        if not isinstance(result, list) or not all(isinstance(item, dict) for item in result):
            raise TelegramError()
        return result

    def preparation_link_id(self, user_id: int, lecture: str, seminar: str) -> str:
        from .analytics import reminder_token
        return reminder_token(self._token, user_id, lecture, seminar)

    def send_message(self, user_id: int, text: str, buttons: list | None = None):
        payload = {"chat_id": user_id, "text": text}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        return self._call("sendMessage", payload)

    def send_poll(self, poll: Poll):
        kind = {"lecture": "Лекция", "seminar": "Семинар"}.get(poll.kind, "Занятие")
        when = poll.ends_at.astimezone(MOSCOW).strftime("%d.%m.%Y, %H:%M")
        heading = poll.course[:500]
        if poll.title and poll.title != poll.course:
            heading += f"\n{poll.title[:1000]}"
        text = f"{heading}\n{kind} · окончание {when} МСК\n\nВы были на занятии?"
        return self.send_message(poll.user_id, text, [[
            {"text": "Был(а)", "callback_data": f"att:{poll.id}:1"},
            {"text": "Пропустил(а)", "callback_data": f"att:{poll.id}:0"},
        ]])

    def acknowledge(self, query_id: str, text: str):
        try:
            self._call("answerCallbackQuery", {"callback_query_id": query_id, "text": text})
        except TelegramError as exc:
            # A replayed query may have expired. Its persisted action still needs a visible result.
            if exc.code != 400:
                raise

    def edit_message(self, user_id: int, message_id: int, text: str | None = None, buttons: list | None = None):
        payload = {"chat_id": user_id, "message_id": message_id, "reply_markup": {"inline_keyboard": buttons or []}}
        method = "editMessageReplyMarkup"
        if text is not None:
            payload["text"] = text
            method = "editMessageText"
        try:
            self._call(method, payload)
        except TelegramError as exc:
            # Telegram rejects repeated edits and edits to deleted messages. The callback
            # notification and database update are sufficient in these two cases.
            if exc.code != 400:
                raise


def _course_key(course: str) -> str:
    # Telegram caps callback_data at 64 bytes. Course titles can span several lines.
    return hashlib.blake2s(course.encode("utf-8"), digest_size=12).hexdigest()


def _selection_label(group: int | None) -> str:
    if group is None:
        return "выкл."
    return f"группа {group}" if group else "только общие"


def _reminder_settings(enabled: bool):
    status = "включены" if enabled else "выключены"
    button = {"text": "Выключить напоминания" if enabled else "Включить напоминания",
              "callback_data": "settings:class:off" if enabled else "settings:class:on"}
    prompt = (f"Напоминания за 10 минут до начала пары {status} для всех выбранных предметов.\n\n"
              "При отключении вы по-прежнему будете получать вопросы о посещении и напоминания о подготовке.")
    return prompt, [[button], [{"text": "← К предметам", "callback_data": "courses:0"}]]


def _course_menu(store: Store, user_id: int, courses: list[str], page: int = 0):
    if not courses:
        return ("Предметы появятся после загрузки расписания. Откройте /group позже.\n"
                "Напоминания за 10 минут — /settings."), []
    selected = store.subscriptions(user_id)
    last_page = (len(courses) - 1) // COURSES_PER_PAGE
    page = min(page, last_page)
    start = COURSES_PER_PAGE * page
    buttons = [[{"text": f"{course} · {_selection_label(selected.get(course))}",
                 "callback_data": f"sub:{_course_key(course)}"}]
               for course in courses[start:start + COURSES_PER_PAGE]]
    navigation = []
    if page:
        navigation.append({"text": "← Назад", "callback_data": f"courses:{page - 1}"})
    if page < last_page:
        navigation.append({"text": "Далее →", "callback_data": f"courses:{page + 1}"})
    if navigation:
        buttons.append(navigation)
    buttons.append([{"text": "Напоминания за 10 минут", "callback_data": "settings:class"}])
    return ("Выберите предмет, затем свою учебную группу. Я могу напомнить за 10 минут до пары. "
            "После занятия я спрошу, были ли вы на нём.\n"
            "Изменить подписки — /group, отключить все — /stop."), buttons


def _subscription_button(query_id: str, user_id: int, message_id: int, value: str,
                         api: Telegram, store: Store, now: datetime) -> None:
    courses = store.courses()
    menu_match = MENU_BUTTON.fullmatch(value)
    if menu_match:
        api.acknowledge(query_id, "")
        text, buttons = _course_menu(store, user_id, courses, int(menu_match[1]))
        api.edit_message(user_id, message_id, text, buttons)
        return
    match = COURSE_BUTTON.fullmatch(value)
    choices = [c for c in courses if match and _course_key(c) == match[1]]
    if len(choices) != 1:
        api.acknowledge(query_id, "Предмет недоступен. Обновите список через /group.")
        return
    course = choices[0]
    key = match[1]
    group_ids = sorted({n for n in store.groups_for_course(course) if n > 0})
    group = store.group_for(user_id, course)
    action = match[2]
    if action == "off":
        store.unsubscribe(user_id, course)
        group = None
        notice = "Подписка на предмет отключена."
    elif action is not None:
        chosen = int(action)
        if chosen != 0 and chosen not in group_ids:
            api.acknowledge(query_id, "Этой группы больше нет в расписании. Откройте /group.")
            return
        if chosen != group:
            try:
                store.subscribe(user_id, course, chosen, now)
            except ValueError:
                api.acknowledge(query_id, "Расписание изменилось. Выберите группу заново через /group.")
                return
        group = chosen
        notice = f"Сохранено — {_selection_label(group)}."
    else:
        notice = ""
    api.acknowledge(query_id, notice)
    buttons = [[{"text": f"Группа {n}", "callback_data": f"sub:{key}:{n}"}] for n in group_ids]
    buttons.extend([
        [{"text": "Только общие занятия", "callback_data": f"sub:{key}:0"}],
        [{"text": "Отключить предмет", "callback_data": f"sub:{key}:off"}],
        [{"text": "← К предметам", "callback_data": f"courses:{courses.index(course) // COURSES_PER_PAGE}"}],
    ])
    api.edit_message(user_id, message_id,
                     f"{course}\nСейчас — {_selection_label(group)}.\n"
                     "Выберите свою группу, чтобы получать вопросы по её занятиям и общим парам.", buttons)


def telegram_message_date(message) -> datetime | None:
    timestamp = message.get("date") if isinstance(message, dict) else None
    if type(timestamp) is int and 0 < timestamp <= 253402300799:
        return datetime.fromtimestamp(timestamp, timezone.utc)
    return None


def _private_user(sender: dict, chat: dict) -> int | None:
    user_id = sender.get("id")
    if (chat.get("type") == "private" and type(user_id) is int and 0 < user_id < 2**63
            and chat.get("id") == user_id and not sender.get("is_bot")):
        return user_id
    return None


def _handle_button(query: dict, api: Telegram, store: Store, now: datetime) -> None:
    query_id = query.get("id")
    message = query.get("message") or {}
    chat = message.get("chat") or {}
    user_id = _private_user(query.get("from") or {}, chat)
    message_id = message.get("message_id")
    if not isinstance(query_id, str):
        return
    if user_id is None or not isinstance(message_id, int):
        api.acknowledge(query_id, "Откройте личный чат с ботом.")
        return

    store.register_user(user_id)
    value = query.get("data") or ""
    if value in ("settings:class", "settings:class:on", "settings:class:off"):
        if value != "settings:class":
            store.set_class_reminders_enabled(user_id, value == "settings:class:on")
        enabled = store.class_reminders_enabled(user_id)
        prompt, buttons = _reminder_settings(enabled)
        api.acknowledge(query_id, "Настройка сохранена." if value != "settings:class" else "")
        api.edit_message(user_id, message_id, prompt, buttons)
        return
    if isinstance(value, str) and value.startswith(("courses:", "sub:")):
        _subscription_button(query_id, user_id, message_id, value, api, store, now)
        return

    match = ATTENDANCE_BUTTON.fullmatch(value) if isinstance(value, str) else None
    if not match or int(match[1]) > 2**63 - 1:
        api.acknowledge(query_id, "Кнопка недоступна.")
        return
    attended = match[2] == "1"
    status = store.answer(user_id, int(match[1]), attended, now, sent_at=telegram_message_date(message))
    if status == "saved":
        answer = "Был(а)" if attended else "Пропустил(а)"
        api.acknowledge(query_id, "Отметка сохранена.")
        original = (message.get("text") or "").partition("\n\n")[0]
        api.edit_message(user_id, message_id, f"{original}\n\nВаша отметка — {answer}.".strip())
    else:
        notice = "Ответ уже сохранён." if status == "already" else "Этот опрос больше недоступен."
        api.acknowledge(query_id, notice)
        api.edit_message(user_id, message_id)


def handle_update(update: dict, api: Telegram, store: Store, now: datetime) -> None:
    if "callback_query" in update:
        _handle_button(update["callback_query"], api, store, now)
        return

    message = update.get("message") or {}
    chat = message.get("chat") or {}
    user_id = _private_user(message.get("from") or {}, chat)
    if user_id is None:
        return
    store.register_user(user_id)
    tokens = (message.get("text") or "").strip().split(maxsplit=1)
    command = tokens[0].partition("@")[0].lower() if tokens else ""
    if command == "/stop":
        store.unsubscribe(user_id)
        api.send_message(user_id, "Подписки на все предметы отключены. Чтобы выбрать группы снова, нажмите /start.")
    elif command == "/settings":
        prompt, buttons = _reminder_settings(store.class_reminders_enabled(user_id))
        api.send_message(user_id, prompt, buttons)
    elif command in ("/start", "/group"):
        prompt, buttons = _course_menu(store, user_id, store.courses())
        web_url = os.getenv("LECTRO_MINIAPP_URL", "")
        if command == "/start" and web_url.startswith("https://"):
            buttons.insert(0, [{"text": "Моё расписание", "web_app": {"url": web_url}}])
        api.send_message(user_id, prompt, buttons)
        logging.getLogger("lectro").info("Telegram принял ответ на %s.", command)
    elif command:
        api.send_message(user_id, "Выбор предметов и групп — /group. Напоминания за 10 минут — /settings. "
                                  "Отключить все подписки — /stop.")
