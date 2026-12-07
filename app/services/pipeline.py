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
from app.db.posts import ADVERTISING, AI_ERROR, CANDIDATE, DUPLICATE, PROPOSED, RAW, REJECTED
from app.services.ai.editor import AIEditor
from app.services.collection_report import CollectionReport
from app.services.policy import (
    advertising_reason,
    dedupe_key,
    find_near_duplicate,
    is_blocked_geo,
    is_russia_related,
    last_line,
    strip_source_footer,
)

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
    # Text used for story comparison when ``text_html`` also contains instructions for the editor.
    dedupe_text: str = ""
    # What is needed to fetch the media or the picture again after approval (message ids, image url).
    source_ref: dict = field(default_factory=dict)

    @property
    def stored_original(self) -> str:
        return self.text_html.strip() or f"[MEDIA_ONLY] {self.source} #{self.message_id}"


@dataclass
class Outcome:
    status: str
    post_id: int | None = None
    reason: str = ""


class Pipeline:
    """Two steps with a person (or the autopilot) in between.

    ``collect`` keeps a news as a candidate after the free filters, without any AI. ``develop``
    pays for the AI only for the one news that was chosen.
    """

    def __init__(
        self,
        settings: Settings,
        posts: PostsRepo,
        workspace: WorkspaceRepo,
        editor: AIEditor,
        report: CollectionReport | None = None,
    ) -> None:
        self.settings = settings
        self.posts = posts
        self.workspace = workspace
        self.editor = editor
        self.report = report
        self._locks: dict[int, asyncio.Lock] = {}

    def _lock(self, user_id: int) -> asyncio.Lock:
        return self._locks.setdefault(int(user_id), asyncio.Lock())

    def _record(self, source: str, outcome: Outcome) -> Outcome:
        if self.report is not None:
            self.report.record(source, outcome.status, outcome.reason)
        return outcome

    async def collect(self, candidate: Candidate, user_id: int) -> Outcome:
        async with self._lock(user_id):
            try:
                outcome = await self._collect(candidate, user_id)
            except Exception:
                log.exception("Collecting failed source=%s msg=%s user=%s", candidate.source, candidate.message_id, user_id)
                outcome = Outcome("error")
        return self._record(candidate.source, outcome)

    async def _collect(self, candidate: Candidate, user_id: int) -> Outcome:
        ws = await self.workspace.settings(user_id)
        if ws.paused:
            return Outcome("paused")
        # A web news gets its picture after approval, so only Telegram news can lack media.
        if ws.require_media and not candidate.media and not candidate.source.startswith("web:"):
            return Outcome("no_media")

        received = candidate.stored_original
        if await self.posts.seen(user_id, received):
            return Outcome("seen")
        recent = await self.posts.recent_texts(user_id, utc_now() - DEDUPE_WINDOW)
        endings = {last_line(row["original_text"]) for row in recent if row.get("source") == candidate.source} - {""}
        original = strip_source_footer(received, candidate.source, endings)
        text = plain(original)
        story = plain(candidate.dedupe_text) or text

        async def save(status: str, reason: str = "") -> Outcome:
            post_id = await self.posts.create(
                user_id,
                source=candidate.source,
                source_message_id=candidate.message_id,
                original_text=original,
                received_text=received,
                status=status,
                dedupe_key=dedupe_key(story),
                origin_url=candidate.origin_url,
                source_ref={**candidate.source_ref, "media": len(candidate.media)},
            )
            log.info("Candidate %s/%s user=%s -> %s %s", candidate.source, candidate.message_id, user_id, status, reason)
            return Outcome(status, post_id, reason) if post_id else Outcome("seen")

        if len(text) < MIN_TEXT_LENGTH:
            return await save(RAW, "short text")
        if reason := advertising_reason(text):
            return await save(ADVERTISING, reason)
        if is_blocked_geo(text) if candidate.source.startswith("web:") else is_russia_related(text):
            return await save(REJECTED, "editorial geo filter")
        # A copy points nowhere useful: the story is matched against the news it copies.
        if same := find_near_duplicate(story, [row for row in recent if row["status"] != DUPLICATE]):
            if same["status"] in (CANDIDATE, PROPOSED) and same.get("source") != candidate.source:
                await self.posts.mention(user_id, same["id"])  # another channel told the same story
            return await save(DUPLICATE, f"same story as post {same['id']}")
        return await save(CANDIDATE)

    async def develop(self, user_id: int, post_id: int, *, approved: bool) -> Outcome:
        """Rewrite the chosen news. A person's approval overrides the AI's own doubts about it."""
        post = await self.posts.get(user_id, post_id)
        if not post:
            return Outcome("error", post_id, "post not found")
        source = str(post.get("source") or "")
        try:
            result = await self.editor.rewrite(user_id, strip_source_footer(post.get("original_text") or "", source), source)
        except Exception as exc:
            log.warning("AI rewrite failed post=%s user=%s: %s", post_id, user_id, exc)
            return self._record(source, Outcome(AI_ERROR, post_id, f"{type(exc).__name__}: {exc}"[:500]))
        if not result.text or (not approved and (not result.publish or result.score < self.settings.min_publish_score)):
            log.info("AI rejected post=%s score=%s: %s", post_id, result.score, result.reason[:200])
            return self._record(source, Outcome(REJECTED, post_id, result.reason or "AI returned no text"))
        await self.posts.update(user_id, post_id, rewritten_text=result.text, score=result.score)
        return self._record(source, Outcome("rewritten", post_id))
