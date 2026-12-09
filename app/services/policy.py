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

# ---- bookmakers, casinos and their legal notice ------------------------------------------------
# Bookmakers and casinos sponsor many sports channels: their brand, a promo line and the legal notice
# («Участь в азартних іграх може викликати ігрову залежність… ТОВ «…» Ліцензія…») ride along with the news.
# None of it is news, so it is cut out by code, never rewritten.
_BRAND_NAMES = (
    r"bet\s*king|бет\s*кінг|беткінг|беткинг|fav\s*bet|фав\s*бет|фавбет|pari\s*match|парі\s*матч|пари\s*матч|паріматч|париматч|"
    r"vbet|вбет|gg\s*bet|ггбет|mel\s*bet|мелбет|mostbet|мостбет|1\s*x\s*bet|1\s*х\s*бет|fon\s*bet|фонбет|22bet|betwinner|"
    r"bwin|bet\s*365|unibet|1win|leonbet|marathonbet|betfair|ladbrokes|william\s*hill|spinbetter|pin-?up|пін-?ап|пин-?ап|"
    r"cosmolot|космолот|slots?\s*city|слотс?\s*сіті|слотс\s*ю\.?\s*ей\.?|first\s*casino|фьорст\s*казино|"
    r"champion\s*casino|vulkan\s*casino|казино\s*вулкан|supergra|супергра|спектатор|латерал"
)
# Any word containing a brand goes: its hashtag, @channel and link too (tags around it stay). Ukrainian
# endings are allowed («від Беткінгу»), a longer word is another word («латеральний»).
_BRAND_RE = re.compile(rf"(?iu)[^\s<>]*(?<![а-яіїєґa-z])(?:{_BRAND_NAMES})[а-яіїєґ]{{0,3}}(?![а-яіїєґa-z])[^\s<>]*")
# Media brands that are also English words («spectators», «lateral ligament»): only as a brand is written.
_MEDIA_BRAND_RE = re.compile(
    r"[^\s<>]*(?:\b(?:SPECTATOR|Spectator)(?:\s+(?:SPORTS?|Sports?))?\b|\b(?:LATERAL|Lateral)\b|(?i:(?:[@#]|t\.me/)(?:lateral|spectator)\w*))[^\s<>]*"
)
_PROMO_RE = re.compile(
    r"(?iu)промокод|promo\s*code|фрі\s*спін|фріспін|фриспин|free\s*spins?|фрі\s*бет|фрібет|фрибет|free\s*bets?|депозит|"
    r"deposit|кешбек|кэшбек|cashback|джекпот|jackpot|казино|casino|букмекер|bookmaker|бонус\s+(?:на|до|за)\b"
)
_CALL_RE = re.compile(
    r"(?iu)👉|➡|→|https?://|t\.me/|переходь|переходи|забирай|отримай|отримуй|грай\b|грайте|роби\s+ставк|став\s+на|"
    r"реєструйся|зареєструйся|регистрируйся|кеф\b|коеф\w*\s+\d"
)
# Sentences of the legal notice. Each phrase is the notice's own, never a news fact: a story about a
# player's gambling addiction keeps its words.
_NOTICE_RE = re.compile(
    r"(?iu)може\s+викликати\s+ігров|может\s+вызвать\s+игров|відповідальн\w*\s+гр[иіа]\b|ответственн\w*\s+игр|"
    r"грайте\s+відповідально|играйте\s+ответственно|responsibl[ey]\s+gambl|gamble\s+responsibly|дотримуйтес\w*\s+правил|"
    r"соблюдайте\s+правил|ліцензі\w*\s+(?:на\s+провадження|кра[іи]л|№)|лицензи\w*\s+на\s+осуществлени|"
    r"строк\s+дії\s+ліцензі|срок\s+действия\s+лицензи|регулювання\s+азартних|регулированию\s+азартных|\bкра[іи]л\b|"
    r"^\W*тов\s*[«\"„]|^\W*(?:18|21)\s*\+\W*$"
)
_SENTENCE_RE = re.compile(r"(?<=[.!?…])\s+")
_TAG_ONLY_RE = re.compile(r"<[^<>]*>")
_EMPTY_PAIR_RE = re.compile(r"<(b|i|u|s|em|strong|code|blockquote)>\s*</\1>")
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


def _is_ad_line(text: str) -> bool:
    """A promo line: a bookmaker with a bonus or a call to act, or casino promo words."""
    branded = bool(_BRAND_RE.search(text) or _MEDIA_BRAND_RE.search(text))
    promo = len(_PROMO_RE.findall(text))
    return (branded and (promo > 0 or bool(_CALL_RE.search(text)))) or promo >= 2 or (promo > 0 and bool(_URL_RE.search(text)))


def _without_notice(line: str) -> str:
    """The line without the legal notice's sentences; their tags stay so the HTML keeps its shape."""
    sentences = _SENTENCE_RE.split(line)
    if not any(_NOTICE_RE.search(plain(s)) for s in sentences):
        return line
    kept = [s if not _NOTICE_RE.search(plain(s)) else "".join(_TAG_ONLY_RE.findall(s)) for s in sentences]
    return " ".join(part for part in kept if part)


def _punctuation_after(match: re.Match) -> str:
    """A removed brand token gives back the comma or dot it ended with: «став Беткінг, повідомила»."""
    token = match.group(0)
    return token[len(token.rstrip(",.!?;:)»")) :]


def _without_brands(line: str) -> str:
    cleaned = _MEDIA_BRAND_RE.sub(_punctuation_after, _BRAND_RE.sub(_punctuation_after, line))
    if cleaned == line:
        return line
    if len(re.findall(r"\w{2,}", plain(cleaned))) <= 1:  # what is left of «🥇 SPECTATOR SPORTS» or «⚽ Lateral Футбол»
        return "".join(_TAG_ONLY_RE.findall(cleaned))
    cleaned = re.sub(r"[ \t]{2,}", " ", _EMPTY_PAIR_RE.sub("", cleaned))
    return re.sub(r"[ \t]+([,.!?;])", r"\1", cleaned).strip()


def strip_gambling(text: str) -> str:
    """Cut out bookmaker and casino advertising, their brands and the gambling legal notice."""
    lines: list[str] = []
    carry = ""  # tags of a removed line, kept so the HTML stays balanced
    for raw in (text or "").splitlines():
        visible = plain(raw)
        line = _without_notice(raw)  # first: the notice's company and licence would make a news line look like an ad
        ad = _is_ad_line(plain(line))
        line = "".join(_TAG_ONLY_RE.findall(line)) if ad else _without_brands(line)
        if visible and not plain(line):  # nothing of the line is left but its tags
            if lines:
                lines[-1] += line
            else:
                carry += line
            continue
        lines.append(carry + line)
        carry = ""
    if carry and lines:
        lines[-1] += carry
    result = _EMPTY_PAIR_RE.sub("", "\n".join(lines))
    return re.sub(r"\n{3,}", "\n\n", result)


def sanitize_source(text: str) -> str:
    cleaned = strip_gambling(text or "")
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
    cleaned = sanitize_source(text)
    if _PROMO_RE.search(plain(text)) and len(letters(plain(cleaned))) < 25:
        return "gambling advertising"  # nothing but a bookmaker's or a casino's promo
    if _URL_RE.search(cleaned):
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
