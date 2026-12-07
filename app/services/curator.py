"""Chooses the news to offer when a posting slot opens, and turns the approved one into a post.

The AI is paid for only after a choice: a person's approval while the bot is learning, or the
ranking itself once the person has turned the autopilot on.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from telegram.error import BadRequest, Forbidden

from app.core.timeutil import db_now, utc_now
from app.db.posts import AI_ERROR, CANDIDATE, DECLINED, PROPOSED, RECEIVED, REJECTED
from app.services.actions import ActionError
from app.services.ai.client import is_quota_message
from app.services.pipeline import Candidate
from app.services.selection import FRESH_HOURS, Preferences, Ranked, rank

log = logging.getLogger(__name__)

TICK_SECONDS = 60
AUTOPILOT_MIN_DECISIONS = 12
AUTOPILOT_WINDOW = 10  # last first offers that decide whether the bot has learned enough
AUTOPILOT_ACCURACY = 0.8
RETRY_PAUSE = timedelta(minutes=10)  # Telegram did not take an offer card: try this person again later
BLOCKED_PAUSE = timedelta(hours=6)  # the person blocked the bot
OFFER_ATTEMPTS = 3  # news Telegram refuses are set aside and the next one is tried at once
PHOTO_UPLOAD_LIMIT = 10 * 1024 * 1024  # what Telegram lets a bot upload
FILE_UPLOAD_LIMIT = 50 * 1024 * 1024


class NewsRefused(Exception):
    """Telegram will not take this news' card (its media is too big or broken), whoever it is for."""


def _refused_news(exc: Exception) -> bool:
    text = str(exc).casefold()
    if isinstance(exc, Forbidden) or "chat not found" in text:
        return False  # about the person, not the news
    return isinstance(exc, NewsRefused | BadRequest) or "too large" in text or "too big" in text


@dataclass(frozen=True)
class Accuracy:
    decisions: int
    approved: int  # among the last first offers
    total: int

    @property
    def ready(self) -> bool:
        return (
            self.decisions >= AUTOPILOT_MIN_DECISIONS
            and self.total >= AUTOPILOT_WINDOW
            and self.approved >= AUTOPILOT_ACCURACY * self.total
        )


