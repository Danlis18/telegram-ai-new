"""Telegram text helpers: safe HTML, plain text, UTF-16 offsets and custom emoji."""

from __future__ import annotations

import html
import re

CUSTOM_EMOJI_RE = re.compile(
    r'<tg-emoji\s+emoji-id=["\'](?P<id>\d+)["\']\s*>(?P<fallback>.*?)</tg-emoji>',
    re.IGNORECASE | re.DOTALL,
)
_TAG_RE = re.compile(r"<[^>]+>")
# Tags that posts may contain. Custom emoji are accepted only with a numeric id so
# arbitrary attributes cannot slip through.
_ALLOWED_TAG_RE = re.compile(
    r"</?(?:b|i|u|s|blockquote)>"
    r'|<tg-emoji\s+emoji-id=(?:"\d+"|\'\d+\')\s*>'
    r"|</tg-emoji>",
    re.IGNORECASE,
)
_ALIASES = (("<strong>", "<b>"), ("</strong>", "</b>"), ("<em>", "<i>"), ("</em>", "</i>"))
_ALIAS_RE = re.compile(r"</?(?:strong|em)>", re.IGNORECASE)
_BLOCKQUOTE_ATTR_RE = re.compile(r"<blockquote\s+expandable\s*>", re.IGNORECASE)


_TAG_TOKEN_RE = re.compile(r"<(/?)([a-z][a-z-]*)([^<>]*)>")


def balance_tags(text: str) -> str:
    """Close open tags, drop stray closing tags and nested quotes.

    Telegram refuses a whole message over one unbalanced tag, so a single slip of the AI or
    of an editor would make the post impossible to publish.
    """
    out: list[str] = []
    stack: list[tuple[str, bool]] = []  # (tag, was it written to the output)
    position = 0

    def close_until(name: str | None) -> None:
        while stack:
            tag, written = stack.pop()
            if written:
                out.append(f"</{tag}>")
            if tag == name:
                return

    for match in _TAG_TOKEN_RE.finditer(text):
        out.append(text[position : match.start()])
        position = match.end()
        closing, name, attributes = match.groups()
        if not closing:
            written = not (name == "blockquote" and any(tag == name for tag, _ in stack))
            stack.append((name, written))
            if written:
                out.append(f"<{name}{attributes}>")
        elif any(tag == name for tag, _ in stack):
            close_until(name)
    out.append(text[position:])
    close_until(None)
    return "".join(out)


def safe_html(text: str | None) -> str:
    """Escape everything except the small Telegram HTML subset posts use."""
    raw = (text or "").strip()
    if not raw:
        return ""
    raw = _ALIAS_RE.sub(lambda m: dict(_ALIASES).get(m.group(0).lower(), ""), raw)
    raw = _BLOCKQUOTE_ATTR_RE.sub("<blockquote>", raw)
    kept: list[str] = []

    def keep(match: re.Match) -> str:
        kept.append(match.group(0).lower().replace("'", '"'))
        return f"\x00{len(kept) - 1}\x00"

    protected = _ALLOWED_TAG_RE.sub(keep, raw)
    escaped = html.escape(protected, quote=False)
    return balance_tags(re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m.group(1))], escaped))


_LINK_RE = re.compile(r"""<a\s+href=(["'])(https?://[^"'<>\s]{1,300}|tg://[^"'<>\s]{1,200})\1\s*>(.*?)</a>""", re.IGNORECASE | re.DOTALL)
_LINK_START, _LINK_END = "\x01", "\x02"


def safe_signature(text: str | None) -> str:
    """Like :func:`safe_html` but also keeps well-formed ``<a href="https://…">…</a>`` links (channel signatures)."""
    raw = html.unescape((text or "").strip())
    if not raw:
        return ""
    links: list[str] = []

    def keep_link(match: re.Match) -> str:
        links.append(html.escape(match.group(2), quote=True))
        return f"{_LINK_START}{len(links) - 1}{_LINK_START}{match.group(3)}{_LINK_END}"

    result = safe_html(_LINK_RE.sub(keep_link, raw))
    result = re.sub(_LINK_START + r"(\d+)" + _LINK_START, lambda m: f'<a href="{links[int(m.group(1))]}">', result)
    return balance_tags(result.replace(_LINK_END, "</a>"))


