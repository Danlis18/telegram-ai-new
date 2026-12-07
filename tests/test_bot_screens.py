"""Drives the bot the way a person does: presses every button, answers every question.

``Chat`` behaves like a private Telegram chat: it keeps the messages, refuses broken markup and
remembers the keyboard under the input field.
"""

import ast
import io
import itertools
import re
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from telegram import Bot, InlineKeyboardMarkup, ReplyKeyboardMarkup
from telegram.error import BadRequest
from test_bot_ui import assert_telegram_html

from app.bot import keyboards as kb
from app.bot import screens
from app.bot.application import BotApplication
from app.bot.cards import CardService
from app.core.config import Settings
from app.core.health import HealthRegistry
from app.core.text import plain_multiline, utf16_len
from app.core.timeutil import to_db, utc_now
from app.db.feedback import REJECTION_REASONS
from app.services.actions import PostActions
from app.services.ai.client import OpenAIRouter
from app.services.ai.editor import RewriteResult
from app.services.channel_access import Channel
from app.services.curator import Curator
from app.services.overview import OverviewService
from app.services.pipeline import Candidate, MediaItem, Pipeline
from app.services.policy import QuotaPolicy
from app.services.premium_emoji import BLOCKED_KEY, PACKS_KEY, USED_KEY, PremiumEmoji
from app.services.publishing.service import PublishingService

OWNER = 1001


def starts_with_icon(text: str) -> bool:
    return bool(text) and unicodedata.category(text[0]) in {"So", "Sm"} and ord(text[0]) > 0x2000


NASTY = 'A & B <script> "q" <b>'


class Chat:
    """A private chat as the person sees it. Doubles as the ``Bot`` the application talks to."""

    id = 999
    username = "bot"

    def __init__(self):
        self.messages: dict[int, SimpleNamespace] = {}
        self.keyboard: ReplyKeyboardMarkup | None = None
        self.next_id = itertools.count(100)
        self.texts: list[str] = []
        self.history: list[SimpleNamespace] = []  # every keyboard ever shown, also of deleted messages

    def _check(self, text, markup):
        assert utf16_len(plain_multiline(text)) <= 4096  # Telegram counts the visible text
        assert_telegram_html(text)
        self.texts.append(text)
        if isinstance(markup, InlineKeyboardMarkup):
            assert len(markup.inline_keyboard) <= 12, "a screen must fit a phone without scrolling"
            for row in markup.inline_keyboard:
                assert len(row) <= 4
                for button in row:
                    assert len((button.callback_data or "").encode()) <= 64

    def _add(self, text, markup, *, media=False):
        self._check(text, markup)
        message_id = next(self.next_id)
        self.history.append(SimpleNamespace(reply_markup=markup))

        async def edit_text(new, **kwargs):
            return await self.edit_message_text(new, OWNER, message_id)

        message = SimpleNamespace(
            message_id=message_id, text=None if media else text, caption=text if media else None, reply_markup=markup,
            photo=[SimpleNamespace(file_id=f"F{message_id}")] if media else (), video=None, edit_text=edit_text,
        )  # fmt: skip
        if isinstance(markup, ReplyKeyboardMarkup):
            self.keyboard = markup
        self.messages[message_id] = message
        return message

    async def send_message(self, chat_id, text, *, reply_markup=None, **kwargs):
        return self._add(text, reply_markup)

    async def send_photo(self, chat_id, photo, *, caption="", reply_markup=None, **kwargs):
        return self._add(caption or "", reply_markup, media=True)

    async def edit_message_text(self, text, chat_id, message_id, *, reply_markup=None, **kwargs):
        if message_id not in self.messages:
            raise BadRequest("Message to edit not found")
        self._check(text, reply_markup)
        self.history.append(SimpleNamespace(reply_markup=reply_markup))
        self.messages[message_id].text, self.messages[message_id].reply_markup = text, reply_markup
        return self.messages[message_id]

    async def edit_message_caption(self, chat_id, message_id, *, caption, reply_markup=None, **kwargs):
        self._check(caption, reply_markup)
        self.messages[message_id].caption, self.messages[message_id].reply_markup = caption, reply_markup

    async def edit_message_reply_markup(self, chat_id, message_id, *, reply_markup=None):
        self.history.append(SimpleNamespace(reply_markup=reply_markup))
        self.messages[message_id].reply_markup = reply_markup

    async def delete_message(self, chat_id, message_id):
        if self.messages.pop(message_id, None) is None:
            raise BadRequest("Message to delete not found")

    async def send_chat_action(self, *args, **kwargs): ...

    # ---- what the person sees
    @property
    def last(self):
        return self.messages[max(self.messages)]

    def buttons(self, message=None):
        markup = (message or self.last).reply_markup
        rows = markup.inline_keyboard if isinstance(markup, InlineKeyboardMarkup) else ()
        return {b.callback_data: b.text for row in rows for b in row if b.callback_data}

    def picker_labels(self):
        return [b.text for row in self.keyboard.keyboard for b in row] if self.keyboard else []


