"""Telegram Premium custom emoji: learning aliases from sources and resolving them for generated posts."""

from __future__ import annotations

import logging
import re

from app.core.text import CUSTOM_EMOJI_RE, fallback_emoji, plain, utf16_to_index
from app.db import FeedbackRepo

log = logging.getLogger(__name__)

_LABEL_STOP_RE = re.compile(r"\s*(?:—|–|\||\s[-:]\s|\d{1,2}:\d{2})\s*")
_GENERIC = {"sport", "football", "soccer", "live", "today", "match", "news"}


def _label_candidates(raw: str) -> list[str]:
    raw = plain(raw).strip(" \t\r\n:—–-|•·")
    if not raw:
        return []
    raw = _LABEL_STOP_RE.split(raw, maxsplit=1)[0]
    raw = re.sub(r"\([^)]{0,24}\)", "", raw).strip()
    words = raw.split()
    candidates = []
    if 1 <= len(words) <= 6:
        candidates.append(" ".join(words))
    if len(words) >= 2:
        candidates.append(" ".join(words[:2]))
    if len(words) >= 3:
        candidates.append(" ".join(words[:3]))
    return [c[:64] for c in dict.fromkeys(candidates) if c.casefold() not in _GENERIC and len(c) >= 2]


class EmojiService:
    def __init__(self, feedback: FeedbackRepo) -> None:
        self.feedback = feedback

    async def learn_from_entities(self, text: str, entities, *, source: str) -> int:
        """Remember "<custom emoji> Label" pairs seen in source posts (e.g. a club crest before its name)."""
        learned = 0
        for entity in entities or ():
            emoji_id = getattr(entity, "document_id", None)
            if not emoji_id or type(entity).__name__ != "MessageEntityCustomEmoji":
                continue
            start = utf16_to_index(text, int(entity.offset))
            end = utf16_to_index(text, int(entity.offset) + int(entity.length))
            line_end = text.find("\n", end)
            label = text[end : line_end if line_end >= 0 else min(len(text), end + 64)]
            for alias in _label_candidates(label):
                await self.feedback.remember_alias(alias, str(emoji_id), text[start:end].strip() or "⚽", source=source, confidence=86)
                learned += 1
        return learned

    async def learn_from_html(self, html_text: str, *, source: str) -> None:
        for match in re.finditer(CUSTOM_EMOJI_RE.pattern + r"\s*(?P<label>[^\n<]{1,64})?", html_text or "", re.I | re.S):
            for alias in _label_candidates(match.group("label") or ""):
                await self.feedback.remember_alias(
                    alias, match.group("id"), fallback_emoji(match.group("fallback")), source=source, confidence=72
                )

    async def resolve(self, aliases: list[str], fallback: str) -> str:
        row = await self.feedback.resolve_alias(aliases)
        if not row:
            return fallback
        return f'<tg-emoji emoji-id="{row["emoji_id"]}">{(row["fallback"] or fallback)[:8]}</tg-emoji>'

    async def palette(self, user_id: int, limit: int = 24) -> list[dict]:
        found: dict[str, str] = {}
        for text in await self.feedback.emoji_palette(user_id, limit):
            for match in CUSTOM_EMOJI_RE.finditer(text):
                found.setdefault(match.group("id"), fallback_emoji(match.group("fallback"))[:8])
                if len(found) >= limit:
                    return [{"id": k, "fallback": v} for k, v in found.items()]
        return [{"id": k, "fallback": v} for k, v in found.items()]
