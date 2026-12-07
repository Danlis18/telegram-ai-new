"""What a workspace looks like right now: counters, collection state and setup progress.

The bot's home screen and the Mini App show the same picture, so it is computed once here.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from app.core.timeutil import from_db, utc_now
from app.db.posts import FAILED, PUBLISHED, READY, SCHEDULED
from app.services.selection import FRESH_HOURS

ONLINE, OFFLINE, OFF = "online", "offline", "off"


@dataclass(frozen=True)
class Step:
    key: str
    title: str
    hint: str
    done: bool


@dataclass(frozen=True)
class Overview:
    ready: int
    scheduled: int
    failed: int
    published: int
    next_at: datetime | None
    target: str | None
    auto: bool
    paused: bool
    telegram: str  # ONLINE, OFFLINE (has a session, no connection) or OFF (no session)
    sources: int
    web: bool
    fixtures: bool
    steps: tuple[Step, ...]
    proposed: bool = False  # an offer waits for the person's decision
    candidates: int = 0  # collected in the freshness window, not offered yet
    autopilot: bool = False

    @property
    def current_step(self) -> Step | None:
        return next((step for step in self.steps if not step.done), None)

    @property
    def steps_done(self) -> int:
        return sum(step.done for step in self.steps)


class OverviewService:
    def __init__(self, workspace, posts, ai, reader) -> None:
        self.workspace = workspace
        self.posts = posts
        self.ai = ai
        self.reader = reader

    async def get(self, user_id: int) -> Overview:
        ws = await self.workspace.settings(user_id)
        stats = await self.posts.stats(user_id)
        target = await self.workspace.default_target(user_id)
        sources = await self.workspace.count_sources(user_id)
        key = await self.ai.key_status(user_id)
        planned = await self.posts.list(user_id, (SCHEDULED,), limit=1, order="scheduled_at ASC")
        proposed = await self.posts.proposal(user_id) is not None
        candidates = await self.posts.count_candidates(user_id, utc_now() - timedelta(hours=FRESH_HOURS))
        telegram = ONLINE if self.reader.online else OFFLINE if self.reader.configured else OFF
        # Telegram sources without a session collect nothing, so they do not complete the step.
        collecting = ws.web_enabled or (sources > 0 and telegram != OFF)
        published = int(stats.get(PUBLISHED, 0))
        steps = (
            Step("channel", "Канал для публікації", "Куди бот публікуватиме готові пости.", target is not None),
            Step(
                "ai",
                "Ключ OpenAI",
                "На ньому AI пише тексти. Ключ зберігається зашифрованим.",
                bool(key["custom"] or key["shared_available"]),
            ),
            Step(
                "sources",
                "Звідки брати новини",
                "Найпростіше — увімкнути новини з сайтів: для них більше нічого не потрібно.",
                collecting,
            ),
            Step(
                "first_post",
                "Перший пост",
                "Переглянь перший готовий пост і опублікуй його, щоб перевірити весь шлях.",
                published > 0,
            ),
        )
        return Overview(
            ready=int(stats.get(READY, 0)),
            scheduled=int(stats.get(SCHEDULED, 0)),
            failed=int(stats.get(FAILED, 0)),
            published=published,
            next_at=from_db(planned[0].get("scheduled_at")) if planned else None,
            target=(target.get("title") or target["channel_ref"]) if target else None,
            auto=ws.publish_auto,
            paused=ws.paused,
            telegram=telegram,
            sources=sources,
            web=ws.web_enabled,
            fixtures=ws.fixtures_enabled,
            steps=steps,
            proposed=proposed,
            candidates=candidates,
            autopilot=ws.autopilot,
        )
