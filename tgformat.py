"""Small dependency-free markdown -> Telegram-HTML converter (plus a plain-text mode for the fallback).

Supported: **bold**, *italic* / _italic_ (underscores only at word edges, so acme_cronjob / SLACK_ERROR_WEBHOOK are safe),
`code`, fenced code -> <pre>, [text](url), #/## headings -> bold lines, "- " / "* " bullets -> "•", and markdown tables ->
one bullet line per row ("• tools: lost 0, dupes 5, Pass"). Everything else is HTML-escaped (& < >).
Chunking happens on the SOURCE (line boundaries), then each chunk is converted, so a tag or entity is never split.
"""
from __future__ import annotations

import html as _html
import re

CHUNK = 3900          # source chars per message
HARD_LIMIT = 4096     # Telegram's limit on the converted text

_FENCE = re.compile(r"^\s*```")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^(\s*)[-*]\s+(?=\S)")
_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_CODE = re.compile(r"`([^`\n]+)`")
_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+|tg://[^\s)]+|mailto:[^\s)]+)\)")
_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_ITALIC_STAR = re.compile(r"(?<![\w*])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*])")
_ITALIC_UNDER = re.compile(r"(?<!\w)_(?=[^\s_])(.+?)(?<=[^\s_])_(?!\w)")
_PLACEHOLDER = re.compile(r"\x00(\d+)\x00")
# header names that read better as a bare value ("Pass") than as "verdict Pass"
_VALUE_ONLY = {"verdict", "status", "result", "state", "outcome", "ok"}


def esc(s: str) -> str:
    return _html.escape(s, quote=False)


def _inline(s: str, html: bool) -> str:
    stash: list[str] = []

    def keep(v: str) -> str:
        stash.append(v)
        return f"\x00{len(stash) - 1}\x00"

    def code(m: re.Match) -> str:
        return keep(f"<code>{esc(m.group(1))}</code>" if html else m.group(1))

    def link(m: re.Match) -> str:
        label, url = m.group(1), m.group(2)
        if html:
            return keep(f'<a href="{_html.escape(url, quote=True)}">{esc(label)}</a>')
        return keep(f"{label} ({url})")

    s = s.replace("\x00", "")
    s = _CODE.sub(code, s)
    s = _LINK.sub(link, s)
    if html:
        s = esc(s)

    def emph(seg: str) -> str:
        if html:
            seg = _ITALIC_STAR.sub(r"<i>\1</i>", seg)
            return _ITALIC_UNDER.sub(r"<i>\1</i>", seg)
        seg = _ITALIC_STAR.sub(r"\1", seg)
        return _ITALIC_UNDER.sub(r"\1", seg)

    parts = _BOLD.split(s)          # even = outside bold, odd = inside; italic never spans a bold edge => always well-formed
    out = []
    for i, seg in enumerate(parts):
        seg = emph(seg)
        out.append((f"<b>{seg}</b>" if html else seg) if i % 2 else seg)
    s = "".join(out)
    return _PLACEHOLDER.sub(lambda m: stash[int(m.group(1))], s)


def _cells(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [c.strip() for c in line.split("|")]


def _table_row(headers: list[str], cells: list[str]) -> str:
    cells = [c for c in cells]
    label = cells[0] if cells else ""
    rest = []
    for i, c in enumerate(cells[1:], start=1):
        if not c:
            continue
        h = headers[i].strip() if i < len(headers) else ""
        h = h.strip("*` ").lower()
        rest.append(c if (not h or h in _VALUE_ONLY) else f"{h} {c}")
    if label and rest:
        return f"{label}: " + ", ".join(rest)
    return label or ", ".join(rest)


def render(src: str, html: bool = True) -> str:
    """Convert one chunk of markdown. html=False gives readable plain text with the markdown symbols stripped."""
    lines = src.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        if _FENCE.match(ln):
            i += 1
            body = []
            while i < len(lines) and not _FENCE.match(lines[i]):
                body.append(lines[i])
                i += 1
            i += 1                                    # closing fence (or end of chunk)
            text = "\n".join(body)
            out.append(f"<pre>{esc(text)}</pre>" if html else text)
            continue
        if _TABLE_ROW.match(ln) and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1]):
            headers = _cells(ln)
            i += 2
            while i < len(lines) and _TABLE_ROW.match(lines[i]):
                out.append("• " + _inline(_table_row(headers, _cells(lines[i])), html))
                i += 1
            continue
        m = _HEADING.match(ln)
        if m:
            t = _inline(m.group(1).replace("**", ""), html)
            out.append(f"<b>{t}</b>" if html else t)
            i += 1
            continue
        m = _BULLET.match(ln)
        if m:
            out.append(m.group(1) + "• " + _inline(ln[m.end():], html))
        else:
            out.append(_inline(ln, html))
        i += 1
    return "\n".join(out)


def to_plain(src: str) -> str:
    return render(src, html=False)


def chunk_source(text: str, limit: int = CHUNK) -> list[str]:
    """Split markdown source on line boundaries into pieces <= limit chars. A split inside a code fence closes the fence
    and reopens it in the next piece, so every piece is self-contained."""
    text = text or "(empty)"
    chunks: list[str] = []
    cur: list[str] = []
    size = 0
    in_fence = False

    def flush() -> None:
        nonlocal cur, size
        body = "\n".join(cur)
        if in_fence:
            body += "\n```"
        chunks.append(body)
        cur = ["```"] if in_fence else []
        size = len(cur[0]) + 1 if cur else 0

    for ln in text.split("\n"):
        while len(ln) > limit:                         # one monster line: hard split
            room = max(limit - size - 1, 1) if cur else limit
            if size + 5 > limit:
                flush()
                room = limit - size - 1
            cur.append(ln[:room])
            ln = ln[room:]
            flush()
        if cur and size + len(ln) + 1 > limit - (4 if in_fence else 0):
            flush()
        cur.append(ln)
        size += len(ln) + 1
        if _FENCE.match(ln):
            in_fence = not in_fence
    if cur or not chunks:
        chunks.append("\n".join(cur))
    return [c for c in chunks if c.strip()] or ["(empty)"]


def html_chunks(text: str) -> list[tuple[str, str]]:
    """[(html, plain)] per message. Re-splits smaller if escaping pushed a piece over Telegram's limit."""
    out: list[tuple[str, str]] = []
    for src in chunk_source(text):
        limit = CHUNK
        pieces = [src]
        while any(len(render(p)) > HARD_LIMIT for p in pieces) and limit > 200:
            limit //= 2
            pieces = chunk_source(src, limit)
        out.extend((render(p), to_plain(p)) for p in pieces)
    return out
