"""Memes: a famous template from the internet, a caption by the AI, drawn by code on the post's photo."""

import json
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from app.core.config import Settings
from app.services import imaging
from app.services.actions import ActionError, PostActions
from app.services.ai.memes import RECENT_KEY, TEMPLATES_KEY, AIMemes, Meme, MemeError, clean_caption, template_from

OWNER = 1001
MEMES = [
    {"id": "1", "name": "Drake Hotline Bling", "url": "https://i.imgflip.com/a.jpg", "width": 1200, "height": 1200, "box_count": 2},
    {"id": "2", "name": "Two Buttons", "url": "https://i.imgflip.com/b.jpg", "width": 600, "height": 908, "box_count": 3},
    {"id": "3", "name": "Disaster Girl", "url": "https://i.imgflip.com/c.jpg", "width": 500, "height": 375, "box_count": 2},
    {"id": "4", "name": "Somewhere else", "url": "https://evil.example/d.jpg", "width": 500, "height": 375, "box_count": 2},
]
GOOD = {"suitable": True, "template_id": "3", "caption": "Коли Шахтар знову забиває на 90-й хвилині", "reason": ""}


def picture(width: int = 600, height: int = 400, color: tuple[int, int, int] = (200, 30, 30), kind: str = "JPEG") -> bytes:
    out = BytesIO()
    Image.new("RGBA" if kind == "PNG" else "RGB", (width, height), color).save(out, format=kind)
    return out.getvalue()


