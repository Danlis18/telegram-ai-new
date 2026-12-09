"""Post operations shared by the bot, the Mini App API and automation.

Every user-facing surface calls these methods, so behaviour (validation, learning
from edits, card updates, notifications) is identical everywhere.
"""

from __future__ import annotations

import html
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime

from app.bot.cards import CardService
from app.core.config import Settings
from app.core.text import plain
from app.db import FeedbackRepo, PostsRepo, WorkspaceRepo
from app.db.feedback import REJECTION_REASONS
from app.db.posts import FAILED, READY, RECEIVED, REJECTED, SCHEDULED, SKIPPED
from app.services import imaging
from app.services.ai.editor import AIEditor, normalize_post_html
from app.services.ai.images import AIImages
from app.services.ai.memes import AIMemes, MemeError
from app.services.publishing.service import PublishingService, PublishOutcome
from app.services.telegram_media import TelegramMedia

log = logging.getLogger(__name__)
EDITABLE = (READY, SCHEDULED, FAILED)


class ActionError(ValueError):
    """User-facing validation error (message is safe to show)."""


@dataclass
class Regenerated:
    post: dict
    meme_error: str | None = None  # the text is new even when the meme did not work out


@dataclass
class PhotoEditResult:
    edited: int = 0
    total: int = 0
    failures: list[str] = field(default_factory=list)


