"""Single publication path for every trigger (button, Mini App, schedule, auto mode, fixtures).

Rules:
* a post is claimed atomically before sending, and every other status change is conditional;
* automatic retries happen only when it is certain that nothing reached the channel. A lost
  response is ambiguous, so the post ends in ``failed`` and a person decides;
* Premium account first; Bot API is used when Premium is not configured or cannot write to the channel;
* "add to queue" places posts into the next free slot per channel instead of publishing in bursts.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.core.config import Settings
from app.core.text import balance_tags
from app.core.timeutil import from_db, to_db, utc_now
from app.db import PostsRepo, WorkspaceRepo
from app.db.posts import FAILED, PUBLISHED, READY, SCHEDULED
from app.services.policy import current_period, sanitize_source
from app.services.premium_emoji import PremiumEmoji
from app.services.publishing.formatter import render_post
from app.services.publishing.senders import (
    BotSender,
    OutgoingMedia,
    PartiallySent,
    PremiumSender,
    WriteForbidden,
    is_permanent,
    retry_delay,
)

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
DEFAULT_SLOT_MINUTES = 30


class QueueIsFree(ValueError):
    """Nothing is waiting in the queue: the post would be published immediately."""


@dataclass
class PublishOutcome:
    ok: bool
    post_id: int
    via: str = ""
    target: str = ""
    error: str = ""
    already: bool = False
    retry_at: datetime | None = None
    uncertain: bool = False  # the post may already be in the channel


Listener = Callable[[int, dict, PublishOutcome], Awaitable[None]]


def explain(exc: BaseException) -> tuple[str, bool]:
    """``(message for the user, may already be in the channel)``."""
    detail = f"{type(exc).__name__}: {str(exc)[:500]}"
    if isinstance(exc, PartiallySent):
        return f"Пост вийшов частково. Перевір канал, перш ніж повторювати. {detail}", True
    if is_permanent(exc) or isinstance(exc, WriteForbidden) or retry_delay(exc) is not None:
        return detail, False
    return f"Telegram не підтвердив публікацію: пост міг вийти. Перевір канал, перш ніж повторювати. {detail}", True


class PublishingService:
    def __init__(
        self,
        settings: Settings,
        posts: PostsRepo,
        workspace: WorkspaceRepo,
        bot_sender: BotSender,
        premium: PremiumSender,
        premium_emoji: PremiumEmoji | None = None,
    ) -> None:
        self.settings = settings
        self.posts = posts
        self.workspace = workspace
        self.bot_sender = bot_sender
        self.premium = premium
        self.premium_emoji = premium_emoji
        self.schedule_changed = asyncio.Event()
        self._listeners: list[Listener] = []

    def subscribe(self, listener: Listener) -> None:
        self._listeners.append(listener)

    async def _emit(self, user_id: int, post: dict, outcome: PublishOutcome) -> None:
        for listener in self._listeners:
            try:
                await listener(user_id, post, outcome)
            except Exception:
                log.exception("Publication listener failed post=%s", post.get("id"))

    # ---- immediate publication -------------------------------------------------------------
    async def publish(self, user_id: int, post_id: int, *, notify: bool = True) -> PublishOutcome:
        if not await self.posts.claim(user_id, post_id):
            row = await self.posts.get(user_id, post_id)
            if row and row["status"] == PUBLISHED:
                return PublishOutcome(True, post_id, already=True, via=row.get("published_via") or "")
            status = row["status"] if row else "missing"
            return PublishOutcome(False, post_id, error=f"Пост недоступний для публікації (статус: {status})")

        row = await self.posts.get(user_id, post_id)
        assert row is not None
        target = await self.workspace.resolve_target(user_id, source=row.get("source"), target_id=row.get("target_id"))
        if not target:
            outcome = PublishOutcome(False, post_id, error="Не налаштовано канал публікації")
            await self.posts.mark_failed(user_id, post_id, outcome.error)
            if notify:
                await self._emit(user_id, row, outcome)
            return outcome

        ref = str(target["channel_ref"])
        title = target.get("title") or ref
        text = render_post(await self._premium(row.get("rewritten_text")), target.get("signature_html"))
        media = [
            OutgoingMedia(item["media_type"], item.get("edited_file_id") or item["original_file_id"])
            for item in await self.posts.media(post_id)
        ]
        try:
            via, message_ids = await self._send(ref, text, media)
        except Exception as exc:
            error, uncertain = explain(exc)
            attempts = int(row.get("publish_attempts") or 1)
            retry_at = None
            wait = retry_delay(exc)
            if wait is not None and attempts < MAX_ATTEMPTS:
                retry_at = utc_now() + timedelta(seconds=max(wait, 30))
            sent_ids = exc.message_ids if isinstance(exc, PartiallySent) else None
            await self.posts.mark_failed(user_id, post_id, error, retry_at=retry_at, message_ids=sent_ids)
            if retry_at:
                self.schedule_changed.set()
            log.warning("Publish failed post=%s user=%s retry_at=%s: %s", post_id, user_id, retry_at, error)
            outcome = PublishOutcome(False, post_id, target=title, error=error, retry_at=retry_at, uncertain=uncertain)
            if notify and not retry_at:
                await self._emit(user_id, row, outcome)
            return outcome

        await self.posts.mark_published(user_id, post_id, via=via, target=ref, message_ids=message_ids)
        log.info("Published post=%s user=%s via=%s target=%s", post_id, user_id, via, ref)
        outcome = PublishOutcome(True, post_id, via=via, target=title)
        if notify:
            await self._emit(user_id, row, outcome)
        return outcome

    async def _premium(self, body: str | None) -> str:
        """The post body as it goes out: without bookmaker and casino advertising or the gambling notice,
        every ordinary emoji made Premium. Also for hand-written and older posts.

        The channel signature is left exactly as its owner wrote it.
        """
        body = balance_tags(sanitize_source(body or ""))
        return await self.premium_emoji.apply(body) if self.premium_emoji else body

    async def _send(self, ref: str, text: str, media: list[OutgoingMedia]) -> tuple[str, list[int]]:
        if self.premium.configured:
            # An offline account raises NotSent and is retried: silently switching to the bot
            # would publish the post without its Premium emoji.
            await self.premium.ensure_online()
            try:
                return self.premium.via, await self.premium.send(ref, text, media)
            except WriteForbidden as exc:
                log.warning("Premium account cannot write to %s, using bot: %s", ref, exc)
        return self.bot_sender.via, await self.bot_sender.send(ref, text, media)

    async def send_html(self, user_id: int, html_text: str) -> PublishOutcome:
        """Publish a standalone generated post (e.g. daily fixtures) to the workspace default channel."""
        target = await self.workspace.default_target(user_id)
        if not target:
            return PublishOutcome(False, 0, error="Не налаштовано канал публікації")
        text = render_post(await self._premium(html_text), target.get("signature_html"))
        via, _ = await self._send(str(target["channel_ref"]), text, [])
        return PublishOutcome(True, 0, via=via, target=target.get("title") or target["channel_ref"])

    # ---- scheduling ------------------------------------------------------------------------------
    async def schedule(self, user_id: int, post_id: int, when: datetime) -> datetime:
        if when <= utc_now() + timedelta(seconds=30):
            raise ValueError("Час публікації має бути в майбутньому")
        moved = await self.posts.transition(
            user_id, post_id, (READY, SCHEDULED, FAILED), SCHEDULED, scheduled_at=to_db(when), last_error=None, publish_attempts=0
        )
        if not moved:
            raise ValueError("Цей пост не можна запланувати")
        self.schedule_changed.set()
        return when

    async def unschedule(self, user_id: int, post_id: int) -> None:
        if await self.posts.transition(user_id, post_id, (SCHEDULED,), READY, scheduled_at=None, publish_attempts=0):
            self.schedule_changed.set()

    async def next_slot(self, user_id: int, post: dict, now: datetime | None = None) -> datetime:
        """Earliest time that keeps the workspace's interval to every other post of the same channel.

        A post planned for next week only occupies its own place: the queue fills the gap before it.
        """
        now = now or utc_now()
        ws = await self.workspace.settings(user_id)
        period = current_period(self.settings.tz, now)
        minutes = ws.delays.get(period, DEFAULT_SLOT_MINUTES) if period else DEFAULT_SLOT_MINUTES
        interval = timedelta(minutes=max(minutes, 5))

        async def channel(row: dict) -> str:
            target = await self.workspace.resolve_target(user_id, source=row.get("source"), target_id=row.get("target_id"))
            return str((target or {}).get("channel_ref") or "")

        ref = await channel(post)
        busy = [from_db(value) for value in await self.posts.published_since(user_id, ref, now - interval)]
        for row in await self.posts.planned(user_id):
            if row["id"] != post.get("id") and await channel(row) == ref:
                busy.append(from_db(row["scheduled_at"]))
        slot = now
        for taken in sorted(value for value in busy if value is not None):
            if taken >= slot + interval:
                break
            slot = max(slot, taken + interval)
        return slot

    async def enqueue(self, user_id: int, post_id: int, *, allow_now: bool = True) -> PublishOutcome | datetime:
        """Publish now if the channel slot is free, otherwise schedule into the next free slot.

        With ``allow_now=False`` a free slot is an error: a person who asked for the queue
        must not publish a post by surprise.
        """
        row = await self.posts.get(user_id, post_id)
        if not row:
            raise ValueError("Пост не знайдено")
        slot = await self.next_slot(user_id, row)
        if slot <= utc_now() + timedelta(seconds=60):
            if not allow_now:
                raise QueueIsFree("Черга вільна, тож пост вийде одразу. Підтверди публікацію або обери час")
            return await self.publish(user_id, post_id)
        return await self.schedule(user_id, post_id, slot)


class PublishScheduler:
    """Sleeps until the next due publication instead of polling the database."""

    def __init__(self, service: PublishingService, posts: PostsRepo) -> None:
        self.service = service
        self.posts = posts

    async def run(self) -> None:
        while True:
            self.service.schedule_changed.clear()
            for row in await self.posts.due(utc_now()):
                await self.service.publish(int(row["user_id"]), int(row["id"]))
            next_at = from_db(await self.posts.next_due_at())
            timeout = 3600.0 if next_at is None else max(1.0, min(3600.0, (next_at - utc_now()).total_seconds()))
            try:
                await asyncio.wait_for(self.service.schedule_changed.wait(), timeout=timeout)
            except TimeoutError:
                pass
