"""Optional daily "top fixtures" post (football). Fetched once per day for all workspaces."""

from __future__ import annotations

import asyncio
import html
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

import httpx

from app.core.config import Settings
from app.core.health import ONLINE, WARNING, HealthRegistry
from app.core.timeutil import utc_now
from app.db import FeedbackRepo, WorkspaceRepo
from app.services.emoji import EmojiService
from app.services.policy import is_blocked_geo
from app.services.publishing.service import PublishingService, explain

log = logging.getLogger(__name__)

THESPORTSDB_DAY = "https://www.thesportsdb.com/api/v1/json/123/eventsday.php"
ESPN_SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/soccer/{league}/scoreboard"
TSD_LEAGUES = {
    "4328": ("Прем'єр-ліга", "🏴", 36),
    "4335": ("Ла Ліга", "🇪🇸", 33),
    "4332": ("Серія A", "🇮🇹", 30),
    "4331": ("Бундесліга", "🇩🇪", 30),
    "4334": ("Ліга 1", "🇫🇷", 26),
}
ESPN_LEAGUES = (
    ("uefa.champions", "Ліга чемпіонів", "🏆", 42),
    ("eng.1", "Прем'єр-ліга", "🏴", 36),
    ("esp.1", "Ла Ліга", "🇪🇸", 33),
    ("ita.1", "Серія A", "🇮🇹", 30),
    ("ger.1", "Бундесліга", "🇩🇪", 30),
    ("fra.1", "Ліга 1", "🇫🇷", 26),
    ("uefa.europa", "Ліга Європи", "🟠", 28),
    ("uefa.europa.conf", "Ліга конференцій", "🟢", 20),
)
FOCUS_RE = re.compile(
    r"(?iu)(champions league|europa league|conference league|premier league|la liga|serie a|bundesliga|"
    r"ligue 1|fa cup|copa del rey|coppa italia|dfb.?pokal|major league soccer|\bmls\b|liga mx|concacaf|"
    r"copa libertadores|copa sudamericana|uefa|euro)"
)
TEAM_WEIGHT = {
    "real madrid": 18,
    "barcelona": 18,
    "manchester city": 18,
    "manchester united": 17,
    "liverpool": 18,
    "arsenal": 17,
    "chelsea": 16,
    "tottenham hotspur": 14,
    "bayern munich": 18,
    "borussia dortmund": 14,
    "paris saint-germain": 17,
    "inter milan": 16,
    "internazionale": 16,
    "ac milan": 15,
    "juventus": 15,
    "atletico madrid": 15,
    "napoli": 14,
    "roma": 12,
    "newcastle united": 13,
    "benfica": 13,
    "porto": 12,
    "sporting cp": 12,
    "ajax": 11,
    "psv": 10,
    "shakhtar donetsk": 14,
    "dynamo kyiv": 13,
    "bayer leverkusen": 13,
    "rb leipzig": 11,
    "marseille": 11,
    "monaco": 10,
    "athletic club": 10,
    "real betis": 10,
    "sevilla": 10,
    "villarreal": 10,
}
TEAM_UK = {
    "Real Madrid": "Реал Мадрид",
    "Barcelona": "Барселона",
    "Manchester City": "Манчестер Сіті",
    "Manchester United": "Манчестер Юнайтед",
    "Liverpool": "Ліверпуль",
    "Arsenal": "Арсенал",
    "Chelsea": "Челсі",
    "Tottenham Hotspur": "Тоттенгем",
    "Bayern Munich": "Баварія",
    "Borussia Dortmund": "Боруссія Дортмунд",
    "Paris Saint-Germain": "ПСЖ",
    "PSG": "ПСЖ",
    "Inter Milan": "Інтер",
    "Internazionale": "Інтер",
    "AC Milan": "Мілан",
    "Juventus": "Ювентус",
    "Atletico Madrid": "Атлетіко",
    "Atlético Madrid": "Атлетіко",
    "Napoli": "Наполі",
    "Roma": "Рома",
    "Newcastle United": "Ньюкасл",
    "Benfica": "Бенфіка",
    "Porto": "Порту",
    "Sporting CP": "Спортінг",
    "Ajax": "Аякс",
    "PSV": "ПСВ",
    "Shakhtar Donetsk": "Шахтар",
    "Dynamo Kyiv": "Динамо Київ",
    "Dynamo Kiev": "Динамо Київ",
    "Bayer Leverkusen": "Баєр",
    "RB Leipzig": "РБ Лейпциг",
    "Marseille": "Марсель",
    "Monaco": "Монако",
    "Athletic Club": "Атлетік",
    "Real Betis": "Бетіс",
    "Sevilla": "Севілья",
    "Villarreal": "Вільярреал",
}
MONTHS = ("січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня", "вересня", "жовтня", "листопада", "грудня")
MAX_ATTEMPTS = 4
RETRY_DELAY = timedelta(minutes=20)


