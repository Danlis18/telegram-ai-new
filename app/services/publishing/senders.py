"""Channel senders: Premium user account (keeps custom emoji, 4096-char captions) and Bot API fallback."""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import time
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import httpx
from telegram import Bot, LinkPreviewOptions
from telegram.error import BadRequest, Forbidden, InvalidToken, NetworkError, RetryAfter
from telethon.errors import BadRequestError as TelethonBadRequest
from telethon.errors import ForbiddenError as TelethonForbidden
from telethon.utils import get_peer_id

from app.core.config import Settings
from app.core.health import ERROR, ONLINE, WARNING, HealthRegistry
from app.core.text import plain_multiline, utf16_len
from app.services.publishing.formatter import html_to_mtproto
from app.services.telegram_media import MediaDownloadError, TelegramMedia, input_media
from app.services.telegram_proxy import ensure_proxy

log = logging.getLogger(__name__)

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
BOT_CAPTION_LIMIT = 1024
PREMIUM_CAPTION_LIMIT = 4096
RECONNECT_SECONDS = 60
# Telegram's own custom emoji sets: forum topic icons and emoji statuses, one consistent style.
OFFICIAL_EMOJI = (
    "InputStickerSetEmojiDefaultTopicIcons",
    "InputStickerSetEmojiDefaultStatuses",
    "InputStickerSetEmojiChannelDefaultStatuses",
)
# httpx failures that happen before a request leaves the machine.
_NEVER_LEFT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


@dataclass
class OutgoingMedia:
    kind: str  # photo | video
    file_id: str


@dataclass
class EmojiPack:
    id: int
    short_name: str
    title: str
    emoji: list[tuple[str, int]]  # (its ordinary emoji, custom emoji id)


class WriteForbidden(RuntimeError):
    """The account cannot post to this channel. Raised only when nothing was sent."""


class NotSent(RuntimeError):
    """Delivery failed before anything could reach the channel, so retrying is safe."""

    def __init__(self, message: str, retry_after: int = 0) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class PartiallySent(RuntimeError):
    """Some messages of the post are already in the channel. Never retry automatically."""

    def __init__(self, message: str, message_ids: list[int]) -> None:
        super().__init__(message)
        self.message_ids = message_ids


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:500]


def is_permanent(exc: BaseException) -> bool:
    """Telegram understood the request and refused it: retrying cannot help."""
    return isinstance(exc, BadRequest | Forbidden | InvalidToken | MediaDownloadError | TelethonBadRequest | TelethonForbidden)


def retry_delay(exc: BaseException) -> int | None:
    """Seconds to wait before a retry that cannot duplicate the post, or ``None`` if a retry is unsafe.

    A lost response (read timeout, dropped connection) is *not* retryable: Telegram may
    already have published the post.
    """
    if isinstance(exc, NotSent):
        return exc.retry_after or 60
    if isinstance(exc, RetryAfter):
        value = exc.retry_after
        return int(value.total_seconds() if hasattr(value, "total_seconds") else value)
    if type(exc).__name__ == "FloodWaitError":
        return int(getattr(exc, "seconds", 0) or 60)
    if isinstance(exc, NetworkError) and not isinstance(exc, BadRequest) and isinstance(exc.__cause__, _NEVER_LEFT):
        return 60
    return None


def _custom_emoji(documents) -> list[tuple[int, str, object]]:
    from telethon.tl import types

    return [
        (int(doc.id), attr.alt, attr.stickerset)
        for doc in documents or []
        for attr in getattr(doc, "attributes", None) or []
        if isinstance(attr, types.DocumentAttributeCustomEmoji)
    ]


