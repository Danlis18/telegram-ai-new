"""Every ordinary emoji of a post becomes a Premium one, as Telegram Premium users post.

Where the Premium twin of an emoji comes from, in order:
1. packs the owner added in the bot;
2. Telegram's own sets (forum topic icons, emoji statuses): one consistent style, correctly labelled;
3. Telegram's suggestions for that emoji.

Packs installed on the Premium account are not used: that account may hold anyone's packs, ads included.
Advertising packs (bookmakers, casinos, bonuses) and packs the owner blocked are never used, and their
emoji already in a post are turned back into ordinary ones before it is published.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import Counter
from dataclasses import dataclass

from app.core.text import CUSTOM_EMOJI_RE, emoji_key, fallback_emoji, ordinary_emoji, premiumize
from app.services.publishing.senders import OFFICIAL_EMOJI

log = logging.getLogger(__name__)

PACKS_KEY = "premium_emoji_packs"  # short names the owner added
BLOCKED_KEY = "premium_emoji_blocked"  # short names the owner blocked
USED_KEY = "premium_emoji_used"  # packs whose emoji went into posts: {id: {short, title, count}}
FRESH = 6 * 3600  # packs are read again after this many seconds
RETRY = 600  # after a failed read
SEARCH_CANDIDATES = 12
LOOKUP_SECONDS = 25  # a post is never held longer than this for its emoji
OFFER_LIMIT = 80
USED_LIMIT = 30
_AD_RE = re.compile(
    r"bet|casino|казин|slot|слот|spin|спін|спин|депозит|deposit|bonus|бонус|promo|промо|ставк|джекпот|jackpot|poker|покер"
    r"|1win|pin.?up|favbet|parimatch|vbet|ggbet|melbet|mostbet|fonbet|johnbit|cosmolot|космолот|букмек|bookmak",
    re.IGNORECASE,
)
_LINK_RE = re.compile(r"(?:t\.me|telegram\.me)/(?:addemoji|addstickers)/([A-Za-z0-9_]{1,64})", re.IGNORECASE)
_NAME_RE = re.compile(r"[A-Za-z0-9_]{1,64}")


@dataclass
class Pack:
    id: int
    short_name: str
    title: str
    emoji: list[tuple[str, int]]

    @property
    def link(self) -> str:
        return f"https://t.me/addemoji/{self.short_name}" if self.short_name else ""


class PackError(ValueError):
    """A pack link the owner sent cannot be used; the message says why."""


def pack_name(value: str) -> str:
    """The short name in ``t.me/addemoji/NAME``, ``t.me/addstickers/NAME`` or a bare name."""
    value = (value or "").strip()
    match = _LINK_RE.search(value)
    if match:
        return match.group(1)
    if _NAME_RE.fullmatch(value):
        return value
    raise PackError("Надішли посилання на набір: t.me/addemoji/…")


def is_advertising(pack: Pack) -> bool:
    return bool(_AD_RE.search(f"{pack.title} {pack.short_name}"))


def _labels(count: int, total: int) -> bool:
    """A pack that gives many emoji one alt (club crests all marked ⚽) uses it as a label, not as that emoji."""
    return count > 3 or (total >= 3 and count / total > 0.5)


def _usable(pack: Pack) -> dict[str, int]:
    counts = Counter(emoji_key(alt) for alt, _ in pack.emoji)
    found: dict[str, int] = {}
    for alt, emoji_id in pack.emoji:
        key = emoji_key(alt)
        if key and not _labels(counts[key], len(pack.emoji)):
            found.setdefault(key, int(emoji_id))
    return found


class PremiumEmoji:
    def __init__(self, premium, workspace=None) -> None:
        self.premium = premium
        self.workspace = workspace
        self._map: dict[str, int] = {}  # emoji -> custom emoji id, from the owner's and Telegram's own packs
        self._loaded_at = float("-inf")
        self._found: dict[str, int | None] = {}  # Telegram's suggestions, remembered
        self._packs: dict[int, Pack] = {}
        self._pack_of: dict[int, int] = {}  # custom emoji id -> pack id
        self._lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        return bool(getattr(self.premium, "configured", False))

    # ---- owner's lists -------------------------------------------------------------------------------
    async def _list(self, key: str) -> list[str]:
        if self.workspace is None:
            return []
        try:
            value = json.loads(await self.workspace.get_global(key, "[]") or "[]")
        except ValueError:
            return []
        return [str(item) for item in value] if isinstance(value, list) else []

    async def _save_list(self, key: str, items: list[str]) -> None:
        await self.workspace.set_global(key, json.dumps(list(dict.fromkeys(items)), ensure_ascii=False))

    async def _blocked(self) -> set[str]:
        return {name.casefold() for name in await self._list(BLOCKED_KEY)}

    def _allowed(self, pack: Pack, blocked: set[str]) -> bool:
        return pack.short_name.casefold() not in blocked and not is_advertising(pack)

    def _changed(self) -> None:
        self._loaded_at = float("-inf")
        self._found.clear()

    async def add_pack(self, link: str) -> tuple[Pack, int]:
        """Add the owner's pack; returns it and how many of its emoji can be used."""
        name = pack_name(link)
        try:
            pack = await self._read(name)
        except Exception as exc:
            raise PackError("Не вдалося відкрити цей набір. Перевір посилання.") from exc
        if not pack.emoji:
            raise PackError("Це набір стікерів, а не emoji. Потрібне посилання t.me/addemoji/…")
        if is_advertising(pack):
            raise PackError("Схоже на рекламний набір (ставки, казино, бонуси), такі не використовую.")
        await self._save_list(PACKS_KEY, [*await self._list(PACKS_KEY), pack.short_name])
        await self._save_list(BLOCKED_KEY, [n for n in await self._list(BLOCKED_KEY) if n.casefold() != pack.short_name.casefold()])
        self._changed()
        return pack, len(_usable(pack))

    async def remove_pack(self, short_name: str) -> None:
        await self._save_list(PACKS_KEY, [n for n in await self._list(PACKS_KEY) if n.casefold() != short_name.casefold()])
        self._changed()

    async def block(self, short_name: str) -> None:
        await self._save_list(BLOCKED_KEY, [*await self._list(BLOCKED_KEY), short_name])
        await self._save_list(PACKS_KEY, [n for n in await self._list(PACKS_KEY) if n.casefold() != short_name.casefold()])
        self._changed()

    async def unblock(self, short_name: str) -> None:
        await self._save_list(BLOCKED_KEY, [n for n in await self._list(BLOCKED_KEY) if n.casefold() != short_name.casefold()])
        self._changed()

    async def owner_packs(self) -> list[str]:
        return await self._list(PACKS_KEY)

    async def blocked_packs(self) -> list[str]:
        return await self._list(BLOCKED_KEY)

    async def used_packs(self) -> list[dict]:
        """Packs whose emoji went into posts, most used first: ``{id, short, title, count}``."""
        if self.workspace is None:
            return []
        try:
            used = json.loads(await self.workspace.get_global(USED_KEY, "{}") or "{}")
        except ValueError:
            return []
        rows = [{"id": int(key), **value} for key, value in used.items()] if isinstance(used, dict) else []
        return sorted(rows, key=lambda row: -int(row.get("count") or 0))

    # ---- making a post Premium -----------------------------------------------------------------------
    async def offer(self) -> list[str]:
        """Emoji with a twin in the owner's and Telegram's own packs, for the editor to choose from."""
        if not self.enabled:
            return []
        try:
            async with asyncio.timeout(LOOKUP_SECONDS):
                await self._load()
        except Exception:
            log.warning("Premium emoji packs are not available", exc_info=True)
        return list(self._map)[:OFFER_LIMIT]

    async def apply(self, html_text: str) -> str:
        """``html_text`` with ordinary emoji made Premium and emoji of blocked or advertising packs made ordinary."""
        if not self.enabled or not html_text:
            return html_text
        ids: dict[str, int | None] = {}
        try:
            async with asyncio.timeout(LOOKUP_SECONDS):
                await self._load()
                try:
                    html_text = await self._drop_unwanted(html_text)
                except Exception:
                    log.warning("Premium emoji of the post were not checked", exc_info=True)
                for key in dict.fromkeys(ordinary_emoji(html_text)):
                    ids[key] = self._map.get(key) or await self._search(key)
        except Exception:
            log.warning("Premium emoji lookup failed", exc_info=True)
        missing = [key for key in dict.fromkeys(ordinary_emoji(html_text)) if not ids.get(key)]
        if missing:
            log.info("No Premium twin for %s", " ".join(missing))
        result = premiumize(html_text, {key: value for key, value in ids.items() if value})
        await self._count_use(result)
        return result

    async def _read(self, pack) -> Pack:
        found = await self.premium.emoji_pack(pack)
        pack = Pack(int(found.id), found.short_name, found.title, list(found.emoji))
        self._packs[pack.id] = pack
        for _, emoji_id in pack.emoji:
            self._pack_of[int(emoji_id)] = pack.id
        return pack

    async def _load(self) -> None:
        if time.monotonic() - self._loaded_at < FRESH:
            return
        async with self._lock:
            if time.monotonic() - self._loaded_at < FRESH:
                return
            blocked = await self._blocked()
            found: dict[str, int] = {}
            failed = False
            for name in [*await self._list(PACKS_KEY), *OFFICIAL_EMOJI]:
                try:
                    pack = await self._read(name)
                except Exception:
                    failed = True
                    log.warning("Premium emoji pack %s is not available", name, exc_info=True)
                    continue
                if self._allowed(pack, blocked):
                    for key, emoji_id in _usable(pack).items():
                        found.setdefault(key, emoji_id)
            self._map = found
            self._loaded_at = time.monotonic() - (FRESH - RETRY if failed and not found else 0)
            self._found.clear()
            log.info("Premium emoji: %s from the owner's and Telegram's packs", len(found))

    async def _pack(self, ref) -> Pack:
        pack_id = getattr(ref, "id", None)
        if pack_id is not None and int(pack_id) in self._packs:
            return self._packs[int(pack_id)]
        return await self._read(ref)

    async def _search(self, key: str) -> int | None:
        """Telegram's best suggestion for the emoji from a pack that is allowed and uses it as that emoji."""
        if key in self._found:
            return self._found[key]
        ids = (await self.premium.search_emoji(key))[:SEARCH_CANDIDATES]
        found = None
        if ids:
            blocked = await self._blocked()
            order = {emoji_id: index for index, emoji_id in enumerate(ids)}
            for emoji_id, alt, ref in sorted(await self.premium.emoji_documents(ids), key=lambda item: order.get(item[0], len(order))):
                if emoji_key(alt) != key:
                    continue
                pack = await self._pack(ref)
                counts = Counter(emoji_key(a) for a, _ in pack.emoji)
                if self._allowed(pack, blocked) and not _labels(counts[key], len(pack.emoji)):
                    found = int(emoji_id)
                    break
        self._found[key] = found
        return found

    async def _drop_unwanted(self, html_text: str) -> str:
        """Premium emoji from blocked or advertising packs become their ordinary emoji."""
        ids = {int(match.group("id")) for match in CUSTOM_EMOJI_RE.finditer(html_text)}
        unknown = [emoji_id for emoji_id in ids if emoji_id not in self._pack_of]
        if unknown:
            for emoji_id, _, ref in await self.premium.emoji_documents(unknown):
                self._pack_of[int(emoji_id)] = (await self._pack(ref)).id
        blocked = await self._blocked()
        unwanted = {
            emoji_id
            for emoji_id in ids
            if (pack := self._packs.get(self._pack_of.get(emoji_id, -1))) is not None and not self._allowed(pack, blocked)
        }
        if not unwanted:
            return html_text
        return CUSTOM_EMOJI_RE.sub(
            lambda m: fallback_emoji(m.group("fallback")) if int(m.group("id")) in unwanted else m.group(0), html_text
        )

    async def _count_use(self, html_text: str) -> None:
        """Remember which packs posts use, so the owner can see them and block a bad one."""
        if self.workspace is None:
            return
        packs = Counter(
            self._pack_of[emoji_id]
            for match in CUSTOM_EMOJI_RE.finditer(html_text)
            if (emoji_id := int(match.group("id"))) in self._pack_of
        )
        if not packs:
            return
        try:
            used = json.loads(await self.workspace.get_global(USED_KEY, "{}") or "{}")
            used = used if isinstance(used, dict) else {}
            for pack_id, count in packs.items():
                pack = self._packs[pack_id]
                row = used.get(str(pack_id)) or {"count": 0}
                used[str(pack_id)] = {"short": pack.short_name, "title": pack.title, "count": int(row["count"]) + count}
            keep = sorted(used.items(), key=lambda item: -int(item[1]["count"]))[:USED_LIMIT]
            await self.workspace.set_global(USED_KEY, json.dumps(dict(keep), ensure_ascii=False))
        except Exception:
            log.warning("Premium emoji use was not recorded", exc_info=True)