class Person:
    def __init__(self, app: BotApplication, chat: Chat, user_id: int = OWNER):
        self.app, self.chat, self.user_id = app, chat, user_id
        self.context = SimpleNamespace(user_data={}, args=[])
        self.alerts: list[str] = []

    def _update(self, *, query=None, message=None):
        return SimpleNamespace(
            callback_query=query, effective_user=SimpleNamespace(id=self.user_id), effective_message=message,
            effective_chat=SimpleNamespace(id=self.user_id),
        )  # fmt: skip

    async def press(self, data, message=None):
        """Press a button of a message (the newest one that has it). Returns the alert text, if any."""
        if message is None:
            message = next((m for _, m in sorted(self.chat.messages.items(), reverse=True) if data in self.chat.buttons(m)), None)
            assert message is not None, f"no button {data!r} on the screen"
        shown = []

        async def answer(text=None, show_alert=False):
            shown.append(text)

        await self.app.on_button(self._update(query=SimpleNamespace(data=data, message=message, answer=answer)), self.context)
        assert len(shown) == 1, f"{data}: Telegram expects exactly one answer, got {shown}"
        return shown[0]

    def _message(self, **extra):
        message_id = next(self.chat.next_id)
        message = SimpleNamespace(
            message_id=message_id, text=None, text_html=None, caption=None, photo=(), document=None, chat_shared=None, users_shared=None,
            forward_origin=None, reply_markup=None,
        )  # fmt: skip
        message.__dict__.update(extra)

        async def delete():
            self.chat.messages.pop(message_id)

        async def reply_text(text, *, reply_markup=None, **kwargs):
            return self.chat._add(text, reply_markup)

        message.delete, message.reply_text = delete, reply_text
        self.chat.messages[message_id] = message
        return message

    async def write(self, text, **extra):
        await self.app.on_message(self._update(message=self._message(**{"text": text, "text_html": text, **extra})), self.context)

    async def command(self, handler, *args):
        self.context.args = list(args)
        await handler(self._update(message=self._message(text="/command")), self.context)

    async def forward(self, chat_id, username):
        origin = SimpleNamespace(chat=SimpleNamespace(id=chat_id, username=username))
        await self.app.on_message(self._update(message=self._message(caption="post", photo=(1,), forward_origin=origin)), self.context)

    async def pick(self, **shared):
        await self.app.on_picked(self._update(message=self._message(**shared)), self.context)

    async def send_file(self, data, name="file.png"):
        async def download():
            return bytearray(data)

        async def get_file():
            return SimpleNamespace(download_as_bytearray=download)

        document = SimpleNamespace(file_size=len(data), file_name=name, get_file=get_file)
        await self.app.on_message(self._update(message=self._message(document=document)), self.context)


def png(size=(128, 128), *, transparent=True):
    buffer = io.BytesIO()
    Image.new("RGBA", size, (0, 255, 0, 0 if transparent else 255)).save(buffer, "PNG")
    return buffer.getvalue()


class Sender:
    configured = online = False
    via = "bot"

    def __init__(self):
        self.sent = []

    async def send(self, ref, text, media):
        self.sent.append((ref, text))
        return [1]


class FakeEditor:
    """The AI: counts calls, so tests can prove when tokens were spent."""

    def __init__(self):
        self.result = RewriteResult(True, 88, "<b>Переписано</b> штучним інтелектом", "ok")
        self.calls = 0

    async def rewrite(self, user_id, text, source, **_):
        self.calls += 1
        return self.result


class EmojiTelegram:
    """Telegram's side of Premium emoji packs, for the packs screen."""

    configured = online = True

    def __init__(self):
        self.packs = {
            "sport_icons": SimpleNamespace(id=9, short_name="sport_icons", title="Sport icons", emoji=[("⚽", 91), ("🏆", 92)]),
            "johnbit": SimpleNamespace(id=4, short_name="johnbit", title="johnbit", emoji=[("🔥", 41)]),
        }

    async def emoji_pack(self, ref):
        if ref not in self.packs:
            raise ValueError("STICKERSET_INVALID")
        return self.packs[ref]

    async def search_emoji(self, emoticon):
        return []

    async def emoji_documents(self, ids):
        return []


