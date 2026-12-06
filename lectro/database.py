"""Open service-owned SQLite files with private POSIX permissions."""

import os
import sqlite3
import stat
import threading
from pathlib import Path


_creation_lock = threading.Lock()


def _protect_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
        raise PermissionError(f"Ожидается обычный файл SQLite, принадлежащий сервису: {path}")
    if stat.S_IMODE(info.st_mode) != 0o600:
        path.chmod(0o600)


def connect_database(path, **options):
    name = os.fsdecode(path)
    if name.startswith("file:"):
        raise ValueError("Для LECTRO_DB укажите путь к файлу SQLite, без URI.")
    if name in ("", ":memory:"):
        return sqlite3.connect(path, **options)

    database = Path(name)
    directory = database.parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        if database.absolute() == Path.cwd() / "data" / "lectro.sqlite3":
            # Only the application's dedicated data directory is ours to chmod.
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
                raise PermissionError(f"Каталог данных должен принадлежать сервису: {directory}")
            if stat.S_IMODE(info.st_mode) != 0o700:
                directory.chmod(0o700)
        directory_info = directory.stat()
        # A foreign owner can replace entries even in a 0755 directory. A
        # shared sticky directory also leaves future journal names unreserved.
        if directory_info.st_uid not in (0, os.geteuid()) or directory_info.st_mode & 0o022:
            raise PermissionError(f"Для SQLite нужен доверенный каталог без записи для посторонних: {directory}")

        # Never open and close an extra descriptor for an existing SQLite file:
        # on POSIX that can drop another connection's locks in this process.
        with _creation_lock:
            try:
                fd = os.open(database, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
        _protect_file(database)
        # SQLite inherits the database mode for new journals. Older ones may
        # still be open in a second worker during an upgrade.
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                _protect_file(Path(name + suffix))
            except FileNotFoundError:
                pass
    return sqlite3.connect(path, **options)
