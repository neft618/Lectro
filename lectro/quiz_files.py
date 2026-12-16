"""Read a verified study document from server-side lecture catalog links only."""

import hashlib
import json
import re
import time
from http.client import HTTPException
from pathlib import PurePosixPath
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .materials import DISK_ROOT
from .quiz_extract import extract, fragments


_ENDPOINT = "https://cloud-api.yandex.net/v1/disk/public/resources"
_MAX_FILE = 32 * 1024 * 1024
_DOWNLOAD_HOST = re.compile(r"(?:downloader\.disk\.yandex\.ru|[a-z0-9][a-z0-9-]{0,62}\.storage\.yandex\.net)")
_FORMATS = {".txt": "Расшифровка", ".srt": "Расшифровка", ".vtt": "Расшифровка",
            ".docx": "Конспект", ".md": "Конспект", ".pptx": "Презентация",
            ".pdf": "Презентация", ".ipynb": "Код"}
_PRIORITY = ("Расшифровка", "Конспект", "Презентация", "Код")


def _candidates(links):
    seen = set()
    for item in links if isinstance(links, list) else ():
        url = item.get("url") if isinstance(item, dict) else None
        if (not isinstance(url, str) or not url.startswith(DISK_ROOT + "/")
                or not url.isascii() or len(url) > 8192):
            continue
        try:
            path = unquote(url[len(DISK_ROOT):], errors="strict")
        except UnicodeDecodeError:
            continue
        if (DISK_ROOT + quote(path) != url or re.search(r"[\\\x00-\x1f\x7f]|%[0-9a-fA-F]{2}", path)
                or any(part in ("", ".", "..") for part in path[1:].split("/")) or path in seen):
            continue
        suffix = PurePosixPath(path).suffix.lower()
        if suffix not in _FORMATS:
            continue
        seen.add(path)
        name = str(item.get("label", "")).casefold()
        label = next((role for role in _PRIORITY if role.casefold() in name), _FORMATS[suffix])
        yield path, suffix, label


def eligible(links: list[dict]) -> bool:
    """Cheap availability check for /api/state. Never access the network here."""
    return next(_candidates(links), None) is not None


class _ManualRedirect(HTTPRedirectHandler):
    # Do not let urllib read an unbounded redirect body or follow an unchecked Location.
    def http_error_302(self, req, fp, code, msg, headers):
        return fp

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _trusted(url):
    if (not isinstance(url, str) or len(url) > 16384 or not url.isascii()
            or re.search(r"[\x00-\x20\x7f\\#]", url)):
        return False
    address = urlsplit(url)
    return (address.scheme == "https" and _DOWNLOAD_HOST.fullmatch(address.netloc)
            and address.path.startswith("/"))


def _fetch(url, limit, deadline, *, metadata=False):
    opener = build_opener(_ManualRedirect)
    for _ in range(4):
        if not metadata and not _trusted(url):
            raise ValueError("Unexpected download location")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        headers = {"User-Agent": "Lectro/1.0", "Accept-Encoding": "identity"}
        if metadata:
            headers["Accept"] = "application/json"
        try:
            response = opener.open(Request(url, headers=headers), timeout=min(8, remaining))
        except HTTPError as exc:
            exc.close()
            raise OSError("Document unavailable") from None
        with response:
            if not metadata and response.status in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                if not location:
                    raise ValueError("Missing download location")
                url = urljoin(url, location)
                continue
            length = response.headers.get("Content-Length")
            if (response.status != 200 or response.headers.get("Content-Encoding", "identity") != "identity"
                    or (length is not None and not 0 < int(length) <= limit)):
                raise ValueError("Unexpected document response")
            data = bytearray()
            while len(data) <= limit:
                if time.monotonic() >= deadline:
                    raise TimeoutError
                chunk = response.read1(min(128 * 1024, limit + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
            if len(data) > limit or (length is not None and len(data) != int(length)):
                raise ValueError("Invalid document size")
            return bytes(data)
    raise ValueError("Too many redirects")


def _file(path, deadline):
    params = urlencode({"public_key": DISK_ROOT, "path": path, "fields": "type,path,file,sha256,size"})
    meta = json.loads(_fetch(f"{_ENDPOINT}?{params}", 64 * 1024, deadline, metadata=True))
    if not isinstance(meta, dict) or meta.get("type") != "file" or meta.get("path") != path:
        raise ValueError("Document does not match the catalog")
    size, digest = meta.get("size"), meta.get("sha256")
    if (type(size) is not int or not 0 < size <= _MAX_FILE
            or not isinstance(digest, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", digest)):
        raise ValueError("Missing document size or digest")
    raw = _fetch(meta.get("file"), size, deadline)
    if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest.lower():
        raise ValueError("Document integrity check failed")
    return raw


def read_asset(links: list[dict], split=fragments) -> tuple[str, str, list[str]]:
    """Keep the original file URL to bind published quizzes to their source."""
    deadline = time.monotonic() + 20
    candidates = sorted(_candidates(links), key=lambda row: _PRIORITY.index(row[2]))
    for path, suffix, label in candidates[:6]:
        if time.monotonic() >= deadline:
            break
        try:
            raw = _file(path, deadline)
            pieces = split(extract(raw, suffix))
        except (HTTPException, OSError, ValueError, RecursionError):
            continue
        if pieces:
            return DISK_ROOT + quote(path), label, pieces
    return "", "", []


def read(links: list[dict]) -> tuple[str, list[str]]:
    """Return one source and its excerpts, preferring transcripts over slides and code."""
    _, label, pieces = read_asset(links)
    return label, pieces