def build(repos, *, brand="Auto Posting", shared_key=None):
    workspace, posts, feedback = repos
    settings = Settings(_env_file=None, telegram_bot_token="123456:TEST-token", admin_user_id=OWNER, brand_name=brand,
                        openai_api_key=shared_key, miniapp_public_url="https://app.example.com")  # fmt: skip
    chat, sender = Chat(), Sender()
    ai = OpenAIRouter(settings, workspace, feedback, SimpleNamespace(encrypt=lambda v: "enc:" + v, decrypt=lambda v: v[4:]))
    publishing = PublishingService(settings, posts, workspace, sender, Sender())
    cards = CardService(settings, chat, posts, workspace, feedback)
    fetched = []

    async def fetch_media(source, message_ids):
        fetched.append((source, list(message_ids)))

        async def load():
            return png()

        return [MediaItem("photo", message_ids[0], load)]

    async def picture(user_id, text):
        return png()

    reader = SimpleNamespace(online=False, configured=False, source_status=lambda: {"active": 1}, fetch_media=fetch_media, fetched=fetched)
    web = SimpleNamespace(creative_for=lambda ref: picture)
    editor = FakeEditor()
    pipeline = Pipeline(settings, posts, workspace, editor)
    actions = PostActions(settings, posts, workspace, feedback, None, None, publishing, cards, None)
    quotas = QuotaPolicy(posts, settings.tz)
    curator = Curator(settings, posts, workspace, feedback, quotas, pipeline, actions, cards, reader, web, HealthRegistry())
    actions.after_reject = curator.wake

    async def verify(user_id, ref, title=""):
        if ref == "@foreign":
            raise ValueError("Додати можна лише канал, де ти сам адміністратор")
        return Channel(ref, title or "Мій канал")

    services = SimpleNamespace(
        settings=settings, bot=chat, workspace=workspace, posts=posts, feedback=feedback, cards=cards, ai=ai, publishing=publishing,
        actions=actions, quotas=quotas, reader=reader, channel_access=SimpleNamespace(verify=verify), pipeline=pipeline,
        curator=curator, editor=editor, web=web,
        premium=SimpleNamespace(online=False, configured=True), sources_changed=lambda: None, bot_username="",
        premium_emoji=PremiumEmoji(EmojiTelegram(), workspace),
        overview=OverviewService(workspace, posts, ai, reader), sender=sender,
    )  # fmt: skip
    return services


@pytest.fixture
async def world(repos):
    """A workspace with everything in it, and hostile names everywhere."""
    s = build(repos, brand=NASTY, shared_key="sk-shared-key-of-the-platform")
    main = await s.workspace.add_target(OWNER, "@main", NASTY)
    second = await s.workspace.add_target(OWNER, "@second", "Second")
    await s.workspace.update_target(OWNER, main, signature_html='<a href="https://t.me/x?a=1&b=2"><b>Канал</b></a> & co')
    for index in range(20):
        await s.workspace.add_source(OWNER, f"source_{index:02d}")
    await s.workspace.set_global("missing_sources", "source_00")
    for key in ("channel_topic", "text_prompt_custom", "emoji_prompt_custom", "image_prompt_custom"):
        await s.workspace.set_setting(OWNER, key, NASTY)
    await s.workspace.set_setting(OWNER, "web_sources_enabled", True)
    await s.workspace.set_setting(OWNER, "brand_logo_b64", "AAAA")
    await s.workspace.set_setting(OWNER, "openai_api_key_encrypted", "enc:sk-own-key-own-key-own")
    ids = {}
    for index, status in enumerate(("ready", "ready2", "scheduled", "failed", "published", "rejected")):
        ids[status] = await s.posts.create(
            OWNER, source=f"src{index}", source_message_id=index, original_text=f"{index} " + NASTY * 150, status=status.rstrip("2")
        )
        await s.posts.update(OWNER, ids[status], rewritten_text=f"<b>{status}</b> текст & {NASTY}", score=80 - index, last_error=NASTY)
    await s.posts.update(OWNER, ids["scheduled"], scheduled_at="2030-01-01 10:00:00")
    template = await s.feedback.add_template(OWNER, NASTY, b"png")
    await s.workspace.add_user(5, NASTY)
    await s.feedback.add_rejection(OWNER, {"id": 1}, next(iter(REJECTION_REASONS)))
    await s.workspace.set_setting(OWNER, "require_media", False)
    for index in range(3):  # raw news waiting to be offered
        await s.pipeline.collect(Candidate(f"raw{index}", 200 + index, f"{NASTY} сира новина {index} про турнір і фінал " * 4, []), OWNER)
    await s.workspace.set_setting(OWNER, "require_media", True)
    await s.workspace.set_global(PACKS_KEY, '["sport_icons"]')
    await s.workspace.set_global(BLOCKED_KEY, '["memes"]')
    await s.workspace.set_global(USED_KEY, '{"8": {"short": "memes_two", "title": "' + NASTY.replace('"', "") + '", "count": 3}}')
    app = BotApplication(s)
    yield SimpleNamespace(s=s, app=app, me=Person(app, s.bot), chat=s.bot, ids=ids, main=main, second=second, template=template)
    await s.ai.close()


@pytest.fixture
async def empty(repos):
    """A brand-new workspace: the first run."""
    s = build(repos)
    app = BotApplication(s)
    yield SimpleNamespace(s=s, app=app, me=Person(app, s.bot), chat=s.bot)
    await s.ai.close()


# ---- every button ------------------------------------------------------------------------------


