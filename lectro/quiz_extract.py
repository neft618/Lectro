"""Bounded text extraction from lecture handouts. Never execute notebook cells or open links."""

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import zipfile
import zlib
from pathlib import Path
from xml.parsers import expat


_MB = 1024 * 1024
_MAX_TEXT = 3 * _MB
_CLOCK = r"(?:\d{1,2}:)?\d{1,2}:\d\d(?:[.,]\d{1,3})?"
_STAMP = re.compile(rf"^\s*[\[(]?{_CLOCK}(?:\s*(?:-->|[-–—])\s*{_CLOCK})?[\])]?\s*[-–—:]?\s*")
_TAG = re.compile(rf"<(?:/?(?:b|i|u|v|c|lang|ruby|rt|font)(?:[. ][^<>]{{0,150}})?|{_CLOCK})>", re.I)
_SPEAKER = re.compile(
    r"^(?:\[(?:[^\[\]]{1,50})\]\s*[:–—-]?|"
    r"(?i:спикер|speaker|участник|лектор|преподаватель|студент|ведущий)(?:[ _№#-]*\d{1,4}\s*[:–—-]?|\s*[:–—])|"
    r"(?:[А-ЯЁA-Z][а-яёa-z-]{1,28}\s+){0,2}[А-ЯЁA-Z][а-яёa-z-]{1,28}\s*"
    rf"(?:[:–—]|(?=[\[(]?{_CLOCK})))\s*")
_SERVICE = re.compile(
    r"^(?:WEBVTT\b.*|(?:Kind|Language|X-TIMESTAMP-MAP|Дата встречи|Длительность|Участники)[:=].*|"
    r"(?:(?:стр(?:аница)?\.?|слайд|page)\s*)?\d+(?:\s*(?:/|из|of)\s*\d+)?|"
    r"(?:начало|конец) (?:записи|расшифровки|транскрипции)|"
    r"(?:музыка|смех|аплодисменты|пауза|неразборчиво)|\x60{3}[\w-]*)$", re.I)
_CONTACT = re.compile(
    r"(?:(?:https?|ftp)://|www\.|mailto:|data:[\w/-]+;base64,)\S+|"
    r"(?<![\w.-])(?:[\w.+-]{1,80}@)?(?:[\w-]{1,63}\.){1,5}(?:ru|рф|com|net|org|io|me|edu|app|dev|ai)\b\S*|"
    r"(?<![\w.+-])[\w.+-]{1,80}@[\w.-]{1,120}|(?<!\w)@[\w-]+|"
    r"(?<!\w)\+?(?:\d[ ()\u00a0.-]{0,4}){9,14}\d(?!\w)", re.I)
_SECRET = re.compile(r"(?i)\b(?:[\w-]{0,60}(?:api[_-]?key|password|token|secret)|пароль)\s*[:=]|"
                     r"\b(?:sk-[\w-]{16,}|Bearer [\w.-]{12,})")


def _plain(raw):
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            # Legacy Windows, DOS and Unix Cyrillic have overlapping byte ranges.
            variants = []
            for codec in ("cp1251", "cp866", "koi8-r"):
                try:
                    candidate = raw.decode(codec)
                except UnicodeDecodeError:
                    continue
                score = sum(1 if "а" <= c <= "я" or c == "ё" else -1 if ord(c) > 127 else 0
                            for c in candidate)
                variants.append((score, candidate))
            score, text = max(variants, default=(0, ""))
            if score <= 0:
                return ""
    if re.search(r"[\x00-\x08\x0e-\x1f\x7f-\x9f\ud800-\udfff]", text):
        return ""
    if re.match(r"\s*(?:<!doctype\s+html|<html\b|<\?xml|%PDF-|PK\x03\x04)", text, re.I):
        return ""
    return text


def _subtitles(text):
    lines = []
    skip = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            skip = False
        elif line.startswith(("NOTE ", "STYLE", "REGION")) or line == "NOTE":
            skip = True
        elif not skip and "-->" not in line and not _SERVICE.fullmatch(line):
            lines.append(_TAG.sub("", line))
    return "\n".join(lines)


