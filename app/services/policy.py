"""Deterministic editorial rules and posting quotas (no AI involved)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.core.text import plain
from app.core.timeutil import from_db, utc_now
from app.db import PostsRepo
from app.db.workspace import PERIODS, WorkspaceSettings

# ---- content filters ------------------------------------------------------------------

_AD_TAG_RE = re.compile(r"(?i)(#реклама|#промо|#promo|#advertising|#ad\b|#партнер|#sponsored)")
_URL_RE = re.compile(r"(?i)(https?://\S+|www\.\S+|t\.me/\S+|telegram\.me/\S+)")
_BOOKMAKER_RE = re.compile(r"(?i)(bet\s*king|бет\s*кінг|беткінг)")

# Russia-related content is never published (applies to every workspace). Endings are listed
# explicitly because a bare "росс"/"росі" stem would also match the surname Rossi (Россі, Росси).
RUSSIA_RE = re.compile(
    r"(?iu)\b(?:росі(?:я|ї|ю|єю|йськ\w*|ян\w*)|росс(?:ия|ии|ию|ией|ийск\w*|иян\w*)|"
    r"збірн\w*\s+росі\w*|сборн\w*\s+росси\w*|рф\b|москв\w*|московськ\w*|московск\w*|russia\b|russian\w*)"
)
# Club and city names are ambiguous in ordinary posts (CSKA Sofia, Spartak Trnava), so they
# apply only to international feeds and fixtures, as in earlier releases.
GEO_NAMES_RE = re.compile(
    r"(?iu)\b(?:russian premier league|russia fnl|fnl(?: 2)?|zenit|spartak(?: moscow)?|cska(?: moscow)?|"
    r"lokomotiv(?: moscow)?|dynamo moscow|rubin kazan|krasnodar|rostov|akhmat|sochi|sevastopol|yalta)\b"
)
_TZ_LABEL_RE = re.compile(
    r"(?iu)\s*\(?\s*(?:за\s+)?(?:московським|московским)\s+часом\s*\)?"
    r"|\s*\(?\s*\b(?:мск|msk|utc(?:[+-]\d{1,2})?|gmt(?:[+-]\d{1,2})?|cet|cest|eet|eest|est|edt|pst|pdt)\b\s*\)?"
)
_TOKEN_RE = re.compile(r"[a-zа-яіїєґ0-9]+", re.IGNORECASE)
_STOP = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "that",
    "this",
    "after",
    "about",
    "його",
    "який",
    "яка",
    "які",
    "було",
    "буде",
    "проти",
    "також",
    "через",
    "після",
    "перед",
    "щодо",
    "вона",
    "вони",
    "свій",
    "своєї",
    "свого",
    "що",
    "як",
    "на",
    "та",
    "від",
    "для",
    "при",
    "він",
    "вже",
    "ще",
    "але",
    "або",
}


def sanitize_source(text: str) -> str:
    cleaned = _BOOKMAKER_RE.sub("", text or "")
    cleaned = re.sub(r"(?i)\S*betking\S*", "", cleaned)
    return "\n".join(line.rstrip() for line in cleaned.splitlines()).strip()


# The ending a channel puts under every post: its name, a link, «підпишись». Not part of the news.
_FOOTER_LINK_RE = re.compile(r"(?i)(@[a-z0-9_]{4,}|https?://|www\.|t\.me/|telegram\.me/)")
_FOOTER_CTA_RE = re.compile(
    r"(?iu)(підпис|подпис|subscribe|приєдну|присоедин|наш\s+(?:канал|чат|сайт|інстаграм|инстаграм)|читайте\s+нас|"
    r"більше\s+новин|больше\s+новостей|джерело\s*:|источник\s*:|source\s*:|follow\s+us)"
)
_HTML_TAG_RE = re.compile(r"<(/?)([a-z-]+)[^>]*>", re.IGNORECASE)
FOOTER_LINE_LIMIT = 90  # a longer line is news, not a signature
FOOTER_MAX_LINES = 4


def letters(text: str) -> str:
    """Letters and digits only, case-folded: «🥇 SPECTATOR SPORTS» and «spectator_sports» compare equal."""
    return re.sub(r"[\W_]+", "", (text or "").casefold())


def source_handle(source: str) -> str:
    value = (source or "").removeprefix("web:").removeprefix("@")
    return letters(value.rstrip("/").rsplit("/", 1)[-1])


def last_line(text_html: str) -> str:
    """The last visible line, as :func:`letters`; used to learn a channel's repeated ending."""
    lines = [line for line in plain_lines(text_html) if line]
    return letters(lines[-1]) if lines and len(lines[-1]) <= FOOTER_LINE_LIMIT else ""


def plain_lines(text_html: str) -> list[str]:
    return [plain(line) for line in (text_html or "").split("\n")]


def _balanced(line_html: str) -> bool:
    stack: list[str] = []
    for closing, name in _HTML_TAG_RE.findall(line_html):
        if not closing:
            stack.append(name.lower())
        elif not stack or stack.pop() != name.lower():
            return False
    return not stack


