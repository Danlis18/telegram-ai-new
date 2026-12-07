"""Post cards in the user's private chat with the bot.

A card is the moderation surface for one post. Single-media posts are one message
(media + caption + buttons); albums and long texts are the media group followed by a
text card. Media uploaded here also yields the Bot API ``file_id`` values the
platform stores, so no separate storage uploads are needed.
"""

from __future__ import annotations

import html
import json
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
from app.db.posts import FAILED, PROPOSED, PUBLISHED, SCHEDULED
from app.services.ai.editor import normalize_post_html
from app.services.policy import strip_source_footer
from app.services.publishing.formatter import render_post
from app.services.telegram_media import file_value, input_media, sent_file_id

log = logging.getLogger(__name__)
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
CAPTION_LIMIT = 1024
OFFER_TEXT_LIMIT = 700  # a raw news is shown shortened, so the offer fits a photo caption


class CardService:
    def __init__(self, settings: Settings, bot: Bot, posts: PostsRepo, workspace: WorkspaceRepo, feedback: FeedbackRepo) -> None:
        self.settings = settings
        self.bot = bot
        self.posts = posts
        self.workspace = workspace
        self.feedback = feedback
        self._previews: dict[int, tuple[int, list[int]]] = {}  # post id -> chat, preview messages

    # ---- rendering ---------------------------------------------------------------------------
    def _local(self, value: str | None) -> str:
        parsed = from_db(value)
        return parsed.astimezone(self.settings.tz).strftime("%d.%m %H:%M") if parsed else "—"

    async def render(self, user_id: int, post: dict) -> tuple[str, InlineKeyboardMarkup]:
        target = await self.workspace.resolve_target(user_id, source=post.get("source"), target_id=post.get("target_id"))
        status = post.get("status")
        source_label = ui.source(str(post.get("source") or ""))
        target_label = str(target.get("title") or target["channel_ref"]) if target else "—"
        if status == PROPOSED:
            return self._render_offer(post, source_label, target_label)
        label = keyboards.STATUS_LABELS.get(status, str(status))
        when = {SCHEDULED: post.get("scheduled_at"), PUBLISHED: post.get("published_at")}.get(status)
        head = f"{keyboards.STATUS_ICONS.get(status, '•')} {ui.title(label, self._local(when) if when else '')}"
        lines = [
            f"{head} · оцінка AI {int(post.get('score') or 0)}%",
            f"<code>{html.escape(source_label)} → {html.escape(target_label)}</code>",
        ]
        if status == FAILED and post.get("last_error"):
            lines.append(f"<blockquote>{html.escape(str(post['last_error'])[:300])}</blockquote>")
        text = "\n".join(lines) + "\n\n" + normalize_post_html(post.get("rewritten_text") or "")
        return text, keyboards.post_actions(post)

    @staticmethod
    def _render_offer(post: dict, source_label: str, target_label: str) -> tuple[str, InlineKeyboardMarkup]:
        """A raw news offered before any AI: the person decides whether it is worth rewriting."""
        ref = json.loads(post.get("source_ref") or "{}")
        reasons = " · ".join(ref.get("reasons") or []) or "найкраща з того, що зібрано"
        original = plain_multiline(strip_source_footer(post.get("original_text") or "", str(post.get("source") or "")))
        body = html.escape(original[:OFFER_TEXT_LIMIT] + ("…" if len(original) > OFFER_TEXT_LIMIT else ""))
        text = (
            f"{ui.title('🧪 Пропозиція', 'рейтинг ' + str(int(ref.get('rank') or 0)))}\n"
            f"<code>{html.escape(source_label)} → {html.escape(target_label)}</code>\n"
            f"<i>Чому: {html.escape(reasons)}</i>\n\n{body}"
        )
        return text, keyboards.offer_actions(int(post["id"]))

    async def offer_autopilot(self, user_id: int, approved: int, total: int) -> None:
        text = (
            "🤖 <b>Схоже, я вже знаю, які новини ти береш</b>\n\n"
            f"Останні {approved} з {total} новин, які я запропонував першими, ти схвалив. "
            "На автопілоті я сам вибиратиму новину, переписуватиму її й ставитиму в чергу публікації. "
            "Вимкнути можна будь-коли: ⚙️ Налаштування → 🚦 Публікація."
        )
        await self.notify(user_id, text, keyboards.autopilot_offer())

    async def _track(self, chat_id: int, messages: list[Message]) -> None:
        for message in messages:
            await self.feedback.track_message(chat_id, message.message_id)

    # ---- sending -----------------------------------------------------------------------------------
    async def send(self, user_id: int, post: dict, *, uploads: list[tuple[str, bytes]] | None = None) -> list[str]:
        """Send a new card. ``uploads`` are raw media to upload; otherwise stored file ids are reused.

        Returns the file ids of the uploaded media (empty when reusing stored media).
        """
        stored = await self.posts.media(int(post["id"]))
        text, keyboard = await self.render(user_id, post)
        previous = await self.posts.card(int(post["id"]))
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
            await self._remove(previous)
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
        await self._remove(previous)
        return file_ids

    async def _remove(self, card: dict | None) -> None:
        """A post has one card: opening it again moves the card down instead of leaving a copy behind."""
        for message_id in [card["message_id"], *card["media_message_ids"]] if card else []:
            with suppress(TelegramError):
                await self.bot.delete_message(card["chat_id"], message_id)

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
                try:
                    await self.send(user_id, post)
                except TelegramError:
                    log.warning("Card %s cannot be sent to user %s", post_id, user_id, exc_info=True)
        except TelegramError:
            # A card is only a view: failing to redraw it must not fail the action that changed the post.
            log.warning("Card %s of user %s cannot be refreshed", post_id, user_id, exc_info=True)

    async def show_markup(self, user_id: int, post_id: int, keyboard: InlineKeyboardMarkup) -> None:
        card = await self.posts.card(post_id)
        if not card:
            return
        with suppress(BadRequest):
            await self.bot.edit_message_reply_markup(card["chat_id"], card["message_id"], reply_markup=keyboard)

    # ---- the post as the channel will show it -----------------------------------------------------------
    async def preview(self, user_id: int, post: dict, target: dict, keyboard: InlineKeyboardMarkup) -> None:
        """Send the post exactly as it goes to ``target``: its media, text and the channel signature.

        Telegram does not allow buttons under an album, so then the question comes as a message of its own.
        """
        post_id = int(post["id"])
        await self.close_preview(post_id)
        body = render_post(post.get("rewritten_text") or "", target.get("signature_html"))
        items = [(m["media_type"], m.get("edited_file_id") or m["original_file_id"]) for m in await self.posts.media(post_id)][:10]
        fits = utf16_len(plain_multiline(body)) <= CAPTION_LIMIT
        channel = html.escape(str(target.get("title") or target.get("channel_ref") or ""))
        sent: list[Message] = []
        if len(items) == 1 and fits:
            kind, value = items[0]
            if kind == "video":
                sent.append(await self.bot.send_video(user_id, value, caption=body, parse_mode="HTML", reply_markup=keyboard))
            else:
                sent.append(await self.bot.send_photo(user_id, value, caption=body, parse_mode="HTML", reply_markup=keyboard))
        else:
            if len(items) > 1:
                album = [
                    input_media(kind, value, caption=body if index == 0 and fits else None) for index, (kind, value) in enumerate(items)
                ]
                sent.extend(await self.bot.send_media_group(user_id, album))
            elif items:
                kind, value = items[0]
                sender = self.bot.send_video if kind == "video" else self.bot.send_photo
                sent.append(await sender(user_id, value))
            text = f"👆 Так пост виглядатиме в «{channel}»." if items and fits else body
            sent.append(
                await self.bot.send_message(user_id, text, parse_mode="HTML", reply_markup=keyboard, link_preview_options=NO_PREVIEW)
            )
        self._previews[post_id] = (user_id, [message.message_id for message in sent])
        await self._track(user_id, sent)

    async def close_preview(self, post_id: int) -> None:
        chat_id, message_ids = self._previews.pop(int(post_id), (0, []))
        for message_id in message_ids:
            with suppress(TelegramError):
                await self.bot.delete_message(chat_id, message_id)

    async def replace_media(self, user_id: int, post_id: int, replacements: dict[int, bytes]) -> dict[int, str]:
        """Swap media items (position -> new bytes) in the card and return their new file ids."""
        post = await self.posts.get(user_id, post_id)
        card = await self.posts.card(post_id)
        media = await self.posts.media(post_id)
        if not post or not media:
            return {}
        text, keyboard = await self.render(user_id, post)
        result: dict[int, str] = {}
        if len(media) == 1:
            # Telegram media groups need at least two items, so a single photo has its own path.
            item = media[0]
            data = replacements.get(item["position"])
            if data is None:
                return {}
            message = await self._replace_single(user_id, post_id, card, item["media_type"], data, text, keyboard)
            return {item["position"]: sent_file_id(message, item["media_type"])}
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

    async def _replace_single(
        self, user_id: int, post_id: int, card: dict | None, kind: str, data: bytes, text: str, keyboard: InlineKeyboardMarkup
    ) -> Message:
        is_media_card = bool(card) and card["kind"] == "media"
        media_ids = (card or {}).get("media_message_ids") or []
        message_id = card["message_id"] if is_media_card else (media_ids[0] if media_ids else None)
        if card and message_id:
            try:
                edited = await self.bot.edit_message_media(
                    input_media(kind, data, caption=truncate_html_caption(text) if is_media_card else None),
                    chat_id=card["chat_id"],
                    message_id=message_id,
                    reply_markup=keyboard if is_media_card else None,
                )
                if not isinstance(edited, bool):
                    return edited
            except BadRequest as exc:
                log.info("Photo of post %s cannot be replaced in place (%s); uploading it again", post_id, exc)
        sender = self.bot.send_video if kind == "video" else self.bot.send_photo
        message = await sender(user_id, file_value(kind, data))
        if card and not is_media_card:
            await self.posts.set_card(post_id, card["chat_id"], card["message_id"], kind="text", media_message_ids=[message.message_id])
        await self._track(user_id, [message])
        return message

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
