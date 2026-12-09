"""AI image editing (clean third-party overlays) and generation for posts without media."""

from __future__ import annotations

import base64
import binascii
import logging
from io import BytesIO

from app.core.config import Settings
from app.core.text import plain
from app.db import FeedbackRepo, WorkspaceRepo
from app.services import imaging
from app.services.ai.client import OpenAIRouter
from app.services.ai.compositions import composition_for

log = logging.getLogger(__name__)

_EDIT_PROMPT = (
    "EDIT THIS EXACT SOURCE IMAGE; DO NOT CREATE A NEW SCENE. "
    "Remove ONLY clear third-party advertising or foreign media branding that is not part of the news information: "
    "media/channel watermarks, PRESENTED BY blocks, publisher marks, bookmaker/casino/betting branding, promo/CTA blocks "
    "and unrelated sponsor overlays added on top of the image. "
    "Always remove these brands wherever they are overlaid: SPECTATOR, LATERAL, BETKING, FAVBET, PARIMATCH, VBET, GGBET, "
    "PIN-UP, COSMOLOT, SLOTS CITY and any other casino or bookmaker. "
    "PRESERVE editorial graphics and event information exactly: team logos and crests, scores, fixtures/results, match-status "
    "text, competition logos, dates, times, names and statistics that belong to the graphic. "
    "Preserve genuine details photographed on clothing and equipment (crests, jersey sponsors, numbers, manufacturer logos). "
    "If an overlay could reasonably be information rather than advertising, KEEP IT. "
    "Reconstruct only the small areas hidden behind removed branding so they match the surrounding original background. "
    "Preserve the same real people, faces, expressions, bodies, poses, clothing, crop, camera angle, background, colors, "
    "lighting, shadows and photographic texture. Do not redesign, restyle, recolor, relight, beautify or add new text or logos."
)
_GENERATE_PROMPT = (
    "Create a premium PHOTOREALISTIC editorial news IMAGE, not a poster and not a text card. "
    "The image must communicate the news visually through people, place, objects and atmosphere. "
    "Natural colors, realistic skin, anatomy, clothing, lighting and photographic texture. "
    "Keep the main subject inside the canvas: never cut off heads, faces or hands. "
    "ABSOLUTELY NO TEXT: no headline, caption, quote, names, scores, dates, letters, numbers, pseudo-letters or typography. "
    "No media logos, bookmaker/casino logos, watermarks, sponsor blocks or fake badges. "
    "A small logo is added later by code: keep the upper-left area visually calm. "
    "No text panels, banners, lower-thirds or boxes; one harmonious photographic composition."
)


class ImageGenerationError(RuntimeError):
    pass


class AIImages:
    def __init__(self, settings: Settings, router: OpenAIRouter, workspace: WorkspaceRepo, feedback: FeedbackRepo) -> None:
        self.settings = settings
        self.router = router
        self.workspace = workspace
        self.feedback = feedback

    def _quality(self) -> dict:
        quality = (self.settings.openai_image_quality or "auto").strip().lower()
        return {} if quality == "auto" else {"quality": quality}

    async def _result_bytes(self, result) -> bytes:
        item = (getattr(result, "data", None) or [None])[0]
        b64 = getattr(item, "b64_json", None) if item else None
        if not b64:
            raise ImageGenerationError("OpenAI returned no image")
        try:
            return base64.b64decode(b64)
        except (binascii.Error, ValueError) as exc:
            raise ImageGenerationError("OpenAI returned a corrupted image") from exc

    async def branding(self, user_id: int) -> tuple[bytes | None, bytes | None]:
        """The workspace logo and photo template, if set."""
        ws = await self.workspace.settings(user_id)
        logo = None
        if ws.brand_logo_b64:
            try:
                logo = base64.b64decode(ws.brand_logo_b64)
            except (binascii.Error, ValueError):
                log.warning("Workspace %s has an invalid stored logo", user_id)
        template = None
        if ws.template_enabled and ws.selected_template_id:
            template = await self.feedback.template_blob(user_id, ws.selected_template_id)
        return logo, template

    async def _owner_rules(self, user_id: int) -> str:
        prompt = (await self.workspace.settings(user_id)).image_prompt.strip()
        return f" Additional owner instructions: {prompt}" if prompt else ""

    async def clean(self, user_id: int, source: bytes, context_html: str) -> bytes:
        """Remove third-party overlays from a source photo, keep everything else, then brand it.

        Another channel's branded card around the photo is cut off first, by code: the edit below keeps
        the crop, so it would leave that card in place.
        """
        normalized = await imaging.normalize(source)
        normalized = await imaging.unframe(normalized) or normalized
        prompt = (
            _EDIT_PROMPT
            + f" News context for identification only, never render it as text: {plain(context_html)[:900]}."
            + await self._owner_rules(user_id)
        )

        async def run(client):
            async def edit(**extra):
                upload = BytesIO(normalized)  # fresh stream per attempt
                upload.name = "source.jpg"
                return await client.images.edit(model=self.router.image_model, image=upload, prompt=prompt, **extra)

            return await self.router.with_optional(edit, "image_edit", input_fidelity="high", output_format="jpeg", **self._quality())

        try:
            result = await self.router.call(user_id, run, kind="image")
            edited = await imaging.match_size(await self._result_bytes(result), normalized)
        except Exception as exc:
            await self.feedback.bump(user_id, "image_errors")
            raise ImageGenerationError(f"Не вдалося обробити фото: {type(exc).__name__}: {str(exc)[:300]}") from exc
        await self.feedback.bump(user_id, "image_edits")
        logo, template = await self.branding(user_id)
        return await imaging.brand(edited, logo, template)

    async def generate(self, user_id: int, context_html: str) -> bytes:
        prompt = (
            _GENERATE_PROMPT
            + f" Composition: {composition_for(context_html)}. News context for scene selection only: {plain(context_html)[:900]}."
            + await self._owner_rules(user_id)
        )

        async def run(client):
            async def generate(**extra):
                return await client.images.generate(model=self.router.image_model, prompt=prompt, size="1536x1024", **extra)

            return await self.router.with_optional(generate, "image_generate", output_format="jpeg", **self._quality())

        try:
            result = await self.router.call(user_id, run, kind="image")
            image = await imaging.crop_4_3(await self._result_bytes(result))
        except Exception as exc:
            await self.feedback.bump(user_id, "image_errors")
            raise ImageGenerationError(f"Не вдалося згенерувати зображення: {type(exc).__name__}: {str(exc)[:300]}") from exc
        await self.feedback.bump(user_id, "image_generations")
        logo, template = await self.branding(user_id)
        return await imaging.brand(image, logo, template)
