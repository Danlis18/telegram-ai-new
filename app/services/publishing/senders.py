"""Channel senders: Premium user account (keeps custom emoji, 4096-char captions) and Bot API fallback."""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from telegram import Bot, LinkPreviewOptions
from telethon.utils import get_peer_id

from app.core.config import Settings
from app.core.health import ERROR, ONLINE, WARNING, HealthRegistry
from app.core.text import plain_multiline, utf16_len
from app.services.publishing.formatter import html_to_mtproto
from app.services.telegram_media import TelegramMedia, input_media

log = logging.getLogger(__name__)

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
BOT_CAPTION_LIMIT = 1024
PREMIUM_CAPTION_LIMIT = 4096


@dataclass
class OutgoingMedia:
    kind: str  # photo | video
    file_id: str


class WriteForbidden(RuntimeError):
    pass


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
        if len(media) > 1:
            payload = [input_media(m.kind, m.file_id, caption=caption if i == 0 else None) for i, m in enumerate(media)]
            ids = [m.message_id for m in await self.bot.send_media_group(chat, media=payload)]
        elif media:
            item = media[0]
            if item.kind == "video":
                sent = await self.bot.send_video(chat, item.file_id, caption=caption, parse_mode="HTML", supports_streaming=True)
            else:
                sent = await self.bot.send_photo(chat, item.file_id, caption=caption, parse_mode="HTML")
            ids = [sent.message_id]
        if not media or not fits:
            sent = await self.bot.send_message(chat, text_html, parse_mode="HTML", link_preview_options=NO_PREVIEW)
            ids.append(sent.message_id)
        return ids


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

    @property
    def configured(self) -> bool:
        return bool(self.settings.publisher_session_b64)

    async def start(self) -> None:
        payload = self.settings.publisher_session_b64
        if not payload:
            self.health.mark("premium_publisher", WARNING, "not configured")
            return
        try:
            from opentele2.tl import TelegramClient

            path = Path(self.settings.publisher_session_file_path)
            await asyncio.to_thread(_write_session, path, base64.b64decode(payload))
            self.client = TelegramClient(str(path), proxy=self.settings.proxy)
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
            raise RuntimeError("Premium publisher offline")
        if not self.client.is_connected():
            await self.client.connect()
        try:
            entity = await self._entity(channel_ref)
            text, entities = html_to_mtproto(text_html)
            fits = utf16_len(text) <= PREMIUM_CAPTION_LIMIT
            files = []
            for index, item in enumerate(media, 1):
                buf = BytesIO(await self.media.download(item.file_id))
                buf.name = f"media_{index}.{'mp4' if item.kind == 'video' else 'jpg'}"
                files.append(buf)
            ids: list[int] = []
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
                ids = [m.id for m in (sent if isinstance(sent, list) else [sent])]
            if not files or not fits:
                message = await self.client.send_message(entity, text, formatting_entities=entities, link_preview=False)
                ids.append(message.id)
            return ids
        except Exception as exc:
            if _is_write_forbidden(exc):
                raise WriteForbidden(str(exc)) from exc
            raise