async def test_every_reachable_button_works(world, monkeypatch):
    """Walk the whole bot from the menu and from every card, pressing everything that is on the screen."""

    async def regenerate(*args): ...
    async def clean(*args):
        return SimpleNamespace(edited=1, total=2, failures=[NASTY])

    monkeypatch.setattr(world.s.actions, "regenerate", regenerate)
    monkeypatch.setattr(world.s.actions, "clean_photos", clean)
    monkeypatch.setattr(world.s.actions, "restore_photos", regenerate)
    errors = []
    monkeypatch.setattr("app.bot.application.log.exception", lambda *a: errors.append(a))
    # Pressed last, each from its own screen: they remove what other buttons need.
    destructive = {
        "chtxok",
        "chsxok",
        "keyxok",
        "logoxok",
        "tpld",
        "ust",
        "pubok",
        "rjr",
        "uns",
        "qn",
        "sp",
        "spt",
        "spd",
        "cpa",
        "cpn",
        "cprr",
        "peb",
        "pex",
        "peu",
    }
    ready, scheduled, failed = world.ids["ready"], world.ids["scheduled"], world.ids["failed"]
    await world.s.posts.replace_media(ready, [{"media_type": "photo", "original_file_id": "F", "edited_file_id": "E"}])

    queue = [
        "m",
        "help",
        f"p:{ready}",
        f"p:{scheduled}",
        f"p:{failed}",
        f"p:{world.ids['published']}",
        "mn",
        "chta",
        "del",
        "x",
        "webon",
        "q",
        "cnow",
    ]
    seen, removing, unknown = set(queue), [], set()
    while queue:
        data = queue.pop(0)
        if data.split(":")[0] not in world.app.routes:
            unknown.add(data)
            continue
        source = world.chat._add("<b>source</b>", kb.markup([[kb.button("x", data)]]))
        await world.me.press(data, source)
        for message in list(world.chat.messages.values()):
            for found in world.chat.buttons(message):
                name = found.split(":")[0]
                if found not in seen:
                    seen.add(found)
                    (removing if name in destructive else queue).append(found)
    for data in removing:
        await world.me.press(data, world.chat._add("<b>source</b>", kb.markup([[kb.button("x", data)]])))
    labels = {b.text for m in world.chat.history for row in getattr(m.reply_markup, "inline_keyboard", ()) for b in row}
    plain = [
        text
        for text in labels
        if not starts_with_icon(text) and not text.endswith("➡️") and text != "x" and not re.fullmatch(r"\+\d+ (хв|год)|\d+ / \d+", text)
    ]
    noop = {
        b.text
        for m in world.chat.history
        for row in getattr(m.reply_markup, "inline_keyboard", ())
        for b in row
        if b.callback_data == "noop"
    }
    assert set(plain) <= noop, f"every button starts with its icon: {sorted(set(plain) - noop)}"

    assert not unknown, f"buttons without a handler: {unknown}"
    assert not errors, errors
    pressed = {data.split(":")[0] for data in seen}
    assert set(world.app.routes) - pressed <= {"spd"}, "handlers no button leads to"  # spd is offered before 19:00 only


def test_no_two_screens_share_a_button_name(world):
    from app.bot.application import _merge

    with pytest.raises(ValueError):
        _merge({"a": 1}, {"a": 2})


def _words(node):
    """Text a person will see in this label, without the values inserted into it."""
    match node:
        case ast.Constant(value=str(text)):
            yield text
        case ast.JoinedStr(values=parts):
            for part in parts:
                yield from _words(part)
        case ast.FormattedValue(value=inner) if isinstance(inner, ast.IfExp):
            yield from _words(inner)
        case ast.IfExp(body=one, orelse=other):
            yield from _words(one)
            yield from _words(other)