def _notebook(raw):
    notebook = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(notebook, dict) or not isinstance(notebook.get("cells"), list):
        return ""
    cells = []
    for cell in notebook["cells"]:
        if not isinstance(cell, dict) or cell.get("cell_type") not in ("markdown", "code"):
            continue
        source = cell.get("source")
        if isinstance(source, list) and all(isinstance(s, str) for s in source):
            source = "".join(source)
        if isinstance(source, str):
            cells.append(source)
    return "\n".join(cells)


def _office_xml(data):
    """Read only paragraph text. Reject DTDs before resolution or entity expansion."""
    xml = expat.ParserCreate()
    text = io.StringIO()
    depth = 0
    in_text = False

    def reject(*args):
        raise ValueError("Unsupported XML")

    def start(name, attrs):
        nonlocal depth, in_text
        depth += 1
        if depth > 128:
            reject()
        tag = name.rsplit(":", 1)[-1]
        in_text = tag == "t"
        if tag in ("tab", "br", "cr"):
            text.write(" ")

    def end(name):
        nonlocal depth, in_text
        depth -= 1
        in_text = False
        if name.rsplit(":", 1)[-1] == "p":
            text.write("\n")

    xml.StartDoctypeDeclHandler = reject
    xml.ExternalEntityRefHandler = reject
    xml.StartElementHandler = start
    xml.EndElementHandler = end
    xml.CharacterDataHandler = lambda part: text.write(part) if in_text else None
    xml.Parse(data, True)
    return text.getvalue().strip()


def _office(raw, slides):
    # Bound central-directory work before ZipFile constructs an object for every member.
    if not raw.startswith(b"PK\x03\x04") or raw.count(b"PK\x01\x02") > 4096:
        return ""
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        selected = {}
        remaining = 16 * _MB
        for info in archive.infolist():
            if slides:
                match = re.fullmatch(r"ppt/slides/slide([1-9]\d{0,4})\.xml", info.filename)
                if not match:
                    continue
                position = int(match[1])
            elif info.filename == "word/document.xml":
                position = 1
            else:
                continue
            remaining -= info.file_size
            if (position in selected or len(selected) >= 500 or info.flag_bits & 1
                    or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or remaining < 0 or info.file_size > 8 * _MB
                    or info.file_size > 250 * max(1, info.compress_size)):
                return ""
            selected[position] = info
        # No archive member is unpacked on disk. Ignore media, macros and relationships.
        parts = []
        for i in sorted(selected):
            info = selected[i]
            with archive.open(info) as member:
                # Bound the inflater too, even if a damaged directory understates file_size.
                data = member.read(info.file_size + 1)
            if len(data) != info.file_size:
                return ""
            parts.append(_office_xml(data))
        return "\n".join(parts)


# Set bounds in a child before exec, without preexec_fn in the threaded web server.
_LIMITS = """
import os, resource, sys
resource.setrlimit(resource.RLIMIT_FSIZE, (6 << 20, 6 << 20))
resource.setrlimit(resource.RLIMIT_CPU, (7, 7))
if sys.platform == 'linux':
    resource.setrlimit(resource.RLIMIT_AS, (512 << 20, 512 << 20))
os.execvp(sys.argv[1], sys.argv[1:])
"""


def _run(args, directory, deadline, data=b""):
    timeout = min(7, deadline - time.monotonic())
    if timeout <= 0:
        return b""
    with tempfile.TemporaryFile(dir=directory) as out:
        run = subprocess.run([sys.executable, "-I", "-S", "-c", _LIMITS, *args], input=data, stdout=out,
                             stderr=subprocess.DEVNULL, timeout=timeout, cwd=directory,
                             env={"PATH": os.defpath + ":/usr/local/bin:/opt/homebrew/bin",
                                  "LC_ALL": "C", "OMP_THREAD_LIMIT": "1", "HOME": directory})
        if run.returncode or out.tell() >= 6 * _MB:
            return b""
        out.seek(0)
        return out.read()


def _sample(length, maximum):
    if length <= maximum:
        return range(length)
    return [round(i * (length - 1) / (maximum - 1)) for i in range(maximum)]