class Curator:
    def __init__(self, settings, posts, workspace, feedback, quotas, pipeline, actions, cards, reader, web, health) -> None:
        self.settings = settings
        self.posts = posts
        self.workspace = workspace
        self.feedback = feedback
        self.quotas = quotas
        self.pipeline = pipeline
        self.actions = actions
        self.cards = cards
        self.reader = reader
        self.web = web
        self.health = health
        self._locks: dict[int, asyncio.Lock] = {}
        self._wake = asyncio.Event()
        self._quiet_until: dict[int, datetime] = {}

    def _lock(self, user_id: int) -> asyncio.Lock:
        return self._locks.setdefault(int(user_id), asyncio.Lock())

    # ---- the loop ----------------------------------------------------------------------------------
    async def run(self) -> None:
        while True:
            for user_id in sorted(await self.workspace.active_user_ids()):
                try:
                    await self.tick(user_id)
                except Exception:
                    log.exception("Curation failed user=%s", user_id)
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=TICK_SECONDS)
            except TimeoutError:
                pass
            self._wake.clear()

    def wake(self, *_: object) -> None:
        self._wake.set()

    async def tick(self, user_id: int, *, force: bool = False, first_offer: bool = True) -> str:
        """Offer (or, on autopilot, publish) the best news if a slot is free.

        Returns what happened: ``offered``, ``published``, ``waiting`` (an offer awaits an answer),
        ``limit``, ``empty``, ``no_channel``, ``paused``, ``skipped``, ``held`` (the autopilot's post
        lost its media and waits for the person) or ``unreachable`` (Telegram does not take the card;
        the news stays a candidate and the person is tried again later). A news whose card Telegram
        refuses (a video too big for a bot) is set aside and the next one is offered.
        """
        async with self._lock(user_id):
            ws = await self.workspace.settings(user_id)
            if ws.paused and not force:
                return "paused"
            quiet_until = self._quiet_until.get(user_id)
            if not force and quiet_until and utc_now() < quiet_until:
                return "unreachable"
            if not await self.workspace.default_target(user_id):
                return "no_channel"
            pending = await self.posts.proposal(user_id)
            if pending and (force or not await self.posts.card(pending["id"])):
                # Bring the waiting offer back to the bottom of the chat, or deliver one whose card never arrived.
                delivered = await self._deliver(user_id, pending, force=force)
                if delivered != "refused":
                    return "waiting" if delivered == "sent" else "unreachable"
            elif pending:
                return "waiting"
            if not force and not (await self.quotas.check(user_id, ws)).allowed:
                return "limit"
            for _attempt in range(OFFER_ATTEMPTS):
                best = await self.best(user_id)
                if best is None:
                    return "empty"
                if ws.autopilot:
                    return await self._autopilot(user_id, best)
                result = await self._offer(user_id, best, first_offer=first_offer, force=force)
                if result != "refused":
                    return result
            return "skipped"

    async def best(self, user_id: int) -> Ranked | None:
        rows = await self.posts.candidates(user_id, utc_now() - timedelta(hours=FRESH_HOURS))
        for row in rows:
            row["ref"] = json.loads(row.get("source_ref") or "{}")
            row["has_media"] = bool(row["ref"].get("media"))
        preferences = Preferences.learn(await self.feedback.selections(user_id))
        ranked = rank(rows, preferences, utc_now())
        return ranked[0] if ranked else None

    # ---- learning: offer, approve, decline ---------------------------------------------------------------
    async def _offer(self, user_id: int, best: Ranked, *, first_offer: bool, force: bool) -> str:
        post = best.post
        ref = {**post["ref"], "rank": best.score, "reasons": list(best.reasons), "first_offer": first_offer}
        if not await self.posts.transition(user_id, post["id"], (CANDIDATE,), PROPOSED, selected_at=db_now()):
            return "skipped"
        await self.posts.set_ref(post["id"], ref)
        delivered = await self._deliver(user_id, await self.posts.get(user_id, post["id"]), force=force)
        if delivered != "sent":
            return delivered
        log.info("Offered post=%s score=%s user=%s: %s", post["id"], best.score, user_id, "; ".join(best.reasons))
        return "offered"

    async def _deliver(self, user_id: int, post: dict, *, force: bool) -> str:
        """Send the offer card: ``sent``, ``refused`` or ``unreachable``.

        An offer nobody can see must not stop the next ones. A news Telegram refuses is set aside;
        when the person cannot be reached, the news goes back to the candidates for later.
        """
        try:
            if await self.posts.media(post["id"]) or await self.posts.card(post["id"]):
                await self.cards.send(user_id, post)  # the media is already in Telegram
            else:
                media = await self._source_media(post)
                uploads = await self._uploads(post, media)
                file_ids = await self.cards.send(user_id, post, uploads=uploads or None)
                if file_ids:
                    await self.posts.replace_media(
                        post["id"],
                        [
                            {"source_message_id": item.source_message_id, "media_type": item.kind, "original_file_id": file_id}
                            for item, file_id in zip(media, file_ids, strict=False)
                        ],
                    )
        except Exception as exc:
            if _refused_news(exc):
                await self.posts.transition(
                    user_id, post["id"], (PROPOSED,), REJECTED, last_error=f"Telegram не прийняв новину: {exc}"[:500]
                )
                log.warning("Offer post=%s refused by Telegram, set aside: %s", post["id"], exc)
                return "refused"
            blocked = isinstance(exc, Forbidden)
            self._quiet_until[user_id] = utc_now() + (BLOCKED_PAUSE if blocked else RETRY_PAUSE)
            await self.posts.transition(user_id, post["id"], (PROPOSED,), CANDIDATE, selected_at=None)
            log.warning("Offer post=%s did not reach user=%s, it is a candidate again: %s", post["id"], user_id, exc)
            if force:
                raise ActionError("Не вдалося надіслати пропозицію в чат. Спробуй ще раз за хвилину") from exc
            return "unreachable"
        self._quiet_until.pop(user_id, None)
        return "sent"

    async def _uploads(self, post: dict, media: list) -> list[tuple[str, bytes]]:
        try:
            uploads = [(item.kind, await item.data()) for item in media]
        except Exception:
            log.warning("Media of post=%s cannot be downloaded, offering the text", post["id"], exc_info=True)
            media.clear()
            return []
        for kind, data in uploads:
            if len(data) > (PHOTO_UPLOAD_LIMIT if kind == "photo" else FILE_UPLOAD_LIMIT):
                raise NewsRefused(f"a {kind} of {len(data) // (1024 * 1024)} MB is more than Telegram lets a bot send")
        return uploads

    async def _proposal(self, user_id: int, post_id: int) -> dict:
        post = await self.posts.get(user_id, post_id)
        if not post:
            raise ActionError("Пост не знайдено")
        if post["status"] != PROPOSED:
            raise ActionError("Цю пропозицію вже розглянуто")
        return post

    async def approve(self, user_id: int, post_id: int) -> None:
        """Rewrite the approved news; it becomes an ordinary post card."""
        async with self._lock(user_id):
            post = await self._proposal(user_id, post_id)
            ref = await self.posts.source_ref(post_id)
            if not await self.posts.transition(user_id, post_id, (PROPOSED,), RECEIVED):
                raise ActionError("Цю пропозицію вже розглянуто")
            outcome = await self.pipeline.develop(user_id, post_id, approved=True)
            if outcome.status != "rewritten":
                # The person said yes: keep the offer so it can be approved again later.
                await self.posts.transition(user_id, post_id, (RECEIVED,), PROPOSED)
                if outcome.status == AI_ERROR and is_quota_message(outcome.reason):
                    raise ActionError("На рахунку OpenAI закінчилися кошти. Поповни його й натисни ще раз")
                raise ActionError("AI зараз не зміг переписати новину. Спробуй ще раз за хвилину")
            await self.feedback.add_selection(user_id, post, "approved", first_offer=bool(ref.get("first_offer", True)))
            await self._make_post(user_id, post, ref, publish=False)
        await self._maybe_offer_autopilot(user_id)

    async def decline(self, user_id: int, post_id: int, reason: str = "") -> str:
        """Not this one: remember why, then offer the next best news at once."""
        async with self._lock(user_id):
            post = await self._proposal(user_id, post_id)
            ref = await self.posts.source_ref(post_id)
            if not await self.posts.transition(user_id, post_id, (PROPOSED,), DECLINED):
                raise ActionError("Цю пропозицію вже розглянуто")
            await self.feedback.add_selection(user_id, post, "declined", reason, first_offer=bool(ref.get("first_offer", True)))
            await self.cards.refresh(user_id, post_id)
        return await self.tick(user_id, force=True, first_offer=False)

    async def _make_post(self, user_id: int, post: dict, ref: dict, *, publish: bool) -> bool:
        """Deliver the rewritten post with its media; False when it is held without them."""
        post_id = post["id"]
        if await self.posts.media(post_id) or (not ref.get("media") and not str(post.get("source") or "").startswith("web:")):
            await self.actions.promote(user_id, post_id, publish=publish)
            return True
        if str(post.get("source") or "").startswith("web:"):
            # The picture is made only now, for a text that is going to be published.
            candidate = Candidate(post["source"], int(post["source_message_id"]), "", creative=self.web.creative_for(ref))
        else:
            candidate = Candidate(post["source"], int(post["source_message_id"]), "", media=await self._source_media(post))
        try:
            await self.actions.deliver_ready(user_id, post_id, candidate, publish=publish)
        except Exception as exc:
            # The rewritten text is paid for and approved: keep it as a post without the picture,
            # and never let it go out unseen in that state.
            log.warning("Media for post=%s failed, keeping the post without it: %s", post_id, exc)
            await self.actions.hold(user_id, post_id)
            what = "Картинку для поста не вдалося зробити" if candidate.creative is not None else "Фото з джерела не вдалося завантажити"
            await self.cards.notify(
                user_id,
                f"⚠️ <b>{what}</b>. Пост без зображення чекає на тебе: можеш опублікувати так або відхилити, картка вище.",
            )
            return False
        return True

    async def _source_media(self, post: dict) -> list:
        ref = post.get("ref") or json.loads(post.get("source_ref") or "{}")
        source = str(post.get("source") or "")
        if source.startswith("web:") or not ref.get("media"):
            return []
        ids = ref.get("message_ids") or [int(post["source_message_id"])]
        try:
            return await self.reader.fetch_media(source, ids)
        except Exception:
            log.warning("Media of post=%s cannot be fetched again", post["id"], exc_info=True)
            return []

    # ---- autopilot ----------------------------------------------------------------------------------------
    async def _autopilot(self, user_id: int, best: Ranked) -> str:
        post = best.post
        if not await self.posts.transition(user_id, post["id"], (CANDIDATE,), RECEIVED, selected_at=db_now()):
            return "skipped"
        outcome = await self.pipeline.develop(user_id, post["id"], approved=False)
        if outcome.status == AI_ERROR:
            await self.posts.transition(user_id, post["id"], (RECEIVED,), CANDIDATE, selected_at=None)  # retried later
            return "skipped"
        if outcome.status != "rewritten":
            await self.posts.transition(user_id, post["id"], (RECEIVED,), REJECTED, last_error=outcome.reason[:500])
            self.wake()  # try the next best one
            return "skipped"
        log.info("Autopilot chose post=%s score=%s user=%s: %s", post["id"], best.score, user_id, "; ".join(best.reasons))
        return "published" if await self._make_post(user_id, post, post["ref"], publish=True) else "held"

    async def accuracy(self, user_id: int) -> Accuracy:
        rows = await self.feedback.selections(user_id)
        firsts = [row for row in rows if row["first_offer"]][:AUTOPILOT_WINDOW]
        return Accuracy(len(rows), sum(row["decision"] == "approved" for row in firsts), len(firsts))

    async def _maybe_offer_autopilot(self, user_id: int) -> None:
        ws = await self.workspace.settings(user_id)
        if ws.autopilot or ws.autopilot_offered:
            return
        accuracy = await self.accuracy(user_id)
        if not accuracy.ready:
            return
        await self.workspace.set_setting(user_id, "autopilot_offered", True)
        await self.cards.offer_autopilot(user_id, accuracy.approved, accuracy.total)
