"""Text primitives for bot messages.

The terminal look is decoration only: the prompt sign and monospace blocks. Every word a
person has to understand is plain Ukrainian.
"""

from __future__ import annotations

import html

PROMPT = "&gt;_"


def esc(value: object) -> str:
    return html.escape(str(value), quote=False)


def title(text: str, note: str = "") -> str:
    """``📰 Пости · 5`` style first line of a screen: the emoji is part of ``text``."""
    suffix = f" · {esc(note)}" if note else ""
    return f"<b>{esc(text)}</b>{suffix}"


def brand(name: str) -> str:
    """The product name with the terminal prompt: the one place the code look remains in the chat."""
    return f"<code>{PROMPT}</code> <b>{esc(name)}</b>"


def kv(rows: list[tuple[str, object]]) -> str:
    """Aligned ``key  value`` lines inside a ``<pre>`` block."""
    if not rows:
        return ""
    pad = max(len(key) for key, _ in rows)
    return "<pre>" + esc("\n".join(f"{key.ljust(pad)}  {value}" for key, value in rows)) + "</pre>"


def hint(text: str) -> str:
    return f"<i>{esc(text)}</i>"


def ok(text: str) -> str:
    return f"✅ {esc(text)}"


def err(text: str) -> str:
    return f"⚠️ {esc(text)}"


def bar(done: int, total: int, width: int = 10) -> str:
    total = max(total, 1)
    filled = round(width * min(done, total) / total)
    return "█" * filled + "░" * (width - filled)


def plural(number: int, one: str, few: str, many: str) -> str:
    """``1 пост``, ``3 пости``, ``5 постів``."""
    tail, hundred = number % 10, number % 100
    if tail == 1 and hundred != 11:
        return f"{number} {one}"
    if 2 <= tail <= 4 and not 12 <= hundred <= 14:
        return f"{number} {few}"
    return f"{number} {many}"


def posts(number: int) -> str:
    return plural(number, "пост", "пости", "постів")


def up_to(number: int) -> str:
    """``до 1 поста``, ``до 6 постів``."""
    return f"до {number} {'поста' if number % 10 == 1 and number % 100 != 11 else 'постів'}"


def source(name: str) -> str:
    """``@channel`` for a Telegram source, the plain name for a site."""
    return name.removeprefix("web:") if name.startswith("web:") else f"@{name}"


def short(value: str, limit: int) -> str:
    value = " ".join((value or "").split())
    return value[: limit - 1] + "…" if len(value) > limit else value
