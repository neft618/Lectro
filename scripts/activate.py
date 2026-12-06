#!/usr/bin/env python3
"""Verify a Telegram bot token interactively and install it in ~/lectro/.env."""

import getpass
import json
import os
import re
import sys
import tempfile
import warnings
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def verify(token):
    endpoint = f"https://api.telegram.org/bot{token}/getMe"
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(endpoint, timeout=8) as response:
            data = json.loads(response.read(65536))
    except HTTPError as exc:
        with exc:
            return ("invalid", None) if exc.code in (401, 404) else ("unavailable", None)
    except (OSError, URLError, HTTPException, ValueError):
        return "unavailable", None
    if not isinstance(data, dict):
        return "unavailable", None
    if data.get("error_code") in (401, 404):
        return "invalid", None
    bot = data.get("result")
    if data.get("ok") is True and isinstance(bot, dict) and bot.get("is_bot") is True:
        username = bot.get("username")
        if isinstance(username, str) and re.fullmatch(r"[a-zA-Z0-9_]{1,64}", username):
            return "valid", username
    return "unavailable", None


def install(target, token):
    # link() atomically publishes the complete file and fails if target already exists.
    fd, temporary = tempfile.mkstemp(prefix=".env-", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as output:
            os.fchmod(output.fileno(), 0o600)
            output.write(f"TELEGRAM_BOT_TOKEN={token}\n")
            output.flush()
            os.fsync(output.fileno())
        os.link(temporary, target)
    finally:
        os.unlink(temporary)


def main():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("Запустите скрипт в интерактивном терминале сервера.")
        return 1
    target = Path.home() / "lectro" / ".env"
    if not target.parent.is_dir():
        print("Каталог развёртывания ~/lectro не найден.")
        return 1
    if os.path.lexists(target):
        print("Файл ~/lectro/.env уже существует. Его содержимое сохранено.")
        return 1
    while True:
        with warnings.catch_warnings():
            # getpass falls back to echoing input if it cannot disable echo. Fail closed.
            warnings.simplefilter("error", getpass.GetPassWarning)
            token = getpass.getpass("Введите токен Telegram-бота из BotFather (ввод скрыт): ")
        if not re.fullmatch(r"[0-9]{1,20}:[A-Za-z0-9_-]{20,128}", token):
            print("Проверьте формат токена и введите его заново. Для выхода нажмите Ctrl+C.")
            continue
        while True:
            status, name = verify(token)
            if status == "invalid":
                print("Telegram отклонил токен. Попробуйте ещё раз или нажмите Ctrl+C.")
                break
            if status == "valid":
                install(target, token)
                print(f"Бот @{name} подтверждён. Токен сохранён в ~/lectro/.env с правами 0600.")
                return 0
            install(target, token)
            print("Ключ сохранён с правами 0600. Связь с Telegram пока недоступна. "
                  "Проверка ключа продолжится при запуске бота.")
            return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except FileExistsError:
        print("Файл ~/lectro/.env уже существует. Его содержимое сохранено.")
    except (KeyboardInterrupt, EOFError):
        print("\nВвод прерван.")
    except getpass.GetPassWarning:
        print("Терминал не поддерживает скрытый ввод. Подключитесь по SSH с выделением терминала.")
    except OSError:
        print("Не удалось выполнить активацию. Проверьте права на каталог ~/lectro и доступ к терминалу.")
    sys.exit(1)