_ANY_TAG_RE = re.compile(r"</?[a-zA-Z][^<>]*>")


def supported_only(message_html: str | None) -> str:
    """Drop tags posts do not support (links, spoilers, code) but keep their text.

    For HTML rendered from Telegram entities, where every ``<tag>`` is real markup; escaping it
    would publish the tag itself as text.
    """
    return _ANY_TAG_RE.sub(lambda m: m.group(0) if _KEEP_TAG_RE.fullmatch(m.group(0)) else "", message_html or "")


_KEEP_TAG_RE = re.compile(_ALLOWED_TAG_RE.pattern + r"|</?(?:strong|em)>|<blockquote\s+expandable\s*>", re.IGNORECASE)


def plain(text: str | None) -> str:
    """Visible text without tags; whitespace collapsed."""
    return re.sub(r"\s+", " ", html.unescape(_TAG_RE.sub(" ", text or ""))).strip()


def plain_multiline(text: str | None) -> str:
    value = html.unescape(_TAG_RE.sub("", text or ""))
    return "\n".join(line.rstrip() for line in value.splitlines()).strip()


def headline(text: str | None) -> tuple[str, str]:
    """First line of a post and the rest of it, both as plain text."""
    lines = [line.strip() for line in plain_multiline(text).splitlines() if line.strip()]
    return (lines[0], " ".join(lines[1:])) if lines else ("", "")