def _write_session(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _is_write_forbidden(exc: BaseException) -> bool:
    name = type(exc).__name__
    text = str(exc).casefold()
    return name in {"ChatWriteForbiddenError", "UserBannedInChannelError", "ChannelPrivateError", "ChatAdminRequiredError"} or any(
        marker in text for marker in ("can't write in this chat", "cannot write in this chat", "write forbidden", "admin privileges")
    )


class BotSender:
    via = "bot"

    def __init__(self, bot: Bot) -> None:
        self.bot = bot

    async def send(self, channel_ref: str, text_html: str, media: list[OutgoingMedia]) -> list[int]:
        chat = int(channel_ref) if re.fullmatch(r"-?\d+", channel_ref) else channel_ref
        fits = utf16_len(plain_multiline(text_html)) <= BOT_CAPTION_LIMIT
        caption = text_html if fits else None
        ids: list[int] = []
        try:
            await self._deliver(chat, text_html, caption, media, ids)
        except Exception as exc:
            if ids:
                raise PartiallySent(_describe(exc), ids) from exc
            raise
        return ids

    async def _deliver(self, chat, text_html: str, caption: str | None, media: list[OutgoingMedia], ids: list[int]) -> None:
        if len(media) > 1:
            payload = [input_media(m.kind, m.file_id, caption=caption if i == 0 else None) for i, m in enumerate(media)]
            ids.extend(m.message_id for m in await self.bot.send_media_group(chat, media=payload))
        elif media:
            item = media[0]
            if item.kind == "video":
                sent = await self.bot.send_video(chat, item.file_id, caption=caption, parse_mode="HTML", supports_streaming=True)
            else:
                sent = await self.bot.send_photo(chat, item.file_id, caption=caption, parse_mode="HTML")
            ids.append(sent.message_id)
        if not media or caption is None:
            sent = await self.bot.send_message(chat, text_html, parse_mode="HTML", link_preview_options=NO_PREVIEW)
            ids.append(sent.message_id)


class PremiumSender:
    """Publishes through a Telegram Premium user account (Telethon)."""

    via = "premium"

    def __init__(self, settings: Settings, health: HealthRegistry, media: TelegramMedia) -> None:
        self.settings = settings
        self.health = health
        self.media = media
        self.client = None
        self.username = ""
        self.online = False
        self.error = ""
        self._entities: dict[str, object] = {}
        self._start_lock = asyncio.Lock()
        self._last_start = float("-inf")

    @property
    def configured(self) -> bool:
        return bool(self.settings.telegram_publisher_session or self.settings.publisher_session_b64)

    def _build(self):
        """A string session (``TELEGRAM_PUBLISHER_SESSION``) or a desktop session file (``…_FILE_B64``)."""
        s = self.settings
        if s.telegram_publisher_session:
            if s.telegram_publisher_session == s.telegram_session:
                # Two connections with one session make Telegram revoke it, and collection would stop too.
                raise RuntimeError("TELEGRAM_PUBLISHER_SESSION is the same as TELEGRAM_SESSION: create a separate session")
            if not (s.telegram_api_id and s.telegram_api_hash):
                raise RuntimeError("TELEGRAM_PUBLISHER_SESSION needs TELEGRAM_API_ID and TELEGRAM_API_HASH")
            from telethon import TelegramClient
            from telethon.sessions import StringSession

            return TelegramClient(StringSession(s.telegram_publisher_session), s.telegram_api_id, s.telegram_api_hash, proxy=s.proxy)
        from opentele2.tl import TelegramClient

        return TelegramClient(str(Path(s.publisher_session_file_path)), proxy=s.proxy)

    async def ensure_online(self) -> bool:
        """Reconnect an offline Premium account (at most once a minute) instead of waiting for a restart."""
        if self.online or not self.configured:
            return self.online
        async with self._start_lock:
            if not self.online and time.monotonic() - self._last_start >= RECONNECT_SECONDS:
                await self.start()
        return self.online

    async def start(self) -> None:
        if not self.configured:
            self.health.mark("premium_publisher", WARNING, "not configured")
            return
        payload = self.settings.publisher_session_b64
        self._last_start = time.monotonic()
        try:
            await self.stop()
            await ensure_proxy(self.settings)
            if payload and not self.settings.telegram_publisher_session:
                path = Path(self.settings.publisher_session_file_path)
                await asyncio.to_thread(_write_session, path, base64.b64decode(payload))
            self.client = self._build()
            await self.client.connect()
            if not await self.client.is_user_authorized():
                raise RuntimeError("Publisher .session is not authorized")
            me = await self.client.get_me()
            if not getattr(me, "premium", False):
                raise RuntimeError("Publisher account has no Telegram Premium")
            self.username = getattr(me, "username", None) or str(me.id)
            self.online, self.error = True, ""
            self.health.mark("premium_publisher", ONLINE, f"@{self.username}", premium=True)
            log.info("Premium publisher online @%s", self.username)
        except Exception as exc:
            self.online, self.error = False, f"{type(exc).__name__}: {exc}"[:300]
            self.health.mark("premium_publisher", ERROR, self.error)
            log.exception("Premium publisher startup failed")

    async def stop(self) -> None:
        if self.client is not None:
            await self.client.disconnect()

    # ---- Premium (custom) emoji ----------------------------------------------------------------------
    async def _client(self):
        if not await self.ensure_online() or self.client is None:
            raise NotSent(f"Premium-акаунт офлайн: {self.error or 'невідома причина'}")
        if not self.client.is_connected():
            await self.client.connect()
        return self.client

    async def emoji_pack(self, pack) -> EmojiPack:
        """A custom emoji pack: ``pack`` is a short name, a Telethon ``InputStickerSet…`` or one of ``OFFICIAL_EMOJI``."""
        from telethon.tl import functions, types

        if isinstance(pack, str):
            pack = getattr(types, pack)() if pack in OFFICIAL_EMOJI else types.InputStickerSetShortName(short_name=pack)
        client = await self._client()
        result = await client(functions.messages.GetStickerSetRequest(stickerset=pack, hash=0))
        info = result.set
        emoji = [(alt, doc_id) for doc_id, alt, _ in _custom_emoji(getattr(result, "documents", None))]
        return EmojiPack(int(info.id), info.short_name or "", info.title or "", emoji)

    async def search_emoji(self, emoticon: str) -> list[int]:
        """Custom emoji Telegram suggests for an ordinary one, best first."""
        from telethon.tl import functions

        client = await self._client()
        result = await client(functions.messages.SearchCustomEmojiRequest(emoticon=emoticon, hash=0))
        return [int(item) for item in getattr(result, "document_id", None) or []]

    async def emoji_documents(self, ids: list[int]) -> list[tuple[int, str, object]]:
        """``(custom emoji id, its emoji, its pack)`` for each id."""
        from telethon.tl import functions

        client = await self._client()
        return _custom_emoji(await client(functions.messages.GetCustomEmojiDocumentsRequest(document_id=list(ids))))

    async def _entity(self, channel_ref: str):
        cached = self._entities.get(channel_ref)
        if cached is not None:
            return cached
        if re.fullmatch(r"-?\d+", channel_ref):
            wanted = int(channel_ref)
            async for dialog in self.client.iter_dialogs():
                if wanted in {int(dialog.id), int(get_peer_id(dialog.entity))}:
                    self._entities[channel_ref] = dialog.entity
                    return dialog.entity
            raise WriteForbidden(f"Premium account cannot see channel {channel_ref}: add it as a channel admin")
        entity = await self.client.get_entity(channel_ref)
        self._entities[channel_ref] = entity
        return entity

    async def send(self, channel_ref: str, text_html: str, media: list[OutgoingMedia]) -> list[int]:
        if not self.online or self.client is None:
            raise NotSent(f"Premium-акаунт офлайн: {self.error or 'невідома причина'}")
        try:
            # Everything here happens before the first send, so a failure is always safe to retry.
            if not self.client.is_connected():
                await self.client.connect()
            entity = await self._entity(channel_ref)
            files = []
            for index, item in enumerate(media, 1):
                buf = BytesIO(await self.media.download(item.file_id))
                buf.name = f"media_{index}.{'mp4' if item.kind == 'video' else 'jpg'}"
                files.append(buf)
        except WriteForbidden:
            raise
        except Exception as exc:
            if _is_write_forbidden(exc):
                raise WriteForbidden(str(exc)) from exc
            if is_permanent(exc):
                raise
            raise NotSent(_describe(exc), int(getattr(exc, "seconds", 0) or 0)) from exc
        ids: list[int] = []
        try:
            text, entities = html_to_mtproto(text_html)
            fits = utf16_len(text) <= PREMIUM_CAPTION_LIMIT
            if files:
                caption = [text if fits else ""] + [""] * (len(files) - 1)
                formatting = [entities if fits else []] + [[] for _ in range(len(files) - 1)]
                sent = await self.client.send_file(
                    entity,
                    files if len(files) > 1 else files[0],
                    caption=caption if len(files) > 1 else caption[0],
                    formatting_entities=formatting if len(files) > 1 else formatting[0],
                    supports_streaming=True,
                )
                ids.extend(m.id for m in (sent if isinstance(sent, list) else [sent]))
            if not files or not fits:
                message = await self.client.send_message(entity, text, formatting_entities=entities, link_preview=False)
                ids.append(message.id)
            return ids
        except Exception as exc:
            if ids:
                raise PartiallySent(_describe(exc), ids) from exc
            if _is_write_forbidden(exc):
                raise WriteForbidden(str(exc)) from exc
            raise
