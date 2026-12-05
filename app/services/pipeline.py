"""Candidate -> ready post. Cheap deterministic gates run first so AI is only paid for real candidates."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta

from app.core.config import Settings
from app.core.text import plain
from app.core.timeutil import utc_now
from app.db import PostsRepo, WorkspaceRepo
from app.db.posts import ADVERTISING, AI_ERROR, DUPLICATE, RAW, READY, RECEIVED, REJECTED
from app.services.ai.editor import AIEditor
from app.services.collection_report import CollectionReport
from app.services.policy import QuotaPolicy, advertising_reason, dedupe_key, is_blocked_geo, is_near_duplicate, is_russia_related

log = logging.getLogger(__name__)
MIN_TEXT_LENGTH = 25
DEDUPE_WINDOW = timedelta(hours=36)


@dataclass
class MediaItem:
    kind: str  # photo | video
    source_message_id: int
    loader: Callable[[], Awaitable[bytes]]
    _data: bytes | None = field(default=None, repr=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    async def data(self) -> bytes:
        """Downloaded once and shared by every workspace subscribed to the source."""
        async with self._lock:
            if self._data is None:
                self._data = await self.loader()
            return self._data


@dataclass
class Candidate:
    source: str
    message_id: int
    text_html: str
    media: list[MediaItem] = field(default_factory=list)
    origin_url: str | None = None
    # Web candidates have no source media: an image is produced after the text is approved.
    creative: Callable[[int, str], Awaitable[bytes]] | None = None
    extra_note: str = ""
    # Text used for story comparison when ``text_html`` also contains instructions for the editor.
    dedupe_text: str = ""

    @property
    def stored_original(self) -> str:
        return self.text_html.strip() or f"[MEDIA_ONLY] {self.source} #{self.message_id}"


@dataclass
class Outcome:
    status: str
    post_id: int | None = None
    reason: str = ""


class Pipeline:
    def __init__(
        self,
        settings: Settings,
        posts: PostsRepo,
        workspace: WorkspaceRepo,
        quotas: QuotaPolicy,
        editor: AIEditor,
        cards,
        actions,
        report: CollectionReport | None = None,
    ) -> None:
        self.settings = settings
        self.posts = posts
        self.workspace = workspace
        self.quotas = quotas
        self.editor = editor
        self.cards = cards
        self.actions = actions
        self.report = report
        self._locks: dict[int, asyncio.Lock] = {}

    def _lock(self, user_id: int) -> asyncio.Lock:
        return self._locks.setdefault(int(user_id), asyncio.Lock())

    async def process(self, candidate: Candidate, user_id: int, *, bypass_cooldown: bool = False) -> Outcome:
        async with self._lock(user_id):
            try:
                outcome = await self._process(candidate, user_id, bypass_cooldown=bypass_cooldown)
            except Exception:
                log.exception("Pipeline failed source=%s msg=%s user=%s", candidate.source, candidate.message_id, user_id)
                outcome = Outcome("error")
        if self.report is not None:
            self.report.record(candidate.source, outcome.status, outcome.reason)
        return outcome

    async def _process(self, candidate: Candidate, user_id: int, *, bypass_cooldown: bool) -> Outcome:
        ws = await self.workspace.settings(user_id)
        if ws.paused:
            return Outcome("paused")
        decision = await self.quotas.check(user_id, ws, check_cooldown=not bypass_cooldown)
        if not decision.allowed:
            return Outcome("quota", reason=decision.reason)
        if ws.require_media and not candidate.media and candidate.creative is None:
            return Outcome("no_media")

        original = candidate.stored_original
        if await self.posts.seen(user_id, original):
            return Outcome("seen")
        text = plain(candidate.text_html)
        story = plain(candidate.dedupe_text) or text

        async def save(status: str, reason: str = "") -> Outcome:
            post_id = await self.posts.create(
                user_id,
                source=candidate.source,
                source_message_id=candidate.message_id,
                original_text=original,
                status=status,
                dedupe_key=dedupe_key(story),
                origin_url=candidate.origin_url,
            )
            log.info("Candidate %s/%s user=%s -> %s %s", candidate.source, candidate.message_id, user_id, status, reason)
            return Outcome(status, post_id, reason)

        if len(text) < MIN_TEXT_LENGTH:
            return await save(RAW, "short text")
        if reason := advertising_reason(text):
            return await save(ADVERTISING, reason)
        if is_blocked_geo(text) if candidate.source.startswith("web:") else is_russia_related(text):
            return await save(REJECTED, "editorial geo filter")
        recent = await self.posts.recent_texts(user_id, utc_now() - DEDUPE_WINDOW)
        if is_near_duplicate(story, [row.get("dedupe_key") or "" for row in recent]):
            return await save(DUPLICATE, "same story already received")

        outcome = await save(RECEIVED)
        post_id = outcome.post_id
        if not post_id:
            return Outcome("seen")
        try:
            result = await self.editor.rewrite(user_id, candidate.text_html + candidate.extra_note, candidate.source)
        except Exception as exc:
            await self.posts.update(user_id, post_id, status=AI_ERROR, last_error=f"{type(exc).__name__}: {exc}"[:500])
            log.warning("AI rewrite failed post=%s user=%s: %s", post_id, user_id, exc)
            return Outcome(AI_ERROR, post_id, str(exc))

        ready = result.publish and result.score >= self.settings.min_publish_score and bool(result.text)
        await self.posts.update(
            user_id,
            post_id,
            rewritten_text=result.text,
            score=result.score,
            status=RECEIVED if ready else REJECTED,  # READY is set by deliver_ready once the media is stored
            last_error=None if ready else result.reason[:500],
        )
        if not ready:
            log.info("AI rejected post=%s score=%s: %s", post_id, result.score, result.reason[:200])
            return Outcome(REJECTED, post_id, result.reason)

        try:
            await self.actions.deliver_ready(user_id, post_id, candidate)
        except Exception as exc:
            # Without a delivered card the post has no stored media: keep it out of the publishable queue.
            await self.posts.transition(
                user_id, post_id, (RECEIVED,), AI_ERROR, last_error=f"Картку не доставлено: {type(exc).__name__}: {exc}"[:500]
            )
            log.exception("Delivering post=%s to user=%s failed", post_id, user_id)
            return Outcome(AI_ERROR, post_id, str(exc))
        return Outcome(READY, post_id)
