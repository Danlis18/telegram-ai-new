"""Telegram Premium custom emoji: learning aliases from sources and resolving them for generated posts."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import Counter

from app.core.text import CUSTOM_EMOJI_RE, emoji_key, fallback_emoji, ordinary_emoji, plain, premiumize, utf16_to_index
from app.db import FeedbackRepo

log = logging.getLogger(__name__)

PACKS_FRESH = 6 * 3600  # the Premium account's packs are read again after this many seconds
PACKS_RETRY = 600  # after a failed read
SEARCH_CANDIDATES = 12
LOOKUP_SECONDS = 25  # a post is never held longer than this for its emoji
OFFER_LIMIT = 80


def _labels(count: int, total: int) -> bool:
    """A pack that gives many emoji one alt (club crests all marked ⚽) uses it as a label, not as that emoji."""
    return count > 3 or count / max(1, total) > 0.5


def _usable(pack: list[tuple[str, int]]) -> dict[str, int]:
    counts = Counter(emoji_key(alt) for alt, _ in pack)
    found: dict[str, int] = {}
    for alt, emoji_id in pack:
        key = emoji_key(alt)
        if key and not _labels(counts[key], len(pack)):
            found.setdefault(key, int(emoji_id))
    return found


class PremiumEmoji:
    """Every ordinary emoji of a post becomes a Premium one, as Telegram Premium users post.

    The twin of an emoji comes from the custom emoji packs added on the Premium account first,
    then from Telegram's own suggestions for it. A post never waits long for them: an emoji
    without a twin stays ordinary.
    """

    def __init__(self, premium) -> None:
        self.premium = premium
        self._packs: dict[str, int] = {}
        self._packs_at = float("-inf")
        self._found: dict[str, int | None] = {}
        self._sets: dict[object, tuple[Counter, int]] = {}
        self._lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        return bool(getattr(self.premium, "configured", False))

    async def offer(self) -> list[str]:
        """The emoji the Premium account's packs have, for the editor to prefer."""
        if not self.enabled:
            return []
        try:
            async with asyncio.timeout(LOOKUP_SECONDS):
                await self._load_packs()
        except Exception:
            log.warning("Premium emoji packs are not available", exc_info=True)
        return list(self._packs)[:OFFER_LIMIT]

    async def apply(self, html_text: str) -> str:
        """``html_text`` with its ordinary emoji made Premium where a twin is known."""
        keys = list(dict.fromkeys(ordinary_emoji(html_text))) if self.enabled and html_text else []
        if not keys:
            return html_text
        ids: dict[str, int | None] = {}
        try:
            async with asyncio.timeout(LOOKUP_SECONDS):
                for key in keys:
                    ids[key] = await self._find(key)
        except Exception:
            log.warning("Premium emoji lookup failed", exc_info=True)
        missing = [key for key in keys if not ids.get(key)]
        if missing:
            log.info("No Premium twin for %s", " ".join(missing))
        return premiumize(html_text, {key: value for key, value in ids.items() if value})

    async def _find(self, key: str) -> int | None:
        if key in self._found:
            return self._found[key]
        await self._load_packs()
        found = self._packs.get(key) or await self._search(key)
        self._found[key] = found
        return found

    async def _load_packs(self) -> None:
        if time.monotonic() - self._packs_at < PACKS_FRESH:
            return
        async with self._lock:
            if time.monotonic() - self._packs_at < PACKS_FRESH:
                return
            try:
                packs = await self.premium.emoji_packs()
            except Exception:
                self._packs_at = time.monotonic() - PACKS_FRESH + PACKS_RETRY
                raise
            found: dict[str, int] = {}
            for pack in packs:
                for key, emoji_id in _usable(pack).items():
                    found.setdefault(key, emoji_id)
            self._packs, self._packs_at = found, time.monotonic()
            self._found.clear()  # an emoji missing before may be in a newly added pack
            log.info("Premium emoji: %s from %s packs of the Premium account", len(found), len(packs))

    async def _search(self, key: str) -> int | None:
        """Telegram's best suggestion for the emoji, skipping packs that use it as a label."""
        ids = (await self.premium.search_emoji(key))[:SEARCH_CANDIDATES]
        if not ids:
            return None
        order = {emoji_id: index for index, emoji_id in enumerate(ids)}
        documents = sorted(await self.premium.emoji_documents(ids), key=lambda item: order.get(item[0], len(order)))
        for emoji_id, alt, pack in documents:
            if emoji_key(alt) != key:
                continue
            counts, total = await self._pack(pack)
            if not _labels(counts[key], total):
                return int(emoji_id)
        return None

    async def _pack(self, pack) -> tuple[Counter, int]:
        ref = getattr(pack, "id", None) or repr(pack)
        if ref not in self._sets:
            items = await self.premium.emoji_pack(pack)
            self._sets[ref] = (Counter(emoji_key(alt) for alt, _ in items), len(items))
        return self._sets[ref]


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
