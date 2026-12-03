"""Telegram source reader (Telethon user session).

* single posts and albums arrive through Telethon's native ``NewMessage``/``Album`` events;
* each source message becomes one :class:`Candidate`; its media is downloaded once and
  shared by every workspace subscribed to that channel;
* the source list is re-synchronised when workspaces change (event) and every 30 minutes,
  instead of walking all dialogs every two minutes.
"""

from __future__ import annotations

import asyncio
import base64
import html
import logging
from datetime import timedelta
from itertools import groupby
from pathlib import Path

from telethon import TelegramClient, events
from telethon.errors import FloodWaitError, UserAlreadyParticipantError
from telethon.sessions import StringSession
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.utils import get_peer_id

from app.core.config import Settings
from app.core.health import ERROR, ONLINE, WARNING, HealthRegistry
from app.core.text import entities_to_html
from app.core.timeutil import utc_now
from app.db import FeedbackRepo, WorkspaceRepo
from app.db.posts import READY
from app.services.emoji import EmojiService
from app.services.pipeline import Candidate, MediaItem, Pipeline
from app.services.policy import QuotaPolicy, current_period
from app.services.telegram_proxy import ensure_proxy

log = logging.getLogger(__name__)

SYNC_INTERVAL = 1800
MAX_VIDEO_BYTES = 45 * 1024 * 1024  # Bot API upload limit is 50 MB
FATAL_AUTH_ERRORS = {
    "AuthKeyDuplicatedError",
    "AuthKeyUnregisteredError",
    "UnauthorizedError",
    "SessionRevokedError",
    "UserDeactivatedError",
    "UserDeactivatedBanError",
}


class ReaderNotAuthorized(RuntimeError):
    pass


def _media_kind(message) -> str | None:
    if getattr(message, "photo", None):
        return "photo"
    if getattr(message, "video", None):
        size = getattr(getattr(message, "file", None), "size", 0) or 0
        return "video" if size <= MAX_VIDEO_BYTES else None
    return None


def build_candidate(source: str, messages: list) -> Candidate:
    messages = sorted(messages, key=lambda m: m.id)
    text_html = ""
    for message in messages:
        if (message.message or "").strip():
            text_html = entities_to_html(message.message, message.entities)
            break
    media = []
    for message in messages:
        kind = _media_kind(message)
        if kind:
            media.append(MediaItem(kind=kind, source_message_id=message.id, loader=lambda m=message: _download(m)))
    return Candidate(source=source, message_id=messages[0].id, text_html=text_html, media=media)


async def _download(message) -> bytes:
    for attempt in range(3):
        try:
            data = await message.download_media(file=bytes)
            if data:
                return bytes(data)
        except FloodWaitError as exc:
            await asyncio.sleep(min(exc.seconds + 1, 60))
        except (ConnectionError, OSError):
            if attempt == 2:
                raise
            await asyncio.sleep(1 + attempt)
    raise RuntimeError("Telegram returned empty media")


