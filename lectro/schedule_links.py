"""Read labeled conference links from the public Google Sheets HTML grid."""

import re
from collections import defaultdict
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlencode, urlsplit


def rich_sheet_url(csv_url: str) -> str | None:
    url = urlsplit(csv_url)
    match = re.fullmatch(r"/spreadsheets/d/([A-Za-z0-9_-]+)/export", url.path)
    query = parse_qs(url.query)
    gid = query.get("gid", ["0"])[0]
    if (url.scheme != "https" or url.netloc != "docs.google.com" or not match
            or query.get("format") != ["csv"] or not gid.isdecimal()):
        return None
    return f"https://docs.google.com/spreadsheets/d/{match[1]}/htmlview/sheet?" + urlencode({"headers": "true", "gid": gid})


def conference_url(href: str) -> str | None:
    """Unwrap Google's outbound-link wrapper once; allow only recognizable room paths."""
    try:
        if len(href) > 4096 or any(c.isspace() or ord(c) < 32 for c in href) or "\\" in href:
            return None
        url = urlsplit(href)
        if url.scheme == "https" and url.netloc in ("google.com", "www.google.com") and url.path == "/url":
            params = parse_qs(url.query, max_num_fields=30)
            targets = params.get("q", params.get("url", []))
            if len(targets) != 1:
                return None
            href = targets[0]
            url = urlsplit(href)
        if (url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
                or url.port not in (443, None) or "\\" in href or any(c.isspace() or ord(c) < 32 for c in href)):
            return None
    except ValueError:
        return None
    host = url.hostname
    if host == "my.mts-link.ru" and re.fullmatch(r"/j/\d+/\d+/?", url.path):
        return href
    if (host == "zoom.us" or host.endswith(".zoom.us")) and re.fullmatch(r"/(?:[jw]/\d+|my/[A-Za-z0-9._-]+)/?", url.path):
        return href
    if host == "meet.google.com" and re.fullmatch(r"/[a-z]{3}-[a-z]{4}-[a-z]{3}/?", url.path):
        return href
    if host == "telemost.yandex.ru" and re.fullmatch(r"/j/\d+/?", url.path):
        return href
    return None


def normalized_lines(cell: str) -> tuple[str, ...]:
    return tuple(" ".join(line.split()) for line in cell.splitlines() if line.strip())


@dataclass
class RichCell:
    lines: tuple[str, ...]
    targets: dict[int, tuple[str | None, ...]]


class _GridReader(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_grid = self.complete = False
        self.columns = []
        self.spans = {}
        self.visible_row = -1
        self.row = self.column = self.anchor = None
        self.cells = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "table" and "waffle" in attrs.get("class", "").split():
            self.in_grid = True
        if not self.in_grid:
            return
        if tag == "tr":
            self.visible_row += 1
            self.row, self.next_column = None, 0
        elif tag == "th":
            header = re.fullmatch(r"\d+([RC])(\d+)", attrs.get("id", ""))
            if header:
                if header[1] == "C":
                    self.columns.append(int(header[2]))
                else:
                    self.row = int(header[2])
        elif tag == "td" and self.row is not None:
            while self.spans.get(self.next_column, -1) >= self.visible_row:
                self.next_column += 1
            width, height = int(attrs.get("colspan", 1)), int(attrs.get("rowspan", 1))
            if not (1 <= width <= 1000 and 1 <= height <= 2000 and self.next_column < len(self.columns)):
                raise ValueError("Повреждена разметка колонок расписания")
            self.column = self.columns[self.next_column]
            for i in range(self.next_column, self.next_column + width):
                self.spans[i] = self.visible_row + height - 1
            self.next_column += width
            self.parts, self.links, self.size, self.anchor = [], [], 0, None
        elif self.column is not None:
            if tag == "br":
                self.handle_data("\n")
            elif tag == "a":
                self.anchor = (self.size, attrs.get("href", ""))

    def handle_data(self, data):
        if self.column is not None:
            self.parts.append(data)
            self.size += len(data)

    def handle_endtag(self, tag):
        if not self.in_grid:
            return
        if tag == "a" and self.column is not None and self.anchor is not None:
            start, href = self.anchor
            self.links.append((start, self.size, href))
            self.anchor = None
        elif tag == "td" and self.column is not None:
            text = "".join(self.parts)
            if text.strip():
                # Google may wrap a trailing <br> inside the anchor. Its line is
                # determined by the actual label, never by the closing tag.
                targets = defaultdict(list)
                for start, end, href in self.links:
                    label = text[start:end]
                    if label.strip().casefold().rstrip(".") == "ссылка":
                        pos = start + len(label) - len(label.lstrip())
                        line_no = len(normalized_lines(text[:text.rfind("\n", 0, pos) + 1]))
                        targets[line_no].append(conference_url(href))
                self.cells[self.row, self.column] = RichCell(normalized_lines(text), {
                    n: tuple(values) for n, values in targets.items()
                })
            self.column = None
        elif tag == "table":
            self.in_grid, self.complete = False, True


def read_grid(html: str) -> dict[tuple[int, int], RichCell]:
    reader = _GridReader()
    try:
        reader.feed(html)
        reader.close()
    except AssertionError as exc:
        raise ValueError("Повреждена HTML-страница расписания") from exc
    if not reader.complete or not reader.columns or not reader.cells:
        raise ValueError("Не удалось прочитать HTML-таблицу расписания")
    return reader.cells