def imgflip(*, down: bool = False) -> httpx.AsyncClient:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.imgflip.com":
            return httpx.Response(503) if down else httpx.Response(200, json={"success": True, "data": {"memes": MEMES}})
        if request.url.host == "i.imgflip.com":
            return httpx.Response(200, content=picture(), headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


class Router:
    """The OpenAI router: answers every request with ``answer`` and keeps what it was asked."""

    def __init__(self, answer: dict) -> None:
        self.answer = answer
        self.asked: list[str] = []
        self.responses = self

    async def call(self, user_id, fn, kind="text"):
        return await fn(self)

    async def with_optional(self, call, scope, **optional):
        return await call()

    def reasoning(self) -> dict:
        return {}

    async def create(self, **request):
        self.asked.append(request["input"])
        return SimpleNamespace(output_text=json.dumps(self.answer))


class Images:
    async def branding(self, user_id):
        return None, None


def memes(repos, answer: dict = GOOD, *, down: bool = False) -> tuple[AIMemes, Router]:
    workspace, _, feedback = repos
    router = Router(answer)
    maker = AIMemes(Settings(telegram_bot_token="1:x"), router, workspace, feedback, Images())
    maker._http = imgflip(down=down)
    return maker, router


# ---- templates and captions ------------------------------------------------------------------------------


def test_only_famous_templates_that_read_with_a_caption_above():
    usable = [t.name for t in map(template_from, MEMES) if t]
    assert usable == ["Drake Hotline Bling", "Disaster Girl"], "three labelled parts need text inside; other hosts are not Imgflip"
    assert template_from({"id": "5", "name": "x", "url": "https://i.imgflip.com/e.jpg", "box_count": "many"}) is None


def test_caption_is_plain_ukrainian_text_without_emoji_or_brands():
    assert clean_caption("«Коли Шахтар забив на 90-й 😂 #betking»") == "Коли Шахтар забив на 90-й"
    assert len(clean_caption("дуже " * 60)) <= 140


async def test_meme_has_its_caption_above_the_picture():
    made = Image.open(BytesIO(await imaging.meme(picture(), "Коли тренер каже, що команда грала добре, а рахунок 0:4", None)))
    assert made.format == "JPEG" and made.width == imaging.MEME_WIDTH
    assert made.height > 720, "the picture keeps its proportions and the caption gets its own band"
    red, white = made.getpixel((made.width // 2, made.height - 5)), made.getpixel((5, 5))
    assert red[0] > 150 and red[1] < 80 and min(white) > 240

    logo = picture(64, 64, (0, 90, 255), kind="PNG")
    branded = Image.open(BytesIO(await imaging.meme(picture(), "Підпис", logo)))
    assert branded.width == imaging.MEME_WIDTH


# ---- the AI picks the meme ----------------------------------------------------------------------------------


async def test_ai_picks_a_famous_meme_and_the_next_one_is_another(repos):
    maker, router = memes(repos)
    meme = await maker.make(OWNER, "<b>⚽ Шахтар переміг на 90-й хвилині</b>")
    assert meme.template == "Disaster Girl" and meme.caption == GOOD["caption"] and meme.image[:2] == b"\xff\xd8"
    asked = router.asked[0]
    assert "Шахтар переміг" in asked and "3 — Disaster Girl" in asked and "1 — Drake Hotline Bling" in asked
    assert "Two Buttons" not in asked and "Somewhere else" not in asked
    workspace = repos[0]
    assert json.loads(await workspace.get_global(RECENT_KEY)) == ["3"]

    with pytest.raises(MemeError, match="не підібрав"):  # the same picture is not offered twice in a row
        await maker.make(OWNER, "<b>Ще одна новина</b>")
    assert "Disaster Girl" not in router.asked[1]


async def test_no_jokes_about_tragedies(repos):
    maker, _ = memes(repos, {"suitable": False, "template_id": "", "caption": "", "reason": "смерть гравця"})
    with pytest.raises(MemeError, match="не для мему: смерть гравця"):
        await maker.make(OWNER, "<b>Помер гравець</b>")


async def test_memes_work_while_imgflip_is_down(repos):
    maker, _ = memes(repos, down=True)
    with pytest.raises(MemeError, match="Не вдалося знайти меми"):
        await maker.make(OWNER, "<b>Новина</b>")
    await repos[0].set_global(TEMPLATES_KEY, json.dumps(MEMES))
    assert (await maker.make(OWNER, "<b>Новина</b>")).template == "Disaster Girl", "the last list fetched is kept"


# ---- regenerating a post ----------------------------------------------------------------------------------


class Cards:
    def __init__(self) -> None:
        self.replaced: dict[int, bytes] = {}
        self.sent: list = []

    async def replace_media(self, user_id, post_id, replacements):
        self.replaced.update(replacements)
        return {position: f"meme-{position}" for position in replacements}

    async def refresh(self, user_id, post_id, **kwargs):
        pass

    async def send(self, user_id, post, *, uploads=None):
        self.sent.append(uploads)
        return ["meme-new"]


class Editor:
    async def rewrite(self, user_id, source_html, source, *, with_preferences=True):
        return SimpleNamespace(text="<b>🔥 Новий текст</b>\n\nДеталі.", score=77, reason="")


class Memes:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    async def make(self, user_id, news_html):
        if self.error:
            raise self.error
        return Meme(picture(), "Disaster Girl", f"Мем до: {news_html[:20]}")


async def post_with(repos, *kinds: str) -> tuple[PostActions, Cards, int]:
    workspace, posts, feedback = repos
    await workspace.add_target(OWNER, "@main", "Main")
    post_id = await posts.create(OWNER, source="@club", source_message_id=1, original_text="Новина", status="ready")
    await posts.update(OWNER, post_id, rewritten_text="<b>Старий текст</b>")
    await posts.replace_media(post_id, [{"media_type": kind, "original_file_id": f"{kind}-{i}"} for i, kind in enumerate(kinds)])
    cards = Cards()
    publishing = SimpleNamespace(subscribe=lambda callback: None)
    actions = PostActions(Settings(telegram_bot_token="1:x"), posts, workspace, feedback, Editor(), None, publishing, cards, None, Memes())
    return actions, cards, post_id


async def test_regenerating_writes_a_new_text_and_puts_a_meme_on_the_photo(repos):
    actions, cards, post_id = await post_with(repos, "photo", "photo")
    result = await actions.regenerate(OWNER, post_id)
    assert result.meme_error is None and "Новий текст" in result.post["rewritten_text"]
    media = await repos[1].media(post_id)
    assert list(cards.replaced) == [0], "the meme is the cover, the other photo stays"
    assert media[0]["edited_file_id"] == "meme-0" and media[0]["original_file_id"] == "photo-0", "«Оригінал фото» brings it back"
    assert media[1]["edited_file_id"] is None


async def test_a_meme_that_did_not_work_out_keeps_the_new_text(repos):
    actions, _, post_id = await post_with(repos, "photo")
    actions.memes = Memes(MemeError("Ця новина не для мему"))
    result = await actions.regenerate(OWNER, post_id)
    assert result.meme_error == "Ця новина не для мему" and "Новий текст" in result.post["rewritten_text"]

    actions.memes = Memes(RuntimeError("OpenAI is down"))
    assert "Новий мем" in (await actions.regenerate(OWNER, post_id)).meme_error


async def test_a_video_is_never_replaced_by_a_meme(repos):
    actions, cards, post_id = await post_with(repos, "video")
    with pytest.raises(ActionError, match="відео"):
        await actions.make_meme(OWNER, post_id)
    assert not cards.replaced


async def test_a_text_post_gets_the_meme_as_its_picture(repos):
    actions, cards, post_id = await post_with(repos)
    await actions.make_meme(OWNER, post_id)
    assert cards.sent and cards.sent[0][0][0] == "photo"
    assert [m["original_file_id"] for m in await repos[1].media(post_id)] == ["meme-new"]