def _pdf(raw):
    if not raw.startswith(b"%PDF-"):
        return ""
    deadline = time.monotonic() + 25
    with tempfile.TemporaryDirectory() as directory:
        Path(directory, "lecture.pdf").write_bytes(raw)
        data = _run(["pdftotext", "-enc", "UTF-8", "lecture.pdf", "-"], directory, deadline)
        text = data.decode("utf-8").strip()
        # A scan may contain a repeated, selectable footer but no useful text layer.
        if fragments(text):
            return text
        info = _run(["pdfinfo", "lecture.pdf"], directory, deadline)
        match = re.search(rb"^Pages:\s*(\d{1,6})\s*$", info, re.M)
        if not match:
            return text
        pages = []
        for i in _sample(int(match[1]), 6):
            if time.monotonic() >= deadline:
                break
            page = str(i + 1)
            try:
                image = _run(["pdftoppm", "-f", page, "-l", page, "-singlefile", "-scale-to", "1600",
                              "-gray", "lecture.pdf"], directory, deadline)
                if image.startswith(b"P5"):
                    output = _run(["tesseract", "stdin", "stdout", "-l", "rus+eng"], directory, deadline, image)
                    pages.append(output.decode("utf-8"))
            except subprocess.TimeoutExpired:
                break
        ocr = "\n".join(pages).strip()
        return ocr or text


def extract(raw: bytes, suffix: str) -> str:
    """Return readable text only, or an empty string on unsupported or damaged documents."""
    if not isinstance(raw, bytes) or not raw or len(raw) > 32 * _MB:
        return ""
    try:
        if suffix in (".txt", ".vtt", ".srt", ".md") and len(raw) <= _MAX_TEXT:
            text = _plain(raw)
            if suffix in (".srt", ".vtt"):
                text = _subtitles(text)
        elif suffix == ".ipynb" and len(raw) <= 6 * _MB:
            text = _notebook(raw)
        elif suffix in (".docx", ".pptx"):
            text = _office(raw, suffix == ".pptx")
        elif suffix == ".pdf":
            text = _pdf(raw)
        else:
            return ""
        if len(text) > _MAX_TEXT or re.search(r"[\x00\ud800-\udfff]", text):
            return ""
        return text.strip()
    except (OSError, ValueError, LookupError, OverflowError, RuntimeError, EOFError, expat.ExpatError,
            zipfile.BadZipFile, zlib.error, subprocess.SubprocessError):
        return ""


def _lines(text):
    seen = set()
    for line in text.splitlines():
        line = line.strip(" \t\ufeff")
        if not line or _SECRET.search(line):
            continue
        line = _TAG.sub("", line)
        line = _STAMP.sub("", line)
        line = _SPEAKER.sub("", line)
        line = _STAMP.sub("", line)
        line = " ".join(_CONTACT.sub(" ", line).split()).strip(" #•|")
        if not line or "-->" in line or _SERVICE.fullmatch(line):
            continue
        for sentence in re.split(r"(?<=[.!?…])\s+", line):
            key = sentence.casefold().strip(" .!?…")
            if not key or key in seen:
                continue
            seen.add(key)
            yield sentence


def fragments(text: str) -> list[str]:
    """Select up to 20 excerpts across the whole lecture, keeping nearby sentences together."""
    if not isinstance(text, str) or not text or len(text) > _MAX_TEXT:
        return []
    lines = list(_lines(text))
    length = sum(map(len, lines))
    if length < 350:
        return []
    words = set()
    for line in lines:
        for match in re.finditer(r"[а-яёa-z]{3,}", line, re.I):
            words.add(match[0].casefold())
            if len(words) >= 30:
                break
        if len(words) >= 30:
            break
    if len(words) < 30:
        return []
    target = min(1000, max(150, length // 5))
    chunks = []
    current = ""
    for line in lines:
        if current and len(current) + len(line) + 1 > target:
            chunks.append(current)
            current = ""
        if len(line) <= 1000:
            current = (current + " " + line).strip()
            continue
        for word in line.split():
            if len(word) > 200:
                continue
            if current and len(current) + len(word) + 1 > target:
                chunks.append(current)
                current = ""
            current = (current + " " + word).strip()
    if current:
        chunks.append(current)
    return [chunks[i] for i in _sample(len(chunks), 20)]
