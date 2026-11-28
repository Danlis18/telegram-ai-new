"""Post cards in the user's private chat with the bot.

A card is the moderation surface for one post. Single-media posts are one message
(media + caption + buttons); albums and long texts are the media group followed by a
text card. Media uploaded here also yields the Bot API ``file_id`` values the
platform stores, so no separate storage uploads are needed.
"""

from __future__ import annotations

import html
import logging
from contextlib import suppress
from datetime import datetime

from telegram import Bot, InlineKeyboardMarkup, LinkPreviewOptions, Message
from telegram.error import BadRequest, TelegramError

from app.bot import keyboards, ui
from app.core.config import Settings
from app.core.text import plain_multiline, truncate_html_caption, utf16_len
from app.core.timeutil import from_db
from app.db import FeedbackRepo, PostsRepo, WorkspaceRepo
from app.db.posts import FAILED, PUBLISHED, READY, SCHEDULED
from app.services.ai.editor import normalize_post_html
from app.services.telegram_media import file_value, input_media, sent_file_id

log = logging.getLogger(__name__)
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
CAPTION_LIMIT = 1024


class CardService:
    def __init__(self, settings: Settings, bot: Bot, posts: PostsRepo, workspace: WorkspaceRepo, feedback: FeedbackRepo) -> None:
        self.settings = settings
        self.bot = bot
        self.posts = posts
        self.workspace = workspace
        self.feedback = feedback

    # ---- rendering ---------------------------------------------------------------------------
    def _local(self, value: str | None) -> str:
        parsed = from_db(value)
        return parsed.astimezone(self.settings.tz).strftime("%d.%m %H:%M") if parsed else "—"

    async def render(self, user_id: int, post: dict, media: list[dict] | None = None) -> tuple[str, InlineKeyboardMarkup]:
        media = media if media is not None else await self.posts.media(int(post["id"]))
        targets = await self.workspace.list_targets(user_id)
        target = await self.workspace.resolve_target(user_id, source=post.get("source"), target_id=post.get("target_id"))
        status = post.get("status")
        source = str(post.get("source") or "")
        source_label = source if source.startswith("web:") else f"@{source}"
        status_line = {
            READY: ui.tag("ready"),
            SCHEDULED: f"{ui.tag('plan')} <code>{self._local(post.get('scheduled_at'))}</code>",
            FAILED: ui.tag("error"),
            PUBLISHED: f"{ui.tag('sent')} <code>{self._local(post.get('published_at'))}</code>",
        }.get(status, ui.tag(str(status)))
        target_label = str(target.get("title") or target["channel_ref"]) if target else "—"
        lines = [
            f"{status_line} <code>post#{post['id']}</code> <code>ai:{int(post.get('score') or 0)}%</code>",
            f"<code>{html.escape(source_label)} → {html.escape(target_label)}</code>",
        ]
        if status == FAILED and post.get("last_error"):
            lines.append(f"<pre>{html.escape(str(post['last_error'])[:300])}</pre>")
        text = "\n".join(lines) + "\n\n" + normalize_post_html(post.get("rewritten_text") or "")
        has_photo = any(m["media_type"] == "photo" for m in media)
        has_edited = any(m.get("edited_file_id") for m in media)
        keyboard = keyboards.post_actions(post, has_photo=has_photo, has_edited=has_edited, multi_target=len(targets) > 1)
        return text, keyboard

    async def _track(self, chat_id: int, messages: list[Message]) -> None:
        for message in messages:
            await self.feedback.track_message(chat_id, message.message_id)

    # ---- sending -----------------------------------------------------------------------------------
    async def send(self, user_id: int, post: dict, *, uploads: list[tuple[str, bytes]] | None = None) -> list[str]:
        """Send a new card. ``uploads`` are raw media to upload; otherwise stored file ids are reused.

        Returns the file ids of the uploaded media (empty when reusing stored media).
        """
        stored = await self.posts.media(int(post["id"]))
        text, keyboard = await self.render(user_id, post, stored)
        items: list[tuple[str, object]] = (
            [(kind, data) for kind, data in uploads]
            if uploads
            else [(m["media_type"], m.get("edited_file_id") or m["original_file_id"]) for m in stored]
        )
        fits = utf16_len(plain_multiline(text)) <= CAPTION_LIMIT
        file_ids: list[str] = []

        if len(items) == 1 and fits:
            kind, value = items[0]
            if kind == "video":
                message = await self.bot.send_video(
                    user_id, file_value(kind, value), caption=text, parse_mode="HTML", reply_markup=keyboard, supports_streaming=True
                )
            else:
                message = await self.bot.send_photo(
                    user_id, file_value(kind, value), caption=text, parse_mode="HTML", reply_markup=keyboard
                )
            if uploads:
                file_ids = [sent_file_id(message, kind)]
            await self.posts.set_card(int(post["id"]), user_id, message.message_id, kind="media")
            await self._track(user_id, [message])
            return file_ids

        media_messages: list[Message] = []
        if len(items) == 1:
            kind, value = items[0]
            sender = self.bot.send_video if kind == "video" else self.bot.send_photo
            media_messages = [await sender(user_id, file_value(kind, value))]
        elif items:
            media_messages = list(await self.bot.send_media_group(user_id, [input_media(k, v) for k, v in items[:10]]))
        if uploads:
            file_ids = [sent_file_id(msg, kind) for msg, (kind, _) in zip(media_messages, items, strict=False)]
        card = await self.bot.send_message(user_id, text, parse_mode="HTML", reply_markup=keyboard, link_preview_options=NO_PREVIEW)
        await self.posts.set_card(
            int(post["id"]), user_id, card.message_id, kind="text", media_message_ids=[m.message_id for m in media_messages]
        )
        await self._track(user_id, [*media_messages, card])
        return file_ids

    async def refresh(self, user_id: int, post_id: int, *, note: str | None = None) -> None:
        """Re-render an existing card in place (status, text or buttons changed)."""
        post = await self.posts.get(user_id, post_id)
        card = await self.posts.card(post_id)
        if not post or not card:
            return
        text, keyboard = await self.render(user_id, post)
        if note:
            text = f"{note}\n{text}"
        try:
            if card["kind"] == "media":
                await self.bot.edit_message_caption(
                    card["chat_id"], card["message_id"], caption=truncate_html_caption(text), parse_mode="HTML", reply_markup=keyboard
                )
            else:
                await self.bot.edit_message_text(
                    text, card["chat_id"], card["message_id"], parse_mode="HTML", reply_markup=keyboard, link_preview_options=NO_PREVIEW
                )
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():
                log.info("Card %s cannot be edited (%s); sending a fresh one", post_id, exc)
                await self.send(user_id, post)

    async def show_markup(self, user_id: int, post_id: int, keyboard: InlineKeyboardMarkup) -> None:
        card = await self.posts.card(post_id)
        if not card:
            return
        with suppress(BadRequest):
            await self.bot.edit_message_reply_markup(card["chat_id"], card["message_id"], reply_markup=keyboard)

    async def replace_media(self, user_id: int, post_id: int, replacements: dict[int, bytes]) -> dict[int, str]:
        """Swap media items (position -> new bytes) in the card and return their new file ids."""
        post = await self.posts.get(user_id, post_id)
        card = await self.posts.card(post_id)
        media = await self.posts.media(post_id)
        if not post or not media:
            return {}
        text, keyboard = await self.render(user_id, post, media)
        result: dict[int, str] = {}
        if card and card["kind"] == "media" and len(media) == 1 and 0 in replacements:
            item = media[0]
            message = await self.bot.edit_message_media(
                input_media(item["media_type"], replacements[0], caption=truncate_html_caption(text)),
                chat_id=card["chat_id"],
                message_id=card["message_id"],
                reply_markup=keyboard,
            )
            if isinstance(message, Message):
                result[0] = sent_file_id(message, item["media_type"])
            return result
        # Album / text card: upload a fresh media set, drop the old one, keep the card.
        values = [replacements.get(m["position"], m.get("edited_file_id") or m["original_file_id"]) for m in media]
        sent = list(await self.bot.send_media_group(user_id, [input_media(m["media_type"], v) for m, v in zip(media, values, strict=True)]))
        for item, message in zip(media, sent, strict=False):
            if item["position"] in replacements:
                result[item["position"]] = sent_file_id(message, item["media_type"])
        if card:
            for old_id in card.get("media_message_ids") or []:
                with suppress(TelegramError):
                    await self.bot.delete_message(card["chat_id"], old_id)
            await self.posts.set_card(
                post_id, card["chat_id"], card["message_id"], kind=card["kind"], media_message_ids=[m.message_id for m in sent]
            )
        await self._track(user_id, sent)
        return result

    async def notify(self, user_id: int, text: str, keyboard: InlineKeyboardMarkup | None = None) -> Message | None:
        try:
            message = await self.bot.send_message(user_id, text, parse_mode="HTML", reply_markup=keyboard, link_preview_options=NO_PREVIEW)
        except TelegramError:
            log.warning("Cannot notify user %s", user_id, exc_info=True)
            return None
        await self.feedback.track_message(user_id, message.message_id)
        return message

    async def cleanup_once(self, now: datetime) -> int:
        from datetime import timedelta

        expired = await self.feedback.expired_messages(now - timedelta(hours=self.settings.bot_chat_cleanup_hours))
        for chat_id, message_id in expired:
            with suppress(TelegramError):
                await self.bot.delete_message(chat_id, message_id)
        await self.feedback.forget_messages(expired)
        return len(expired)