def _labels(path):
    for node in ast.walk(ast.parse(Path(path).read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call) and node.args:
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name in {"button", "main", "danger", "webapp", "stepper", "KeyboardButton"}:
                yield from _words(node.args[0])
            elif name in {"toggle", "choice"} and len(node.args) > 1:
                yield from _words(node.args[1])


def test_labels_are_words_not_commands():
    """The terminal look is decoration: nobody should have to know what ``rm`` or ``gap`` means."""
    labels = [label for path in (kb.__file__, *Path(screens.__file__).parent.glob("*.py")) for label in _labels(path)]
    assert len(labels) > 80
    for label in labels:
        assert not set(re.findall("[A-Za-z]+", label)) - {"AI", "OpenAI", "Telegram", "Emoji"}, f"not a plain word: {label!r}"


# ---- first run ----------------------------------------------------------------------------------


async def test_first_run_leads_from_start_to_the_first_published_post(empty):
    me, chat, s = empty.me, empty.chat, empty.s
    await me.command(empty.app.cmd_start)
    assert me.chat.picker_labels() == [kb.NAV_POSTS, kb.NAV_MENU]
    assert "крок 1 з 4" in chat.last.text and "chta" in chat.buttons()

    await me.press("chta")
    assert "📢 Вибрати канал" in chat.picker_labels()
    await me.pick(chat_shared=SimpleNamespace(request_id=kb.PICK_CHANNEL, chat_id=-100123, username=None))
    assert chat.picker_labels() == [kb.NAV_POSTS, kb.NAV_MENU], "the usual buttons come back"
    assert [t["channel_ref"] for t in await s.workspace.list_targets(OWNER)] == ["-100123"]
    assert "крок 2 з 4" in chat.last.text and "keya" in chat.buttons(), "goes straight to the next step"

    async def valid(key): ...

    s.ai.validate_key = valid
    await me.press("keya")
    await me.write("sk-my-secret-key-my-secret-key")
    assert "крок 3 з 4" in chat.last.text and "webon" in chat.buttons()
    assert not any("sk-my-secret" in (m.text or "") for m in chat.messages.values()), "the key does not stay in the chat"

    await me.press("webon")
    assert (await s.workspace.settings(OWNER)).web_enabled and "крок 4 з 4" in chat.last.text

    post_id = await s.posts.create(OWNER, source="web:bbc", source_message_id=1, original_text="o", status="ready")
    await s.posts.update(OWNER, post_id, rewritten_text="<b>Новина</b> дня", score=90)
    await me.write(kb.NAV_POSTS)
    await me.press(f"pub:{post_id}")
    assert s.sender.sent == [], "publishing needs a confirmation"
    await me.press(f"pubok:{post_id}")
    assert [ref for ref, _ in s.sender.sent] == ["-100123"]
    assert "Опубліковано" in chat.last.text and f"nx:{post_id}" in chat.buttons()
    await me.write(kb.NAV_MENU)
    assert "крок" not in chat.last.text, "the checklist is gone once everything is done"


async def test_telegram_sources_without_a_session_do_not_complete_the_setup(empty):
    await empty.s.workspace.add_source(OWNER, "some_source")
    step = {s.key: s.done for s in (await empty.s.overview.get(OWNER)).steps}
    assert not step["sources"]
    empty.s.reader.configured = True
    assert {s.key: s.done for s in (await empty.s.overview.get(OWNER)).steps}["sources"]


async def test_a_stranger_gets_the_id_and_nothing_else(empty):
    stranger = Person(empty.app, empty.chat, user_id=777)
    await stranger.command(empty.app.cmd_start)
    assert "777" in empty.chat.last.text and empty.chat.buttons() == {}
    assert await stranger.press("m", empty.chat.last) == "Немає доступу"
    await stranger.pick(chat_shared=SimpleNamespace(request_id=kb.PICK_CHANNEL, chat_id=-100, username="x"))
    assert await empty.s.workspace.list_targets(777) == []


# ---- adding channels, sources and people -----------------------------------------------------------


async def test_channel_can_be_added_by_forwarding_a_post(empty):
    await empty.me.command(empty.app.cmd_start, "channel")  # the Mini App opens the bot like this
    await empty.me.forward(-100555, "some")
    assert [t["channel_ref"] for t in await empty.s.workspace.list_targets(OWNER)] == ["-100555"]


async def test_refused_channel_is_explained_and_can_be_retried(empty):
    me, chat = empty.me, empty.chat
    await me.command(empty.app.cmd_channels)
    await me.press("chta")
    await me.write("@foreign")
    assert "лише канал, де ти сам адміністратор" in chat.last.text
    await me.write("@mine")
    assert [t["channel_ref"] for t in await empty.s.workspace.list_targets(OWNER)] == ["@mine"]
    assert not any("ти сам адміністратор" in (m.text or "") for m in chat.messages.values()), "the complaint is cleaned up"


async def test_sources_are_added_by_picker_forward_and_text(world):
    me, s = world.me, world.s
    for step in ("picker", "forward", "text"):
        await me.command(world.app.cmd_channels)
        await me.press("src")
        await me.press("chsa")
        if step == "picker":
            await me.pick(chat_shared=SimpleNamespace(request_id=kb.PICK_SOURCE, chat_id=-1, username="Picked_News"))
        elif step == "forward":
            await me.forward(-2, "forwarded_news")
        else:
            await me.write("@typed_news https://t.me/linked_news bad!")
    names = {row["username"] for row in await s.workspace.list_sources(OWNER)}
    assert {"picked_news", "forwarded_news", "typed_news", "linked_news"} <= names


async def test_private_channel_cannot_be_a_source(world):
    await world.me.command(world.app.cmd_channels)
    await world.me.press("src")
    await world.me.press("chsa")
    await world.me.forward(-3, None)
    assert "лише публічний" in world.chat.last.text


async def test_only_the_owner_adds_people(world):
    await world.me.command(world.app.cmd_settings)
    await world.me.press("us")
    await world.me.press("usa")
    person = SimpleNamespace(user_id=42, first_name="Олена", last_name=None)
    await world.me.pick(users_shared=SimpleNamespace(request_id=kb.PICK_USER, users=[person]))
    assert (await world.s.workspace.get_user(42))["display_name"] == "Олена"

    other = Person(world.app, world.chat, user_id=5)
    await other.pick(
        users_shared=SimpleNamespace(request_id=kb.PICK_USER, users=[SimpleNamespace(user_id=66, first_name="X", last_name="")])
    )
    assert await world.s.workspace.get_user(66) is None
    for data in ("us", "usa", "usv:42", "ust:42"):
        assert "власник" in await other.press(data, world.chat._add("x", None))


# ---- questions ---------------------------------------------------------------------------------------


async def test_any_other_button_cancels_the_question(world):
    """Before: after «Скасувати» the next message was still saved as a rule for AI."""
    me, s = world.me, world.s
    await me.command(world.app.cmd_settings)
    await me.press("ai")
    await me.press("pmt:text")
    await me.press("ai")  # the cancel button leads back to this screen
    await me.write("випадкове повідомлення")
    assert (await s.workspace.settings(OWNER)).text_prompt == NASTY
    assert "не чекав повідомлення" in world.chat.last.text


async def test_answer_is_saved_shown_and_cleaned_up(world):
    me, chat = world.me, world.chat
    await me.command(world.app.cmd_settings)
    before = set(chat.messages)
    await me.press("ai")
    await me.press("pmt:text")
    await me.write("Пиши коротко")
    assert (await world.s.workspace.settings(OWNER)).text_prompt == "Пиши коротко"
    assert set(chat.messages) == before, "no extra messages are left behind"
    assert "✅ Збережено" in chat.last.text and "Пиши коротко" in chat.last.text


async def test_openai_key_question_accepts_one_message_only(world):
    me, chat = world.me, world.chat
    await me.command(world.app.cmd_settings)
    await me.press("key")
    await me.press("keya")
    await me.write("not a key")
    assert "не ключ OpenAI" in chat.last.text
    await me.write("ordinary message")  # must not be taken as a key and deleted
    assert any(m.text == "ordinary message" for m in chat.messages.values())


async def test_there_is_one_menu_message(world):
    me, chat = world.me, world.chat
    for _ in range(3):
        await me.write(kb.NAV_MENU)
    menus = [m for m in chat.messages.values() if "set" in chat.buttons(m)]
    assert len(menus) == 1 and not any(m.text == kb.NAV_MENU for m in chat.messages.values())


async def test_cancel_of_a_picker_restores_the_usual_keyboard(world):
    me, chat = world.me, world.chat
    await me.command(world.app.cmd_start)
    for cancel in ("button", "keyboard"):
        await me.write(kb.NAV_MENU)
        await me.press("ch")
        await me.press("chta")
        assert chat.picker_labels()[-1] == kb.PICK_CANCEL
        if cancel == "button":
            await me.press("ch")
        else:
            await me.write(kb.PICK_CANCEL)
        assert chat.picker_labels() == [kb.NAV_POSTS, kb.NAV_MENU]


async def test_removing_needs_a_second_press(world):
    me, s = world.me, world.s
    source = (await s.workspace.list_sources(OWNER))[0]
    for first, count in (
        (f"chsx:{source['id']}", lambda: s.workspace.count_sources(OWNER)),
        (f"chtx:{world.second}", lambda: _length(s.workspace.list_targets(OWNER))),
        ("keyx", lambda: _length(s.workspace.encrypted_keys())),
    ):
        before = await count()
        await me.press(first, world.chat._add("x", None))
        assert await count() == before, f"{first} removed something at once"


async def _length(awaitable):
    return len(await awaitable)


async def test_image_answers(world):
    me, s = world.me, world.s
    await me.command(world.app.cmd_settings)
    await me.press("pho")
    await me.press("logo")
    await me.write("це не картинка")
    assert "файлом PNG" in world.chat.last.text
    await me.send_file(png((32, 32)))
    assert "замалий" in world.chat.last.text
    await me.send_file(b"broken")
    assert world.chat.last.text.startswith("⚠️")
    await me.send_file(png())
    assert (await s.workspace.settings(OWNER)).brand_logo_b64 not in ("", "AAAA")
    await me.press("tpl")
    await me.press("tplu")
    await me.send_file(png(transparent=False))
    assert "прозорої області" in world.chat.last.text
    await me.send_file(png(), "Рамка.png")
    ws = await s.workspace.settings(OWNER)
    assert ws.template_enabled and ws.selected_template_id != world.template


# ---- reviewing posts ---------------------------------------------------------------------------------


async def test_review_goes_through_all_posts_and_keeps_one_card_each(world):
    me, chat, ids = world.me, world.chat, world.ids
    await me.write(kb.NAV_POSTS)
    assert "<b>ready</b>" in chat.last.text
    await me.press(f"nx:{ids['ready']}")
    assert "<b>ready2</b>" in chat.last.text
    await me.press(f"nx:{ids['ready2']}")
    assert "<b>ready</b>" in chat.last.text, "after the last post the skipped ones come again"
    cards = [m for m in chat.messages.values() if f"pub:{ids['ready']}" in chat.buttons(m)]
    assert len(cards) == 1, "a reopened card moves down instead of leaving a copy"


async def test_decision_offers_the_next_post(world):
    me, chat, ids = world.me, world.chat, world.ids
    await me.write(kb.NAV_POSTS)
    await me.press(f"rj:{ids['ready']}")
    await me.press(f"rjr:{ids['ready']}:skip")
    assert f"nx:{ids['ready']}" in chat.buttons()
    await me.press(f"nx:{ids['ready']}")
    assert "<b>ready2</b>" in chat.last.text
    await me.press(f"sch:{ids['ready2']}")
    await me.press(f"sp:{ids['ready2']}:30")
    await me.write(kb.NAV_POSTS)
    assert "Готових постів немає" in chat.last.text and "cnow" in chat.buttons()


async def test_queue_button_never_publishes_by_surprise(world):
    """Before: with an empty queue «У чергу» published the post at once, without asking."""
    me, chat, s = world.me, world.chat, world.s
    await s.posts.update(OWNER, world.ids["scheduled"], status="skipped", scheduled_at=None)
    await me.write(kb.NAV_POSTS)
    alert = await me.press(f"qn:{world.ids['ready']}")
    assert "вийде одразу" in alert and s.sender.sent == []
    assert f"pubok:{world.ids['ready']}" in chat.buttons(), "it asks for a confirmation instead"


async def test_queue_button_plans_when_the_queue_is_busy(world):
    await world.s.posts.update(OWNER, world.ids["scheduled"], scheduled_at=to_db(utc_now() + timedelta(minutes=5)))
    await world.me.write(kb.NAV_POSTS)
    assert "У черзі на" in await world.me.press(f"qn:{world.ids['ready']}")
    assert (await world.s.posts.get(OWNER, world.ids["ready"]))["status"] == "scheduled"


async def test_text_edit_leaves_only_the_updated_card(world):
    me, chat, ids = world.me, world.chat, world.ids
    await me.write(kb.NAV_POSTS)
    before = set(chat.messages)
    await me.press(f"ed:{ids['ready']}")
    await me.write("<b>Виправлений</b> текст поста")
    assert set(chat.messages) == before
    assert "Виправлений" in chat.last.text
    await me.press(f"sm:{ids['ready']}", chat._add("x", None))
    await me.write("колись")
    assert "Не розпізнав час" in chat.last.text
    await me.write("01.01.2031 10:30")
    assert (await world.s.posts.get(OWNER, ids["ready"]))["scheduled_at"] == "2031-01-01 08:30:00"


async def test_message_after_an_edit_in_the_mini_app_does_not_overwrite_the_post(world):
    me, chat, ids = world.me, world.chat, world.ids
    await me.write(kb.NAV_POSTS)
    await me.press(f"ed:{ids['ready']}")
    await world.s.actions.edit_text(OWNER, ids["ready"], "<b>Збережено в застосунку</b>")
    await me.write("просто повідомлення, а не новий текст")
    assert (await world.s.posts.get(OWNER, ids["ready"]))["rewritten_text"] == "<b>Збережено в застосунку</b>"
    assert "вже змінено в застосунку" in chat.last.text
    await me.write("ще одне")
    assert (await world.s.posts.get(OWNER, ids["ready"]))["rewritten_text"] == "<b>Збережено в застосунку</b>"


async def test_picture_is_not_a_text_edit(world):
    await world.me.write(kb.NAV_POSTS)
    await world.me.press(f"ed:{world.ids['ready']}")
    await world.me.send_file(png())
    assert "новий текст" in world.chat.last.text
    assert "<b>ready</b>" in (await world.s.posts.get(OWNER, world.ids["ready"]))["rewritten_text"]


async def test_published_post_cannot_be_published_again_from_an_old_card(world):
    old = world.chat._add("<b>old card</b>", None)
    alert = await world.me.press(f"pubok:{world.ids['published']}", old)
    assert "уже опубліковано" in alert and world.s.sender.sent == []


async def test_foreign_post_is_not_available(world):
    other = Person(world.app, world.chat, user_id=5)
    for action in ("p", "pub", "pubok", "pvx", "ed", "or", "mo", "sch", "rjc", "tg"):
        assert await other.press(f"{action}:{world.ids['ready']}", world.chat._add("x", None)) == "Пост не знайдено", action


async def test_broken_button_data_is_explained(world):
    for data in ("p", "p:abc", "sp:1", "rjr:1", "cht:", "qte:night", "qtp:wild", "pmt:evil", "tgl", "unknown:1"):
        text = await world.me.press(data, world.chat._add("x", None))
        assert text and "помилка" not in text.lower(), (data, text)


async def test_posting_rhythm_presets(world):
    from app.db.workspace import matching_preset

    ws = await world.s.workspace.settings(OWNER)
    assert matching_preset(ws.quotas, ws.delays) == "normal", "the defaults are a preset too"
    await world.me.command(world.app.cmd_settings)
    await world.me.press("qt")
    await world.me.press("qtp:active")
    ws = await world.s.workspace.settings(OWNER)
    assert ws.quotas == {"morning": 3, "day": 4, "evening": 5} and set(ws.delays.values()) == {30}
    await world.me.press("qte:day")
    await world.me.press("qtd:day:1")
    ws = await world.s.workspace.settings(OWNER)
    assert ws.quotas["day"] == 5 and matching_preset(ws.quotas, ws.delays) is None


async def test_today_button_plans_for_this_evening(world, monkeypatch):
    noon = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    for module in ("app.bot.screens.posts", "app.services.publishing.service"):
        monkeypatch.setattr(f"{module}.utc_now", lambda: noon)
    await world.me.write(kb.NAV_POSTS)
    await world.me.press(f"sch:{world.ids['ready']}")
    assert "01.12 о 19:00" in await world.me.press(f"spd:{world.ids['ready']}:19")


def test_bot_application_can_be_built(world):
    world.s.bot = Bot("123456:TEST-token")
    built = world.app.build()
    assert sum(len(handlers) for handlers in built.handlers.values()) == 11


def test_group_messages_are_ignored(world):
    """The bot may be an admin of a group it publishes into: people there do not talk to it."""
    from telegram import Chat as TgChat
    from telegram import Message, Update, User
    from telegram.ext import CallbackQueryHandler

    world.s.bot = Bot("123456:TEST-token")
    handlers = [h for group in world.app.build().handlers.values() for h in group if not isinstance(h, CallbackQueryHandler)]

    def accepted(chat_type):
        message = Message(1, datetime.now(), TgChat(-5, chat_type), from_user=User(OWNER, "A", False), text="hello")
        return any(h.check_update(Update(1, message=message)) for h in handlers)

    assert accepted("private") and not accepted("supergroup") and not accepted("group")


async def test_signature_keeps_premium_emoji_and_says_where_they_show(world):
    """A signature typed with Premium emoji keeps them, and the screen says the channel needs a Premium account."""
    me, chat, s = world.me, world.chat, world.s
    await me.command(world.app.cmd_channels)
    await me.press(f"cht:{world.main}")
    await me.press(f"chsg:{world.main}")
    html = '<tg-emoji emoji-id="5368324170671202286">🌟</tg-emoji> <a href="https://t.me/sports_news_ua">SPORTS NEWS</a> → на зв’язку'
    await me.write("🌟 SPORTS NEWS → на зв’язку", text_html=html)
    stored = (await s.workspace.get_target(OWNER, world.main))["signature_html"]
    assert 'emoji-id="5368324170671202286"' in stored and 'href="https://t.me/sports_news_ua"' in stored
    screen = chat.last.text
    assert "Преміум-емодзі в підписі: 1" in screen and 'emoji-id="5368324170671202286"' in screen
    assert "Premium-акаунт зараз не на зв’язку" in screen  # the fixture has a configured account that is offline

    s.premium.configured = False
    await me.press("ch")
    await me.press(f"cht:{world.main}")
    assert "Бот не може ставити їх у канал" in chat.last.text
    s.premium.online, s.premium.username = True, "my_premium"
    await me.press("ch")
    await me.press(f"cht:{world.main}")
    assert "через Premium-акаунт @my_premium" in chat.last.text

    before = len(chat.messages)
    await me.press(f"chsgp:{world.main}")
    assert len(chat.messages) == before + 1, "the preview is a new message, not an edit"
    assert chat.last.text.endswith(stored) and "…текст новини…" in chat.last.text


async def test_signature_without_premium_emoji_has_no_premium_note(world):
    await world.me.command(world.app.cmd_channels)
    await world.me.press(f"cht:{world.main}")
    assert "Преміум-емодзі" not in world.chat.last.text


async def test_owner_manages_premium_emoji_packs(world):
    """The owner sees where post emoji come from, blocks a bad pack in one tap and adds a good one by link."""
    me, chat, catalog = world.me, world.chat, world.s.premium_emoji
    await me.press("ai", chat._add("<b>source</b>", kb.markup([[kb.button("x", "ai")]])))
    assert "pe" in chat.buttons()
    await me.press("pe")
    screen = chat.last.text
    assert "Рекламні набори (ставки, казино, бонуси) не беру ніколи" in screen
    assert 'href="https://t.me/addemoji/sport_icons"' in screen and "memes" in screen
    assert "peb:8" in chat.buttons()

    await me.press("peb:8")
    assert "memes_two" in await catalog.blocked_packs()
    assert "peb:8" not in chat.buttons(), "a blocked pack leaves the list of recent ones"

    await me.press("pea")
    await me.write("https://t.me/addemoji/johnbit")
    assert "рекламний набір" in chat.last.text
    await me.write("not a link")
    assert "t.me/addemoji" in chat.last.text
    await me.write("t.me/addemoji/sport_icons")  # the question still waits after a wrong answer
    assert any("Додано «Sport icons»: 2 emoji" in (m.text or "") for m in chat.messages.values())
    assert await catalog.owner_packs() == ["sport_icons"]


async def test_only_the_owner_changes_premium_emoji_packs(world):
    guest = Person(world.app, world.chat, user_id=5)
    await guest.press("ai", world.chat._add("<b>source</b>", kb.markup([[kb.button("x", "ai")]])))
    assert "pe" not in world.chat.buttons()
    alert = await guest.press("peb:8", world.chat._add("<b>source</b>", kb.markup([[kb.button("x", "peb:8")]])))
    assert alert == "Набори emoji змінює лише власник бота"
    assert await world.s.premium_emoji.blocked_packs() == ["memes"]
