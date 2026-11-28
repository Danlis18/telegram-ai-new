"""Telegram as the media store: posts keep Bot API ``file_id`` values, bytes are fetched on demand."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from io import BytesIO

from telegram import Bot, InputMediaPhoto, InputMediaVideo

MAX_BOT_DOWNLOAD = 20 * 1024 * 1024  # Bot API getFile limit


class MediaDownloadError(RuntimeError):
    pass


class TelegramMedia:
    def __init__(self, bot: Bot, cache_items: int = 24) -> None:
        self.bot = bot
        # Small LRU so a post's media is not downloaded twice in a row (preview -> publish).
        self._cache: OrderedDict[str, bytes] = OrderedDict()
        self._cache_items = cache_items
        self._cache_bytes_limit = 60 * 1024 * 1024
        self._lock = asyncio.Lock()

    async def download(self, file_id: str) -> bytes:
        async with self._lock:
            cached = self._cache.get(file_id)
            if cached is not None:
                self._cache.move_to_end(file_id)
                return cached
        tg_file = await self.bot.get_file(file_id)
        if tg_file.file_size and tg_file.file_size > MAX_BOT_DOWNLOAD:
            raise MediaDownloadError("Файл більший за 20 МБ — Bot API не може його завантажити")
        data = bytes(await tg_file.download_as_bytearray())
        if not data:
            raise MediaDownloadError("Telegram повернув порожній файл")
        async with self._lock:
            self._cache[file_id] = data
            while len(self._cache) > self._cache_items or sum(map(len, self._cache.values())) > self._cache_bytes_limit:
                self._cache.popitem(last=False)
        return data


def file_value(kind: str, value):
    """A file_id string stays as is; raw bytes become a named stream for upload."""
    if isinstance(value, bytes):
        stream = BytesIO(value)
        stream.name = "video.mp4" if kind == "video" else "photo.jpg"
        return stream
    return value


def input_media(kind: str, value, *, caption: str | None = None):
    """Build ``InputMediaPhoto``/``InputMediaVideo`` from a file_id or raw bytes."""
    value = file_value(kind, value)
    parse_mode = "HTML" if caption else None
    if kind == "video":
        return InputMediaVideo(media=value, caption=caption, parse_mode=parse_mode, supports_streaming=True)
    return InputMediaPhoto(media=value, caption=caption, parse_mode=parse_mode)


def sent_file_id(message, kind: str) -> str:
    if kind == "video" and message.video:
        return message.video.file_id
    if kind == "photo" and message.photo:
        return message.photo[-1].file_id
    raise MediaDownloadError(f"Telegram did not return a {kind} file_id")
