"""Meme pictures for posts: a famous meme from the internet with a caption the AI writes for this news.

The popular templates come from Imgflip (the same memes everyone knows). The AI picks the one that
fits the story and writes the caption; the code draws the caption above the picture and puts the
channel's logo on it, so the text is always crisp Ukrainian and nothing of another brand gets in.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass

import httpx

from app.core.config import Settings
from app.core.text import EMOJI_RE, plain
from app.db import FeedbackRepo, WorkspaceRepo
from app.services import imaging
from app.services.ai.client import OpenAIRouter
from app.services.ai.images import AIImages
from app.services.policy import sanitize_source

log = logging.getLogger(__name__)

TEMPLATES_URL = "https://api.imgflip.com/get_memes"
IMAGE_HOST = "https://i.imgflip.com/"
TEMPLATES_KEY = "meme_templates"  # the last list fetched: memes still work while Imgflip is unreachable
RECENT_KEY = "meme_recent"
FRESH = 12 * 3600
RECENT_LIMIT = 12  # the next memes are different pictures
MAX_BOXES = 2  # a template with three or more labelled parts is not funny without text inside each part
MAX_BYTES = 10 * 1024 * 1024
CAPTION_LIMIT = 140

INSTRUCTIONS = """Ти робиш мем до новини українського спортивного Telegram-каналу.
З переліку відомих мем-шаблонів обери ОДИН, який найточніше передає емоцію або ситуацію новини, і напиши до нього підпис.

Підпис стоїть над картинкою, на самій картинці тексту немає. Тому обирай шаблон, зрозумілий без написів на ньому
(реакція, емоція, ситуація), а не такий, де жарт тримається на підписах окремих частин картинки.

ПІДПИС: українською, 4–16 слів, до 110 символів, смішний і влучний, про саме цю новину: імена, клуби, цифри з новини.
Добрі форми: «Коли …», «<Клуб> після …», «Я, коли …», «Вболівальники <клубу> після …». Без emoji, хештегів, посилань,
без лапок навколо всього підпису. Ніяких букмекерів, казино, ставок і назв інших медіа. Не вигадуй фактів.

Не жартуй з трагедій: смерть, важка травма, хвороба, війна, насильство. Тоді suitable=false і в reason коротко чому."""

_SCHEMA = {
    "type": "object",
    "properties": {
        "suitable": {"type": "boolean"},
        "template_id": {"type": "string"},
        "caption": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["suitable", "template_id", "caption", "reason"],
    "additionalProperties": False,
}
_FORMAT = {"format": {"type": "json_schema", "name": "meme", "schema": _SCHEMA, "strict": True}}
_QUOTES = "\"'«»„“”"


class MemeError(RuntimeError):
    """Why no meme was made; safe to show."""


@dataclass(frozen=True)
class Template:
    id: str
    name: str
    url: str
    boxes: int


@dataclass
class Meme:
    image: bytes
    template: str
    caption: str


def template_from(item: object) -> Template | None:
    """A template from Imgflip's list, or ``None`` when it is not one we can use."""
    if not isinstance(item, dict):
        return None
    url = str(item.get("url") or "")
    try:
        boxes = int(item.get("box_count") or 0)
    except (TypeError, ValueError):
        return None
    if not url.startswith(IMAGE_HOST) or not item.get("id") or not item.get("name") or boxes > MAX_BOXES:
        return None
    return Template(str(item["id"]), str(item["name"])[:80], url, boxes)


def clean_caption(text: str) -> str:
    caption = EMOJI_RE.sub("", plain(sanitize_source(text or "")))
    caption = re.sub(r"\s+", " ", caption).strip().strip(_QUOTES).strip()
    return caption[:CAPTION_LIMIT].rstrip(" ,;:-–—")