def _is_footer(line_html: str, handle: str, known_endings: frozenset[str] | set[str]) -> bool:
    text = plain(line_html)
    if not text or len(text) > FOOTER_LINE_LIMIT or not _balanced(line_html):
        return False
    folded = letters(text)
    return bool(
        (len(handle) >= 4 and handle in folded)
        or _FOOTER_LINK_RE.search(text)
        or _FOOTER_CTA_RE.search(text)
        or (folded and folded in known_endings)
    )


def strip_source_footer(text_html: str, source: str, known_endings: frozenset[str] | set[str] = frozenset()) -> str:
    """Remove the source channel's own ending (its name, links, «підпишись») from a news text.

    ``known_endings`` are last lines this channel already used under other posts.
    """
    lines = (text_html or "").strip().split("\n")
    handle = source_handle(source)
    removed = 0
    while lines and removed < FOOTER_MAX_LINES:
        if not plain(lines[-1]):
            lines.pop()
        elif _is_footer(lines[-1], handle, known_endings):
            lines.pop()
            removed += 1
        else:
            break
    result = "\n".join(lines).strip()
    return result if plain(result) else (text_html or "").strip()


def advertising_reason(text: str) -> str | None:
    if _AD_TAG_RE.search(text or ""):
        return "advertising hashtag"
    if _URL_RE.search(sanitize_source(text)):
        return "external link"
    return None


def is_blocked_geo(text: str) -> bool:
    """Stricter check for international feeds and fixtures: also blocks club and city names."""
    return is_russia_related(text) or bool(GEO_NAMES_RE.search(text or ""))


def is_russia_related(text: str) -> bool:
    return bool(RUSSIA_RE.search(text or ""))


def strip_timezone_labels(text: str) -> str:
    value = _TZ_LABEL_RE.sub("", text or "")
    return re.sub(r"[ \t]{2,}", " ", value).strip()


def tokens(text: str) -> set[str]:
    words = _TOKEN_RE.findall((text or "").casefold())
    return {w[:7] for w in words if len(w) >= 4 and w not in _STOP}


def dedupe_key(text: str, limit: int = 40) -> str:
    """Compact, order-independent token signature stored with each candidate."""
    return " ".join(sorted(tokens(text))[:limit])


def similarity(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / max(1, min(len(a), len(b)))


def find_near_duplicate(candidate: str, recent: list[dict], threshold: float = 0.62) -> dict | None:
    """The recent post telling the same story (several channels repost news), if any."""
    probe = tokens(candidate)
    if len(probe) < 5:
        return None
    return next((row for row in recent if row.get("dedupe_key") and similarity(probe, set(row["dedupe_key"].split())) >= threshold), None)


def is_near_duplicate(candidate: str, recent_keys: list[str], threshold: float = 0.62) -> bool:
    return find_near_duplicate(candidate, [{"dedupe_key": key} for key in recent_keys], threshold) is not None


# ---- quotas --------------------------------------------------------------------------------


def current_period(tz: ZoneInfo, now: datetime | None = None) -> str | None:
    hour = (now or utc_now()).astimezone(tz).hour
    for key, (start, end, _, _) in PERIODS.items():
        if start <= hour < end:
            return key
    return None


def period_bounds(period: str, tz: ZoneInfo, now: datetime | None = None) -> tuple[datetime, datetime]:
    local = (now or utc_now()).astimezone(tz)
    start_h, end_h, _, _ = PERIODS[period]
    start = datetime.combine(local.date(), time(start_h), tzinfo=tz)
    end = (
        datetime.combine(local.date() + timedelta(days=1), time(0), tzinfo=tz)
        if end_h == 24
        else datetime.combine(local.date(), time(end_h), tzinfo=tz)
    )
    return start, end


@dataclass(frozen=True)
class QuotaDecision:
    allowed: bool
    period: str | None
    count: int = 0
    quota: int = 0
    reason: str = ""
    wait_minutes: int = 0


class QuotaPolicy:
    def __init__(self, posts: PostsRepo, tz: ZoneInfo) -> None:
        self.posts = posts
        self.tz = tz

    async def check(
        self, user_id: int, ws: WorkspaceSettings, *, check_cooldown: bool = True, now: datetime | None = None
    ) -> QuotaDecision:
        now = now or utc_now()
        period = current_period(self.tz, now)
        if not period:
            return QuotaDecision(False, None, reason="night")
        start, end = period_bounds(period, self.tz, now)
        quota = ws.quotas[period]
        count = await self.posts.count_active_between(user_id, start, end)
        if count >= quota:
            return QuotaDecision(False, period, count, quota, reason="quota")
        delay = ws.delays[period]
        if check_cooldown and delay > 0:
            last = from_db(await self.posts.last_active_between(user_id, start, end))
            if last is not None:
                ready_at = last + timedelta(minutes=delay)
                if now < ready_at:
                    wait = int((ready_at - now).total_seconds() // 60) + 1
                    return QuotaDecision(False, period, count, quota, reason="cooldown", wait_minutes=wait)
        return QuotaDecision(True, period, count, quota)

    async def overview(self, user_id: int, ws: WorkspaceSettings, now: datetime | None = None) -> dict[str, dict]:
        result = {}
        for key, (_, _, label, _) in PERIODS.items():
            start, end = period_bounds(key, self.tz, now)
            result[key] = {
                "label": label,
                "quota": ws.quotas[key],
                "delay_minutes": ws.delays[key],
                "count": await self.posts.count_active_between(user_id, start, end),
            }
        return result
