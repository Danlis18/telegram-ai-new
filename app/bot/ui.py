"""Terminal-style text primitives for bot messages (monospace blocks, status tags, ASCII bars).

Telegram does not allow custom colours in messages, so the "code" look is built from
``<pre>``/``<code>`` blocks, bracketed status tags and monochrome glyphs.
"""

from __future__ import annotations

import html

PROMPT = "&gt;_"


def esc(value: object) -> str:
    return html.escape(str(value), quote=False)


def header(title: str, path: str = "") -> str:
    """``>_ auto_posting/queue`` style title line."""
    suffix = f"/{esc(path)}" if path else ""
    return f"<code>{PROMPT} {esc(title)}{suffix}</code>"


def slug(value: str) -> str:
    return "_".join(value.lower().split()) or "auto_posting"


def kv(rows: list[tuple[str, object]], *, width: int | None = None) -> str:
    """Aligned ``key ▸ value`` lines inside a ``<pre>`` block."""
    if not rows:
        return ""
    pad = width or max(len(key) for key, _ in rows)
    lines = [f"{key.ljust(pad)} ▸ {value}" for key, value in rows]
    return "<pre>" + esc("\n".join(lines)) + "</pre>"


def tag(label: str) -> str:
    return f"<code>[{esc(label.upper())}]</code>"


def state(ok: bool | None) -> str:
    """Status dot: online / offline / not configured."""
    if ok is None:
        return "○ off"
    return "● online" if ok else "✕ offline"


def bar(done: int, total: int, width: int = 12) -> str:
    total = max(total, 1)
    filled = round(width * min(done, total) / total)
    return f"[{'█' * filled}{'░' * (width - filled)}] {done}/{total}"


def comment(text: str) -> str:
    return f"<i>// {esc(text)}</i>"


def ok(text: str) -> str:
    return f"<code>[ OK ]</code> {esc(text)}"


def err(text: str) -> str:
    return f"<code>[ERR!]</code> {esc(text)}"