class AIMemes:
    def __init__(
        self, settings: Settings, router: OpenAIRouter, workspace: WorkspaceRepo, feedback: FeedbackRepo, images: AIImages
    ) -> None:
        self.settings = settings
        self.router = router
        self.workspace = workspace
        self.feedback = feedback
        self.images = images
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(25, connect=10), follow_redirects=True)
        self._templates: list[Template] = []
        self._loaded_at = 0.0

    async def close(self) -> None:
        await self._http.aclose()

    async def templates(self) -> list[Template]:
        """The memes everyone knows: Imgflip's popular list, refreshed twice a day."""
        if self._templates and time.monotonic() - self._loaded_at < FRESH:
            return self._templates
        try:
            response = await self._http.get(TEMPLATES_URL)
            response.raise_for_status()
            items = response.json()["data"]["memes"]
            fresh = [t for t in map(template_from, items) if t]
            if fresh:
                await self.workspace.set_global(TEMPLATES_KEY, json.dumps(items, ensure_ascii=False))
                self._templates, self._loaded_at = fresh, time.monotonic()
                return fresh
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            log.warning("Imgflip memes are unreachable; using the last list", exc_info=True)
        try:
            saved = json.loads(await self.workspace.get_global(TEMPLATES_KEY, "[]") or "[]")
        except ValueError:
            saved = []
        return self._templates or [t for t in map(template_from, saved if isinstance(saved, list) else []) if t]

    async def _recent(self) -> list[str]:
        try:
            value = json.loads(await self.workspace.get_global(RECENT_KEY, "[]") or "[]")
        except ValueError:
            return []
        return [str(v) for v in value] if isinstance(value, list) else []

    async def _remember(self, template_id: str) -> None:
        recent = [template_id, *[v for v in await self._recent() if v != template_id]][:RECENT_LIMIT]
        await self.workspace.set_global(RECENT_KEY, json.dumps(recent))

    async def _choose(self, user_id: int, news_html: str, offer: list[Template]) -> tuple[Template, str]:
        catalogue = "\n".join(f"{t.id} — {t.name}" for t in offer)
        body = f"Новина:\n{plain(news_html)[:1500]}\n\nШаблони (id — назва):\n{catalogue}"

        async def run(client):
            async def create(**extra):
                return await client.responses.create(
                    model=self.settings.openai_model, instructions=INSTRUCTIONS, input=body, text=_FORMAT, **extra
                )

            return await self.router.with_optional(create, "text", prompt_cache_key="meme-v1", **self.router.reasoning())

        response = await self.router.call(user_id, run)
        data = json.loads(response.output_text or "{}")
        if not data.get("suitable"):
            reason = str(data.get("reason") or "").strip()
            raise MemeError("Ця новина не для мему" + (f": {reason[:200]}" if reason else ""))
        chosen = next((t for t in offer if t.id == str(data.get("template_id") or "").strip()), None)
        caption = clean_caption(str(data.get("caption") or ""))
        if chosen is None or len(caption) < 8:
            raise MemeError("AI не підібрав мем, спробуй ще раз")
        return chosen, caption

    async def _picture(self, template: Template) -> bytes:
        try:
            response = await self._http.get(template.url)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise MemeError("Не вдалося завантажити картинку мему, спробуй ще раз") from exc
        if not response.headers.get("content-type", "").startswith("image/") or not 0 < len(response.content) <= MAX_BYTES:
            raise MemeError("Картинка мему пошкоджена, спробуй ще раз")
        return response.content

    async def make(self, user_id: int, news_html: str) -> Meme:
        templates = await self.templates()
        if not templates:
            raise MemeError("Не вдалося знайти меми в інтернеті, спробуй пізніше")
        recent = set(await self._recent())
        offer = [t for t in templates if t.id not in recent] or templates
        try:
            template, caption = await self._choose(user_id, news_html, offer)
        except MemeError:
            raise
        except Exception:
            await self.feedback.bump(user_id, "text_errors")
            raise
        picture = await self._picture(template)
        logo, _ = await self.images.branding(user_id)  # a frame is cut for photos: on a meme it would crop the caption
        image = await imaging.meme(picture, caption, logo)
        await self._remember(template.id)
        await self.feedback.bump(user_id, "meme_generations")
        log.info("Meme for user=%s: %s", user_id, template.name)
        return Meme(image, template.name, caption)