class TelegramReader:
    def __init__(
        self,
        settings: Settings,
        workspace: WorkspaceRepo,
        feedback: FeedbackRepo,
        pipeline: Pipeline,
        emoji: EmojiService,
        quotas: QuotaPolicy,
        health: HealthRegistry,
        notify_owner,
    ) -> None:
        self.settings = settings
        self.workspace = workspace
        self.feedback = feedback
        self.pipeline = pipeline
        self.emoji = emoji
        self.quotas = quotas
        self.health = health
        self.notify_owner = notify_owner
        self.client: TelegramClient | None = None
        self.identity: dict = {}
        self._stopping = False
        self._last_failure = ""
        self._chat_to_source: dict[int, str] = {}
        self._subscribers: dict[str, list[int]] = {}
        self.sync_requested = asyncio.Event()
        self.replacements_requested = asyncio.Event()

    @property
    def configured(self) -> bool:
        s = self.settings
        return bool(s.reader_session_b64 or (s.telegram_session and s.telegram_api_id and s.telegram_api_hash))

    @property
    def online(self) -> bool:
        return bool(self.client and self.client.is_connected() and self.identity)

    def _build(self) -> TelegramClient:
        s = self.settings
        if s.reader_session_b64:
            from opentele2.tl import TelegramClient as DesktopClient

            path = Path(s.session_file_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(base64.b64decode(s.reader_session_b64))
            return DesktopClient(str(path), proxy=s.proxy)
        return TelegramClient(StringSession(s.telegram_session), s.telegram_api_id, s.telegram_api_hash, proxy=s.proxy)

    # ---- lifecycle --------------------------------------------------------------------------------
    async def run(self) -> None:
        """Supervised worker: connect, sync, listen. Fatal auth problems stop the worker (bot stays up)."""
        if not self.configured:
            self.health.mark("reader", WARNING, "not configured")
            return
        try:
            await ensure_proxy(self.settings)
            self.client = self._build()
            await self.client.connect()
            if not await self.client.is_user_authorized():
                raise ReaderNotAuthorized("Telegram .session is not authorized")
            me = await self.client.get_me()
        except Exception as exc:
            await self._report_start_failure(exc)
            if isinstance(exc, ReaderNotAuthorized) or type(exc).__name__ in FATAL_AUTH_ERRORS:
                return
            raise
        self.identity = {"id": me.id, "username": me.username or "", "name": " ".join(filter(None, [me.first_name, me.last_name]))}
        self.client.add_event_handler(self._on_message, events.NewMessage(func=self._is_single_source_message))
        self.client.add_event_handler(self._on_album, events.Album(func=lambda e: e.chat_id in self._chat_to_source))
        await self.sync_sources()
        self._last_failure = ""
        await self.workspace.set_global("reader_status", "ONLINE")
        await self.workspace.set_global("reader_error", "")
        self.health.mark("reader", ONLINE, f"@{self.identity['username'] or self.identity['id']}", sources=len(self._chat_to_source))
        log.info("Reader online as %s, sources=%d", self.identity, len(self._chat_to_source))

        workers = [
            asyncio.create_task(self._sync_loop(), name="reader-sync"),
            asyncio.create_task(self._replacement_loop(), name="reader-replacements"),
            asyncio.create_task(self.backfill(), name="reader-backfill"),
        ]
        try:
            await self.client.run_until_disconnected()
            # Telethon returns normally when it gives up reconnecting. Raising lets the supervisor
            # start a fresh connection; returning would stop collection until the next deploy.
            if not self._stopping:
                raise ConnectionError("Telegram reader connection lost")
        finally:
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            self.identity = {}
            self.health.mark("reader", ERROR, "disconnected")

    async def stop(self) -> None:
        self._stopping = True
        if self.client is not None:
            await self.client.disconnect()

    async def _report_start_failure(self, exc: BaseException) -> None:
        name = type(exc).__name__
        if isinstance(exc, ReaderNotAuthorized) or name in {"AuthKeyUnregisteredError", "UnauthorizedError"}:
            status, hint = "SESSION_INVALID", "Сесія Telegram не авторизована або відкликана. Створи нову й онови її в Railway."
        elif name == "AuthKeyDuplicatedError":
            status, hint = (
                "AUTH_KEY_DUPLICATED",
                "Сесію Telegram використано з двох адрес одночасно, тому Telegram її закрив. Створи нову й не запускай її більше ніде.",
            )
        else:
            status, hint = name.upper(), f"{name}: {str(exc)[:300]}"
        log.error("Reader failed to start: %s", hint)
        self.health.mark("reader", ERROR, status)
        await self.workspace.set_global("reader_status", status)
        await self.workspace.set_global("reader_error", f"{name}: {str(exc)[:900]}")
        if status == self._last_failure:
            return  # already reported; the supervisor retries every minute
        self._last_failure = status
        await self.notify_owner(
            f"⚠️ <b>Збір із Telegram-каналів зупинено</b>\n\n{html.escape(hint)}\n\n<code>{html.escape(status)}</code>\n"
            "<i>Бот, застосунок і новини з сайтів працюють далі.</i>"
        )

    # ---- sources -------------------------------------------------------------------------------
    async def sync_sources(self) -> tuple[int, list[str]]:
        assert self.client is not None
        wanted = await self.workspace.all_active_sources()
        joined: dict[str, int] = {}
        async for dialog in self.client.iter_dialogs():
            username = getattr(dialog.entity, "username", None)
            if username and username.lower() in wanted:
                joined[username.lower()] = int(dialog.id)
        missing: list[str] = []
        joined_now = 0
        flood_blocked = False
        for name in sorted(set(wanted) - set(joined)):
            if flood_blocked:
                missing.append(name)
                continue
            try:
                entity = await self.client.get_entity(name)
                try:
                    await self.client(JoinChannelRequest(entity))
                    joined_now += 1
                    await asyncio.sleep(3)
                except UserAlreadyParticipantError:
                    pass
                joined[name] = int(get_peer_id(entity))
            except FloodWaitError as exc:
                log.warning("FloodWait %ss while joining @%s; remaining joins postponed", exc.seconds, name)
                flood_blocked = True
                missing.append(name)
            except Exception as exc:
                log.warning("Cannot resolve/join source @%s: %s", name, exc)
                missing.append(name)
        self._chat_to_source = {chat_id: name for name, chat_id in joined.items()}
        self._subscribers = {name: wanted[name] for name in joined}
        await self.workspace.set_global("active_sources", str(len(joined)))
        await self.workspace.set_global("missing_sources", ",".join(missing))
        self.health.mark("reader", ONLINE, f"{len(joined)} sources", sources=len(joined), missing=len(missing))
        log.info("Source sync: active=%d joined_now=%d missing=%d", len(joined), joined_now, len(missing))
        return joined_now, missing

    async def _sync_loop(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self.sync_requested.wait(), timeout=SYNC_INTERVAL)
            except TimeoutError:
                pass
            self.sync_requested.clear()
            await asyncio.sleep(2)  # coalesce bursts of source edits
            try:
                await self.sync_sources()
            except Exception:
                log.exception("Source sync failed")

    def source_status(self) -> dict:
        return {"active": len(self._chat_to_source), "sources": sorted(self._subscribers)}

    # ---- incoming -------------------------------------------------------------------------------
    def _is_single_source_message(self, event) -> bool:
        return event.chat_id in self._chat_to_source and not event.message.grouped_id

    async def _on_message(self, event) -> None:
        await self._dispatch(event.chat_id, [event.message])

    async def _on_album(self, event) -> None:
        await self._dispatch(event.chat_id, list(event.messages))

    async def _dispatch(self, chat_id: int, messages: list) -> None:
        source = self._chat_to_source.get(chat_id)
        if not source:
            return
        for message in messages:
            if message.entities:
                try:
                    await self.emoji.learn_from_entities(message.message or "", message.entities, source=f"telegram:{source}")
                except Exception:
                    log.debug("Emoji learning failed", exc_info=True)
        candidate = build_candidate(source, messages)
        subscribers = self._subscribers.get(source, [])
        await asyncio.gather(*(self.pipeline.process(candidate, uid) for uid in subscribers))

    async def backfill(self, minutes: int = 90, per_source: int = 3) -> None:
        """After a restart, pick up fresh posts published while the reader was offline."""
        await asyncio.sleep(5)
        cutoff = utc_now() - timedelta(minutes=minutes)
        for chat_id, source in list(self._chat_to_source.items()):
            try:
                messages = [m for m in await self.client.get_messages(chat_id, limit=per_source * 3) if m.date and m.date >= cutoff]
                for candidate in self._group(source, messages)[:per_source]:
                    await asyncio.gather(*(self.pipeline.process(candidate, uid) for uid in self._subscribers.get(source, [])))
                await asyncio.sleep(0.3)
            except FloodWaitError as exc:
                log.warning("Backfill FloodWait %ss; stopping backfill", exc.seconds)
                return
            except Exception:
                log.exception("Backfill failed for @%s", source)

    def _group(self, source: str, messages: list) -> list[Candidate]:
        ordered = sorted(messages, key=lambda m: (m.grouped_id or m.id, m.id))
        groups = [list(items) for _, items in groupby(ordered, key=lambda m: m.grouped_id or m.id)]
        return [build_candidate(source, group) for group in sorted(groups, key=lambda g: g[0].date, reverse=True)]

    # ---- replacements after editorial rejection -------------------------------------------------------
    async def _replacement_loop(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self.replacements_requested.wait(), timeout=600)
            except TimeoutError:
                pass
            self.replacements_requested.clear()
            try:
                for request in await self.feedback.pending_replacements():
                    await self._fulfil(request)
            except Exception:
                log.exception("Replacement processing failed")

    async def _fulfil(self, request: dict) -> None:
        uid = int(request["user_id"])
        if current_period(self.settings.tz) != request["period_key"]:
            await self.feedback.finish_replacement(request["id"], "expired")
            return
        ws = await self.workspace.settings(uid)
        if not (await self.quotas.check(uid, ws, check_cooldown=False)).allowed:
            await self.feedback.finish_replacement(request["id"], "fulfilled")
            return
        cutoff = utc_now() - timedelta(hours=18)
        for chat_id, source in list(self._chat_to_source.items()):
            if uid not in self._subscribers.get(source, []):
                continue
            try:
                messages = [m for m in await self.client.get_messages(chat_id, limit=12) if m.date and m.date >= cutoff]
            except FloodWaitError as exc:
                log.warning("Replacement scan FloodWait %ss", exc.seconds)
                return
            for candidate in self._group(source, messages):
                outcome = await self.pipeline.process(candidate, uid, bypass_cooldown=True)
                if outcome.status == READY:
                    await self.feedback.finish_replacement(request["id"], "fulfilled")
                    return
            await asyncio.sleep(0.2)