def utf16_len(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def utf16_to_index(text: str, units: int) -> int:
    """Convert a Telegram UTF-16 offset into a Python string index."""
    if units <= 0:
        return 0
    used = 0
    for index, char in enumerate(text):
        used += 2 if ord(char) > 0xFFFF else 1
        if used >= units:
            return index + 1
    return len(text)


def fallback_emoji(value: str | None) -> str:
    value = html.unescape((value or "").strip())
    if not value or value.startswith("<"):
        return "✨"
    return value[:16]


def custom_emoji_ids(text: str | None) -> set[str]:
    return {m.group("id") for m in CUSTOM_EMOJI_RE.finditer(text or "")}


def count_custom_emoji(text: str | None) -> int:
    return len(CUSTOM_EMOJI_RE.findall(text or ""))


# ---- ordinary emoji that can become Premium ---------------------------------------------------------
# Emoji shown as pictures by default; the second class only with VS16 (U+FE0F), because without it
# they are ordinary text symbols (©, ™, arrows, ☺).
_EMOJI_STRONG = "⌚⌛⏩-⏬⏰⏳◽◾☔☕♈-♓♿⚓⚡⚪⚫⚽⚾⛄⛅⛎⛔⛪⛲⛳⛵⛺⛽✅✊✋✨❌❎❓-❕❗➕-➗➰➿⬛⬜⭐⭕\U0001f000-\U0001faff"
_EMOJI_WITH_VS16 = "©®‼⁉™ℹ↔-↙↩↪⌨⏏⏭-⏯⏱⏲⏸-⏺Ⓜ▪▫▶◀◻◼☀-➿⤴⤵⬅-⬇〰〽㊗㊙"
_EMOJI_ONE = f"(?:[{_EMOJI_STRONG}][️\U0001f3fb-\U0001f3ff]*|[{_EMOJI_WITH_VS16}]️[\U0001f3fb-\U0001f3ff]?)"
EMOJI_RE = re.compile(f"[\U0001f1e6-\U0001f1ff]{{2}}|[0-9#*]️?⃣|{_EMOJI_ONE}(?:‍{_EMOJI_ONE})*")
# Places where an emoji must stay as it is: a Premium emoji already, or inside a tag or an entity.
_EMOJI_PROTECTED_RE = re.compile(r"<tg-emoji\b[^>]*>.*?</tg-emoji>|<[^>]*>|&[#\w]+;", re.IGNORECASE | re.DOTALL)


def emoji_key(value: str) -> str:
    """One emoji written with or without VS16 is the same emoji."""
    return (value or "").replace("️", "")


def _outside_premium(html_text: str, convert) -> str:
    out: list[str] = []
    last = 0
    for match in _EMOJI_PROTECTED_RE.finditer(html_text):
        out += [convert(html_text[last : match.start()]), match.group(0)]
        last = match.end()
    out.append(convert(html_text[last:]))
    return "".join(out)


def ordinary_emoji(html_text: str | None) -> list[str]:
    """Keys of the emoji of a post that are not Premium yet, in order."""
    found: list[str] = []

    def collect(segment: str) -> str:
        found.extend(emoji_key(m.group(0)) for m in EMOJI_RE.finditer(segment))
        return segment

    _outside_premium(html_text or "", collect)
    return found


def premiumize(html_text: str | None, ids: dict[str, int | str]) -> str:
    """Turn every ordinary emoji with a known Premium twin (``emoji_key`` -> custom emoji id) into it."""

    def convert(segment: str) -> str:
        def one(match: re.Match) -> str:
            emoji_id = ids.get(emoji_key(match.group(0)))
            return f'<tg-emoji emoji-id="{int(emoji_id)}">{match.group(0)}</tg-emoji>' if emoji_id else match.group(0)

        return EMOJI_RE.sub(one, segment)

    return _outside_premium(html_text or "", convert)


def restrict_custom_emoji(text: str, allowed_ids: set[str]) -> str:
    """Keep known custom emoji ids, downgrade invented ids to their fallback emoji."""

    def repl(match: re.Match) -> str:
        emoji_id = match.group("id")
        fallback = fallback_emoji(match.group("fallback"))
        if emoji_id not in allowed_ids:
            return fallback
        return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'

    return CUSTOM_EMOJI_RE.sub(repl, text or "")


def entities_to_html(text: str, entities) -> str:
    """Render Telethon message entities (bold/italic/blockquote/custom emoji) as Telegram HTML.

    Unsupported entities are dropped; text is escaped.
    """
    if not text:
        return ""
    opens: dict[int, list[tuple[int, str]]] = {}
    closes: dict[int, list[tuple[int, str]]] = {}
    for entity in entities or ():
        kind = type(entity).__name__
        start = utf16_to_index(text, int(getattr(entity, "offset", 0)))
        end = utf16_to_index(text, int(getattr(entity, "offset", 0)) + int(getattr(entity, "length", 0)))
        if start >= end:
            continue
        if kind == "MessageEntityBold":
            tags = ("<b>", "</b>")
        elif kind == "MessageEntityItalic":
            tags = ("<i>", "</i>")
        elif kind == "MessageEntityBlockquote":
            tags = ("<blockquote>", "</blockquote>")
        elif kind == "MessageEntityCustomEmoji" and getattr(entity, "document_id", None):
            tags = (f'<tg-emoji emoji-id="{int(entity.document_id)}">', "</tg-emoji>")
        else:
            continue
        opens.setdefault(start, []).append((end, tags[0]))
        closes.setdefault(end, []).append((start, tags[1]))
    out: list[str] = []
    for index in range(len(text) + 1):
        for _start, closing in sorted(closes.get(index, ()), key=lambda pair: pair[0], reverse=True):
            out.append(closing)
        for _end, opening in sorted(opens.get(index, ()), key=lambda pair: pair[0], reverse=True):
            out.append(opening)
        if index < len(text):
            out.append(html.escape(text[index], quote=False))
    return "".join(out).strip()


def truncate_html_caption(body_html: str, limit: int = 1024) -> str:
    """Return ``body_html`` if its visible length fits ``limit``, else a plain, escaped excerpt."""
    if utf16_len(plain_multiline(body_html)) <= limit:
        return body_html
    excerpt = plain_multiline(body_html)
    while utf16_len(excerpt) > limit - 1:
        excerpt = excerpt[: int(len(excerpt) * 0.9)]
    return html.escape(excerpt.rstrip(), quote=False) + "…"