@dataclass
class Fixture:
    event_id: str
    league: str
    league_emoji: str
    league_weight: int
    kickoff: datetime
    home: str
    away: str

    @property
    def score(self) -> int:
        home, away = TEAM_WEIGHT.get(self.home.casefold(), 0), TEAM_WEIGHT.get(self.away.casefold(), 0)
        bonus = 12 if home >= 12 and away >= 12 else 7 if home >= 10 and away >= 10 else 0
        return self.league_weight + home + away + bonus


def _iso(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


class DailyFixtures:
    def __init__(
        self,
        settings: Settings,
        workspace: WorkspaceRepo,
        feedback: FeedbackRepo,
        publishing: PublishingService,
        emoji: EmojiService,
        health: HealthRegistry,
    ) -> None:
        self.settings = settings
        self.workspace = workspace
        self.feedback = feedback
        self.publishing = publishing
        self.emoji = emoji
        self.health = health
        self._cache: tuple[date, list[Fixture]] | None = None

    async def _thesportsdb(self, client: httpx.AsyncClient, day: date) -> list[Fixture]:
        params = [{"d": day.isoformat(), "s": "Soccer"}] + [{"d": day.isoformat(), "l": lid} for lid in TSD_LEAGUES]
        responses = await asyncio.gather(*(client.get(THESPORTSDB_DAY, params=p) for p in params), return_exceptions=True)
        result: dict[str, Fixture] = {}
        for response in responses:
            if isinstance(response, BaseException) or response.status_code != 200:
                continue
            for event in (response.json() or {}).get("events") or []:
                home, away = str(event.get("strHomeTeam") or "").strip(), str(event.get("strAwayTeam") or "").strip()
                raw_league = str(event.get("strLeague") or "")
                if not home or not away or not FOCUS_RE.search(raw_league):
                    continue
                kickoff = _iso(str(event.get("strTimestamp") or "")) or _iso(
                    f"{event.get('dateEvent')}T{event.get('strTime') or '00:00:00'}"
                )
                if not kickoff or str(event.get("strStatus") or "").casefold() in {"match finished", "finished", "ft", "aet", "pen"}:
                    continue
                name, emoji, weight = TSD_LEAGUES.get(str(event.get("idLeague") or ""), (raw_league or "Футбол", "⚽", 18))
                fixture = Fixture(str(event.get("idEvent")), name, emoji, weight, kickoff, home, away)
                result[fixture.event_id] = fixture
        return list(result.values())

    async def _espn(self, client: httpx.AsyncClient, day: date) -> list[Fixture]:
        async def league(code: str, name: str, emoji: str, weight: int) -> list[Fixture]:
            try:
                response = await client.get(ESPN_SCOREBOARD.format(league=code), params={"dates": day.strftime("%Y%m%d")})
                response.raise_for_status()
            except httpx.HTTPError:
                return []
            out = []
            for event in response.json().get("events") or []:
                comp = (event.get("competitions") or [{}])[0]
                teams = {c.get("homeAway"): (c.get("team") or {}).get("displayName", "") for c in comp.get("competitors") or []}
                kickoff = _iso(str(event.get("date") or ""))
                if (
                    kickoff
                    and teams.get("home")
                    and teams.get("away")
                    and not ((comp.get("status") or {}).get("type") or {}).get("completed")
                ):
                    out.append(Fixture(str(event.get("id")), name, emoji, weight, kickoff, teams["home"], teams["away"]))
            return out

        groups = await asyncio.gather(*(league(*item) for item in ESPN_LEAGUES))
        return [fixture for group in groups for fixture in group]

    async def top(self, now: datetime, limit: int = 5) -> list[Fixture]:
        local = now.astimezone(self.settings.tz)
        if self._cache is None or self._cache[0] != local.date():
            async with httpx.AsyncClient(timeout=16, follow_redirects=True, headers={"User-Agent": "AutoPostingBot/2.0"}) as client:
                fixtures = await self._thesportsdb(client, local.date()) or await self._espn(client, local.date())
            self._cache = (local.date(), fixtures)
        fixtures = [
            f
            for f in self._cache[1]
            if f.kickoff.astimezone(self.settings.tz).date() == local.date()
            and f.kickoff >= now - timedelta(minutes=35)
            and not is_blocked_geo(f"{f.league} {f.home} {f.away}")
        ]
        ranked = sorted({f.event_id: f for f in fixtures}.values(), key=lambda f: (-f.score, f.kickoff))
        strong = [f for f in ranked if f.score >= 34]
        return (strong or ranked)[:limit]

    async def render(self, fixtures: list[Fixture], now: datetime) -> str:
        local = now.astimezone(self.settings.tz)
        lines = ["📅 <b>ТОП-МАТЧІ НА СЬОГОДНІ</b>", f"{local.day} {MONTHS[local.month - 1]} • найцікавіші події дня", ""]
        for f in fixtures:
            home, away = TEAM_UK.get(f.home, f.home), TEAM_UK.get(f.away, f.away)
            league_icon = await self.emoji.resolve([f.league], f.league_emoji)
            home_icon = await self.emoji.resolve([home, f.home], "⚽")
            away_icon = await self.emoji.resolve([away, f.away], "⚽")
            kickoff = f.kickoff.astimezone(self.settings.tz).strftime("%H:%M")
            lines += [
                f"{league_icon} <b>{html.escape(f.league)}</b>",
                f"⏰ <b>{kickoff}</b>  {home_icon} <b>{html.escape(home)}</b> — {away_icon} <b>{html.escape(away)}</b>",
                "",
            ]
        lines.append("Зберігай розклад, щоб не пропустити головне 👀")
        return "\n".join(lines).strip()

    async def run_once(self, now: datetime) -> bool:
        """Publish today's post for every subscribed workspace. Returns True when some can still be retried."""
        day = now.astimezone(self.settings.tz).date().isoformat()
        pending = False
        for uid in await self.workspace.users_with_setting("daily_fixtures_enabled", "true"):
            record = await self.feedback.fixtures_status(day, uid)
            status = (record or {}).get("status") or ""
            attempts = int(status.split(":")[1]) if status.startswith("failed:") else 0
            # "sending" means an earlier attempt was interrupted or unconfirmed: the post may be out.
            if status in {"published", "sending", "unconfirmed"} or attempts >= MAX_ATTEMPTS:
                continue
            fixtures = await self.top(now)
            ids = [f.event_id for f in fixtures]
            if not fixtures:
                await self.feedback.record_fixtures(day, uid, f"failed:{attempts + 1}", [], error="no qualifying fixtures")
                pending = pending or attempts + 1 < MAX_ATTEMPTS
                continue
            text = await self.render(fixtures, now)
            await self.feedback.record_fixtures(day, uid, "sending", ids, text)
            try:
                outcome = await self.publishing.send_html(uid, text)
                error = outcome.error
            except Exception as exc:
                log.exception("Daily fixtures publish failed user=%s", uid)
                error, uncertain = explain(exc)
                if uncertain:
                    await self.feedback.record_fixtures(day, uid, "unconfirmed", ids, text, error)
                    continue
                outcome = None
            if outcome is not None and outcome.ok:
                await self.feedback.record_fixtures(day, uid, "published", ids, text)
            else:
                await self.feedback.record_fixtures(day, uid, f"failed:{attempts + 1}", ids, text, error)
                pending = pending or attempts + 1 < MAX_ATTEMPTS
        self.health.mark("daily_fixtures", ONLINE, f"checked {day}")
        return pending

    def _next_run(self, now: datetime) -> datetime:
        hour, minute = self.settings.daily_fixtures_hm
        local = now.astimezone(self.settings.tz)
        target = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return target if target > local else target + timedelta(days=1)

    async def run(self) -> None:
        """Wake at the configured local time; retry failures a few times, then sleep until tomorrow."""
        hour, minute = self.settings.daily_fixtures_hm
        await asyncio.sleep(60)
        while True:
            now = utc_now()
            local = now.astimezone(self.settings.tz)
            pending = False
            if (local.hour, local.minute) >= (hour, minute):
                try:
                    pending = await self.run_once(now)
                except Exception:
                    log.exception("Daily fixtures cycle failed")
                    self.health.mark("daily_fixtures", WARNING, "cycle failed")
                    pending = True
            if pending:
                await asyncio.sleep(RETRY_DELAY.total_seconds())
            else:
                await asyncio.sleep(max(60.0, (self._next_run(utc_now()) - utc_now()).total_seconds()))
