"""Provision a random password for the Lectro statistics page without displaying it."""

import hashlib
import os
from pathlib import Path
import secrets
import stat
import tempfile


def publish_once(path, text):
    """Make a complete 0600 file visible atomically, retaining any concurrent winner."""
    fd, temporary = tempfile.mkstemp(prefix=".env-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as output:
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            pass
    finally:
        os.unlink(temporary)


def setup(password_path, env_path):
    password_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not password_path.exists():
        if env_path.exists():
            raise ValueError("Настройка доступа уже существует. Проверьте сохранённый пароль.")
        publish_once(password_path, secrets.token_urlsafe(24) + "\n")
    info = password_path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Для файла пароля требуется владелец текущего пользователя и права 0600.")
    password = password_path.read_text(encoding="ascii").strip()
    if len(password) != 32 or not all(c.isalnum() or c in "-_" for c in password):
        raise ValueError("Формат сохранённого пароля отличается от формата генератора.")
    digest = hashlib.sha256(password.encode("ascii")).hexdigest()
    config = f"LECTRO_METRICS_PASSWORD_SHA256={digest}\n"
    publish_once(env_path, config)
    if env_path.read_text(encoding="ascii") != config:
        raise ValueError("Сохранённый пароль и существующая настройка статистики различаются.")


if __name__ == "__main__":
    password_path = Path.home() / ".config" / "lectro" / "stats-password"
    env_path = Path(__file__).resolve().parents[1] / ".env-metrics"
    try:
        setup(password_path, env_path)
    except (OSError, ValueError) as error:
        raise SystemExit(f"Не удалось настроить доступ к статистике: {error}") from None
    print(f"Доступ настроен. Файл пароля: {password_path}")
