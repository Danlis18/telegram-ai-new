"""Final post rendering and conversion of Telegram HTML into MTProto entities."""

from __future__ import annotations

from html.parser import HTMLParser

from telethon.tl import types

from app.core.text import safe_signature, utf16_len
from app.services.ai.editor import normalize_post_html


def render_post(body_html: str | None, signature_html: str | None = None) -> str:
    body = normalize_post_html(body_html or "")
    signature = safe_signature(signature_html)
    if body and signature:
        return f"{body}\n\n{signature}"
    return body or signature


_ALIASES = {"strong": "b", "em": "i", "ins": "u", "strike": "s", "del": "s", "tg-spoiler": "spoiler"}
_SUPPORTED = {"b", "i", "u", "s", "spoiler", "blockquote", "a", "tg-emoji", "code", "pre"}


class _Parser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.units = 0
        self.stack: list[dict] = []
        self.entities: list = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)
        self.units += utf16_len(data)

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = _ALIASES.get(tag.lower(), tag.lower())
        if tag == "br":
            self.handle_data("\n")
            return
        if tag not in _SUPPORTED:
            return
        attrs_dict = {str(k).lower(): (v or "") for k, v in attrs}
        entry: dict = {"tag": tag, "start": self.units}
        if tag == "a":
            entry["href"] = attrs_dict.get("href", "")
        elif tag == "tg-emoji":
            value = attrs_dict.get("emoji-id", "")
            if not value.isdigit():
                return
            entry["emoji_id"] = int(value)
        self.stack.append(entry)

    def handle_endtag(self, tag: str) -> None:
        tag = _ALIASES.get(tag.lower(), tag.lower())
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index]["tag"] == tag:
                entry = self.stack.pop(index)
                break
        else:
            return
        offset, length = int(entry["start"]), self.units - int(entry["start"])
        if length <= 0:
            return
        factory = {
            "b": types.MessageEntityBold,
            "i": types.MessageEntityItalic,
            "u": types.MessageEntityUnderline,
            "s": types.MessageEntityStrike,
            "spoiler": types.MessageEntitySpoiler,
            "blockquote": types.MessageEntityBlockquote,
            "code": types.MessageEntityCode,
        }.get(tag)
        if factory is not None:
            self.entities.append(factory(offset, length))
        elif tag == "pre":
            self.entities.append(types.MessageEntityPre(offset, length, ""))
        elif tag == "a" and entry.get("href"):
            self.entities.append(types.MessageEntityTextUrl(offset, length, entry["href"]))
        elif tag == "tg-emoji":
            self.entities.append(types.MessageEntityCustomEmoji(offset, length, int(entry["emoji_id"])))


def html_to_mtproto(value: str) -> tuple[str, list]:
    """Telegram HTML -> (text, entities) for Telethon ``formatting_entities``."""
    parser = _Parser()
    parser.feed(value or "")
    parser.close()
    text = "".join(parser.parts)
    # Telegram trims leading/trailing whitespace; keep offsets consistent by stripping only the tail.
    return text.rstrip(), sorted(parser.entities, key=lambda e: (e.offset, -e.length))
