"""Opens every screen and prompt of the bot and checks that Telegram would accept the message."""

from types import SimpleNamespace

import pytest
from telegram import Bot
from test_bot_ui import assert_telegram_html

from app.bot.application import BotApplication
from app.core.config import Settings
from app.core.text import plain_multiline, utf16_len
from app.db.feedback import REJECTION_REASONS
from app.services.actions import PostActions
from app.services.ai.client import OpenAIRouter
from app.services.policy import QuotaPolicy
from app.services.publishing.service import PublishingService

OWNER = 1001
NASTY = 'A & B <script> "q" <b>'


class RecordingBot:
    """Fails like Telegram would on broken markup, and remembers every text it was given."""

    id = 999
    username = "bot"

    def __init__(self):
        self.texts: list[str] = []
        self.next_id = 100

    def _accept(self, text):
        assert utf16_len(plain_multiline(text)) <= 4096  # Telegram counts the visible text
        assert_telegram_html(text)
        self.texts.append(text)
        self.next_id += 1
        return SimpleNamespace(
            message_id=self.next_id, photo=[SimpleNamespace(file_id=f"F{self.next_id}")], video=None, edit_text=self._edit
        )

    async def _edit(self, text, **kwargs):
        return self._accept(text)

    async def send_message(self, chat_id, text, **kwargs):
        return self._accept(text)

    async def edit_message_text(self, text, *args, **kwargs):
        return self._accept(text)

    async def send_photo(self, *args, caption="", **kwargs):
        return self._accept(caption or "")

    async def edit_message_reply_markup(self, *args, **kwargs): ...
    async def send_chat_action(self, *args, **kwargs): ...
    async def delete_message(self, *args, **kwargs): ...


@pytest.fixture
async def world(repos):
    from app.bot.cards import CardService

    workspace, posts, feedback = repos
    settings = Settings(_env_file=None, telegram_bot_token="123456:TEST-token", admin_user_id=OWNER, brand_name=NASTY)
    bot = RecordingBot()
    main = await workspace.add_target(OWNER, "@main", NASTY)
    second = await workspace.add_target(OWNER, "@second", "Second")
    await workspace.update_target(OWNER, main, signature_html='<a href="https://t.me/x?a=1&b=2"><b>Канал</b></a> & co')
    await workspace.add_source(OWNER, "source_one")
    await workspace.set_global("missing_sources", "source_one")
    await workspace.set_setting(OWNER, "channel_topic", NASTY)
    ids = {}
    for index, status in enumerate(("ready", "scheduled", "failed", "published", "rejected")):
        ids[status] = await posts.create(
            OWNER, source=f"src{index}", source_message_id=index, original_text=f"{index} " + NASTY * 400, status=status
        )
        await posts.update(OWNER, ids[status], rewritten_text=f"<b>{status}</b> текст & {NASTY}", score=80, last_error=NASTY)
    await posts.update(OWNER, ids["scheduled"], scheduled_at="2030-01-01 10:00:00")
    template = await feedback.add_template(OWNER, NASTY, b"png")
    await workspace.add_user(5, NASTY)
    await feedback.add_rejection(OWNER, {"id": 1}, next(iter(REJECTION_REASONS)))
    ai = OpenAIRouter(settings, workspace, feedback, None)
    service = PublishingService(settings, posts, workspace, None, SimpleNamespace(configured=False, online=False))
    cards = CardService(settings, bot, posts, workspace, feedback)
    s = SimpleNamespace(
        settings=settings, bot=bot, workspace=workspace, posts=posts, feedback=feedback, cards=cards, ai=ai, publishing=service,
        actions=PostActions(settings, posts, workspace, feedback, None, None, service, cards, None),
        quotas=QuotaPolicy(posts, settings.tz), reader=SimpleNamespace(online=False, source_status=lambda: {"active": 1}),
        premium=SimpleNamespace(online=False, configured=True), sources_changed=lambda: None,
    )  # fmt: skip
    yield BotApplication(s), bot, ids, SimpleNamespace(main=main, second=second, template=template)
    await ai.close()


def press(bot, data):
    async def answer(*args, **kwargs): ...

    async def edit_message_text(text, **kwargs):
        return bot._accept(text)

    query = SimpleNamespace(data=data, message=SimpleNamespace(text="menu"), answer=answer, edit_message_text=edit_message_text)
    user = SimpleNamespace(id=OWNER)
    return SimpleNamespace(callback_query=query, effective_user=user, effective_chat=SimpleNamespace(id=OWNER), effective_message=None)


async def test_every_screen_is_valid_telegram_html(world):
    app, bot, ids, ref = world
    ready, failed, scheduled = ids["ready"], ids["failed"], ids["scheduled"]
    routes = [
        "m", "q", "q:s", "q:f", "a", "st", "help", "noop", "set", "tgl:publish", "tgl:photo", "tgl:paused", "tgl:media", "ai", "pmt:topic",
        "pmt:text", "pmt:emoji", "pmt:image", "logo", "logox", "tpl", "tplu", "tplm", f"tpls:{ref.template}", f"tpld:{ref.template}", "ext",
        "ext:web", "ext:fx", "ext:sc:5", "ext:dl:-1", "key", "keyx", "qt", "qtd:day:1", "qdd:day:15", "ch", f"cht:{ref.main}", "chta",
        f"chtd:{ref.second}", f"chsg:{ref.main}", f"chtx:{ref.second}", f"chsa:{ref.main}", "chsr:1", f"chsrs:1:{ref.second}", "chsx:1",
        f"chtxok:{ref.second}", "us", "usa", "ust:5", f"p:{ready}", f"p:{scheduled}", f"p:{failed}", f"card:{ready}", f"pub:{ready}",
        f"sch:{ready}", f"sp:{ready}:30", f"sm:{ready}", f"uns:{ready}", f"spt:{ready}:9", f"uns:{ready}", f"ed:{ready}", f"or:{ready}",
        f"tg:{ready}", f"tgs:{ready}:{ref.main}", f"rj:{ready}", f"rjc:{ready}", f"rjr:{ready}:weak",
    ]  # fmt: skip
    not_driven = {"pubok", "qn", "rg", "ph", "pr", "spd"}  # need OpenAI/Telegram or depend on the time of day
    assert {r.split(":")[0] for r in routes} | not_driven == set(app._routes)
    for route in routes:
        action, *args = route.split(":")
        try:
            await app._routes[action](press(bot, route), SimpleNamespace(user_data={}), OWNER, args)
        except Exception as exc:
            raise AssertionError(f"{route}: {type(exc).__name__}: {exc}") from exc
    assert len(bot.texts) > 50


async def test_openai_key_prompt_accepts_one_message_only(world):
    app, *_ = world
    deleted = []

    async def delete():
        deleted.append(1)

    async def reply_text(text, **kwargs):
        assert_telegram_html(text)

    msg = SimpleNamespace(text="not a key", text_html="not a key", delete=delete, reply_text=reply_text)
    update = SimpleNamespace(callback_query=None, effective_user=SimpleNamespace(id=OWNER), effective_message=msg)
    context = SimpleNamespace(user_data={"await": {"kind": "api_key"}})
    await app.on_text(update, context)
    await app.on_text(update, context)  # an ordinary message afterwards must not be deleted
    assert deleted == [1]


def test_bot_application_can_be_built(world):
    app, *_ = world
    app.s.bot = Bot("123456:TEST-token")
    built = app.build()
    assert sum(len(handlers) for handlers in built.handlers.values()) == 6