class PostActions:
    def __init__(
        self,
        settings: Settings,
        posts: PostsRepo,
        workspace: WorkspaceRepo,
        feedback: FeedbackRepo,
        editor: AIEditor,
        images: AIImages,
        publishing: PublishingService,
        cards: CardService,
        media: TelegramMedia,
        memes: AIMemes | None = None,
    ) -> None:
        self.settings = settings
        self.posts = posts
        self.workspace = workspace
        self.feedback = feedback
        self.editor = editor
        self.images = images
        self.publishing = publishing
        self.cards = cards
        self.media = media
        self.memes = memes
        # Set by the curator: a rejected post frees its slot for the next news.
        self.after_reject: Callable[[int], None] = lambda user_id: None
        publishing.subscribe(self._on_published)

    async def _post(self, user_id: int, post_id: int, statuses: tuple[str, ...] | None = None) -> dict:
        post = await self.posts.get(user_id, post_id)
        if not post:
            raise ActionError("Пост не знайдено")
        if statuses and post["status"] not in statuses:
            raise ActionError("Цю дію не можна виконати для поста в поточному статусі")
        return post

    # ---- new ready post ------------------------------------------------------------------------
    async def deliver_ready(self, user_id: int, post_id: int, candidate, *, publish: bool = False) -> None:
        """Upload media with the moderation card, then run the workspace's automation.

        ``publish`` queues the post even when the workspace publishes by hand (the autopilot).
        """
        post = {**await self._post(user_id, post_id), "status": READY}
        uploads: list[tuple[str, bytes]] = []
        source_ids: list[int] = []
        if candidate.media:
            for item in candidate.media[:10]:
                uploads.append((item.kind, await item.data()))
                source_ids.append(item.source_message_id)
        elif candidate.creative is not None:
            uploads.append(("photo", await candidate.creative(user_id, post.get("rewritten_text") or "")))
            source_ids.append(candidate.message_id)

        file_ids = await self.cards.send(user_id, post, uploads=uploads or None)
        if len(file_ids) != len(uploads):
            raise RuntimeError(f"Telegram saved {len(file_ids)} of {len(uploads)} media files")
        if file_ids:
            await self.posts.replace_media(
                post_id,
                [
                    {"source_message_id": sid, "media_type": kind, "original_file_id": fid}
                    for (kind, _), sid, fid in zip(uploads, source_ids, file_ids, strict=False)
                ],
            )

        # Publishable only now, when the media is stored: until this moment neither a button,
        # nor the queue, nor the Mini App can publish the post without its photos.
        await self.posts.transition(user_id, post_id, (RECEIVED,), READY)
        photos = candidate.creative is None and any(kind == "photo" for kind, _ in uploads)
        await self._automate(user_id, post_id, photos=photos, publish=publish)

    async def promote(self, user_id: int, post_id: int, *, publish: bool = False) -> None:
        """The card and its media are already in the chat (an approved offer): it becomes a post card."""
        await self.posts.transition(user_id, post_id, (RECEIVED,), READY)
        await self.cards.refresh(user_id, post_id)
        photos = any(m["media_type"] == "photo" for m in await self.posts.media(post_id))
        await self._automate(user_id, post_id, photos=photos, publish=publish)

    async def hold(self, user_id: int, post_id: int) -> None:
        """Ready without the media it should have had: it waits for the person, whatever the automation says."""
        await self.posts.transition(user_id, post_id, (RECEIVED,), READY)
        if await self.posts.card(post_id):
            await self.cards.refresh(user_id, post_id)
        else:
            await self.cards.send(user_id, await self._post(user_id, post_id))

    async def _automate(self, user_id: int, post_id: int, *, photos: bool, publish: bool) -> None:
        try:
            ws = await self.workspace.settings(user_id)
            photo_failed = False
            if ws.photo_auto and photos:
                result = await self.clean_photos(user_id, post_id)  # the AI cleaning also crops and brands
                photo_failed = bool(result.failures) and not result.edited
            if photos:  # also when the AI cleaning failed: the person sees the post as it would go out
                try:
                    await self.finish_photos(user_id, post_id)
                except Exception:
                    # Not ours yet (a foreign card, no logo): it is not published by itself, it waits for the person.
                    log.warning("Photos of post=%s were not finished", post_id, exc_info=True)
                    photo_failed = True
            if (ws.publish_auto or publish) and not photo_failed:
                await self.enqueue(user_id, post_id)
        except Exception:
            # The post is delivered and can be published by hand, so its status must not change.
            log.exception("Automation failed post=%s user=%s", post_id, user_id)

    # ---- text -----------------------------------------------------------------------------------
    async def edit_text(self, user_id: int, post_id: int, new_html: str) -> dict:
        post = await self._post(user_id, post_id, EDITABLE)
        corrected = normalize_post_html(new_html)
        if len(plain(corrected)) < 12:
            raise ActionError("Текст занадто короткий")
        await self.feedback.add_correction(user_id, post_id, post.get("original_text") or "", post.get("rewritten_text") or "", corrected)
        await self.posts.update(user_id, post_id, rewritten_text=corrected)
        await self.cards.refresh(user_id, post_id)
        return await self._post(user_id, post_id)

    async def regenerate(self, user_id: int, post_id: int) -> Regenerated:
        """A new text, then a meme for it in place of the photo."""
        post = await self._post(user_id, post_id, EDITABLE)
        result = await self.editor.rewrite(user_id, post.get("original_text") or "", post.get("source") or "", with_preferences=False)
        if not result.text:
            raise ActionError(result.reason or "AI не підготував текст")
        await self.posts.update(user_id, post_id, rewritten_text=result.text, score=result.score)
        await self.cards.refresh(user_id, post_id)
        try:
            return Regenerated(await self.make_meme(user_id, post_id))
        except ActionError as exc:
            return Regenerated(await self._post(user_id, post_id), str(exc))
        except Exception:
            log.exception("Meme for post=%s failed", post_id)
            return Regenerated(await self._post(user_id, post_id), "не вдалося, спробуй «🎭 Новий мем»")

    async def make_meme(self, user_id: int, post_id: int) -> dict:
        """Put a famous meme with a caption about this news on the post, as its first photo.

        The original photo stays stored: «Оригінал фото» brings it back.
        """
        post = await self._post(user_id, post_id, EDITABLE)
        if self.memes is None:
            raise ActionError("Меми не налаштовано")
        media = await self.posts.media(post_id)
        photos = [m for m in media if m["media_type"] == "photo"]
        if media and not photos:
            raise ActionError("У пості відео: мем ставлю лише замість фото")
        try:
            meme = await self.memes.make(user_id, post.get("rewritten_text") or "")
        except MemeError as exc:
            raise ActionError(str(exc)) from exc
        if photos:
            cover = photos[0]
            new_ids = await self.cards.replace_media(user_id, post_id, {cover["position"]: meme.image})
            if cover["position"] not in new_ids:
                raise ActionError("Telegram не прийняв мем, спробуй ще раз")
            await self.posts.set_media_edit(cover["id"], new_ids[cover["position"]])
            await self.cards.refresh(user_id, post_id)
        else:  # a text post gets its first picture: the card is sent again with it
            file_ids = await self.cards.send(user_id, post, uploads=[("photo", meme.image)])
            if not file_ids:
                raise ActionError("Telegram не прийняв мем, спробуй ще раз")
            await self.posts.replace_media(post_id, [{"media_type": "photo", "original_file_id": file_ids[0]}])
            await self.cards.refresh(user_id, post_id)
        return await self._post(user_id, post_id)

    # ---- photos ------------------------------------------------------------------------------------
    async def clean_photos(
        self, user_id: int, post_id: int, progress: Callable[[int, int], Awaitable[None]] | None = None
    ) -> PhotoEditResult:
        post = await self._post(user_id, post_id, EDITABLE)
        if str(post.get("source") or "").startswith("web:"):
            raise ActionError("Картинку для новини з сайту створив AI, чистити в ній нічого")
        photos = [m for m in await self.posts.media(post_id) if m["media_type"] == "photo"]
        result = PhotoEditResult(total=len(photos))
        if not photos:
            raise ActionError("У пості немає фото")
        replacements: dict[int, bytes] = {}
        for index, item in enumerate(photos, 1):
            if progress:
                await progress(index, len(photos))
            try:
                source = await self.media.download(item["original_file_id"])
                replacements[item["position"]] = await self.images.clean(user_id, source, post.get("rewritten_text") or "")
            except Exception as exc:
                result.failures.append(f"Фото {index}: {str(exc)[:200]}")
                await self.posts.set_media_edit(item["id"], None, str(exc)[:500])
        if replacements:
            new_ids = await self.cards.replace_media(user_id, post_id, replacements)
            for item in photos:
                if item["position"] in new_ids:
                    await self.posts.set_media_edit(item["id"], new_ids[item["position"]])
                    result.edited += 1
            await self.cards.refresh(user_id, post_id)
        return result

    async def finish_photos(self, user_id: int, post_id: int) -> int:
        """Make the photos ours, by code and for free: cut off another channel's branded card around
        the photo (its logo, a bookmaker banner, a label), then put on the workspace logo and template.
        Photos the AI already cleaned are left as they are.

        Returns how many photos changed.
        """
        post = await self._post(user_id, post_id)
        if self.media is None or str(post.get("source") or "").startswith("web:"):
            return 0  # the generated picture is made and branded in one go
        logo, template = await self.images.branding(user_id) if self.images else (None, None)
        photos = [m for m in await self.posts.media(post_id) if m["media_type"] == "photo" and not m.get("edited_file_id")]
        replacements: dict[int, bytes] = {}
        for item in photos:
            source = await self.media.download(item["original_file_id"])
            unframed = await imaging.unframe(source)
            if unframed is not None or logo or template:
                replacements[item["position"]] = await imaging.brand(unframed or source, logo, template)
        if not replacements:
            return 0
        new_ids = await self.cards.replace_media(user_id, post_id, replacements)
        for item in photos:
            if item["position"] in new_ids:
                await self.posts.set_media_edit(item["id"], new_ids[item["position"]])
        await self.cards.refresh(user_id, post_id)
        return len(new_ids)

    async def restore_photos(self, user_id: int, post_id: int) -> None:
        await self._post(user_id, post_id, EDITABLE)
        media = await self.posts.media(post_id)
        await self.posts.restore_media(post_id)
        edited = {m["position"]: await self.media.download(m["original_file_id"]) for m in media if m.get("edited_file_id")}
        if edited:
            await self.cards.replace_media(user_id, post_id, edited)
        await self.cards.refresh(user_id, post_id)

    # ---- routing / moderation ---------------------------------------------------------------------
    async def set_target(self, user_id: int, post_id: int, target_id: int) -> None:
        await self._post(user_id, post_id, EDITABLE)
        if not await self.workspace.get_target(user_id, target_id):
            raise ActionError("Канал не знайдено")
        await self.posts.update(user_id, post_id, target_id=int(target_id))
        await self.cards.refresh(user_id, post_id)

    async def reject(self, user_id: int, post_id: int, reason_code: str = "skip", custom: str = "") -> None:
        post = await self._post(user_id, post_id, EDITABLE)
        status = SKIPPED if reason_code == "skip" and not custom else REJECTED
        if not await self.posts.transition(user_id, post_id, EDITABLE, status, scheduled_at=None):
            raise ActionError("Пост уже публікується або опублікований")
        if reason_code != "skip" or custom:
            reason = custom.strip() or REJECTION_REASONS.get(reason_code, reason_code)
            await self.feedback.add_rejection(user_id, post, reason)
        self.after_reject(user_id)
        self.publishing.schedule_changed.set()
        await self.cards.refresh(user_id, post_id)

    # ---- publication ---------------------------------------------------------------------------------
    async def publish(self, user_id: int, post_id: int) -> PublishOutcome:
        return await self.publishing.publish(user_id, post_id)

    async def enqueue(self, user_id: int, post_id: int, *, allow_now: bool = True) -> PublishOutcome | datetime:
        result = await self.publishing.enqueue(user_id, post_id, allow_now=allow_now)
        if isinstance(result, datetime):
            await self.cards.refresh(user_id, post_id)
        return result

    async def schedule(self, user_id: int, post_id: int, when: datetime) -> datetime:
        try:
            result = await self.publishing.schedule(user_id, post_id, when)
        except ValueError as exc:
            raise ActionError(str(exc)) from exc
        await self.cards.refresh(user_id, post_id)
        return result

    async def unschedule(self, user_id: int, post_id: int) -> None:
        await self.publishing.unschedule(user_id, post_id)
        await self.cards.refresh(user_id, post_id)

    async def _on_published(self, user_id: int, post: dict, outcome: PublishOutcome) -> None:
        await self.cards.refresh(user_id, outcome.post_id)
        if not outcome.ok:
            await self.cards.notify(
                user_id,
                f"⚠️ <b>{'Telegram не підтвердив публікацію' if outcome.uncertain else 'Не вдалося опублікувати пост'}</b>\n\n"
                f"{html.escape(outcome.error[:600])}\n\n"
                + (
                    "<i>Перевір канал, перш ніж повторювати: пост міг вийти.</i>"
                    if outcome.uncertain
                    else "<i>Перевір, що бот і Premium-акаунт — адміністратори каналу з правом публікації.</i>"
                ),
            )
