"""Every ordinary emoji of a post becomes a Premium one, from the Premium account's packs or Telegram's suggestions."""

import asyncio
from types import SimpleNamespace

from app.core.config import Settings
from app.core.text import ordinary_emoji, premiumize
from app.services import emoji as emoji_module
from app.services.ai.editor import AIEditor, RewriteResult
from app.services.emoji import PremiumEmoji
from app.services.publishing.senders import NotSent
from app.services.publishing.service import PublishingService

OWNER = 1001
NORMAL = SimpleNamespace(id=1)
CRESTS = SimpleNamespace(id=2)  # club crests, every one marked ⚽ or 🎾
TENNIS = SimpleNamespace(id=3)


class FakePremium:
    """The Telegram side of a Premium account: its packs and Telegram's suggestions."""

    def __init__(self, *, configured=True, packs=None, suggestions=None, error=None, delay=0.0):
        self.configured, self.online, self.username = configured, configured, "publisher"
        self.packs = packs if packs is not None else [[("🔥", 11), ("⚽️", 12), ("🏆", 13)]]
        self.suggestions = suggestions or {}
        self.sets = {
            1: [("🔥", 11), ("⚽", 12), ("🏆", 13)],
            2: [("⚽", 21), ("⚽", 22), ("🎾", 23), ("🎾", 24), ("🎾", 25), ("🎾", 26)],
            3: [("🎾", 31), ("🏸", 32), ("🏓", 33)],
        }
        self.documents = {21: ("⚽", CRESTS), 23: ("🎾", CRESTS), 31: ("🎾", TENNIS), 41: ("🥅", NORMAL)}
        self.error, self.delay = error, delay
        self.calls = []

    async def _call(self, name):
        self.calls.append(name)
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error

    async def emoji_packs(self):
        await self._call("packs")
        return self.packs

    async def emoji_pack(self, pack):
        await self._call("pack")
        return self.sets[pack.id]

    async def search_emoji(self, emoticon):
        await self._call("search")
        return self.suggestions.get(emoticon, [])

    async def emoji_documents(self, ids):
        await self._call("documents")
        return [(i, *self.documents[i]) for i in ids if i in self.documents]


def test_ordinary_emoji_are_found_and_premium_ones_left_alone():
    text = '<b>🔥 Гол!</b> ⚽️ і ⚽ <tg-emoji emoji-id="5">🏆</tg-emoji> © 2026 ™ → <a href="https://x.ua/🔥">лінк</a> &amp; 1:0'
    assert ordinary_emoji(text) == ["🔥", "⚽", "⚽"]
    assert premiumize(text, {"🔥": 1, "⚽": 2, "🏆": 3}) == (
        '<b><tg-emoji emoji-id="1">🔥</tg-emoji> Гол!</b> <tg-emoji emoji-id="2">⚽️</tg-emoji> і <tg-emoji emoji-id="2">⚽</tg-emoji> '
        '<tg-emoji emoji-id="5">🏆</tg-emoji> © 2026 ™ → <a href="https://x.ua/🔥">лінк</a> &amp; 1:0'
    )


def test_flags_skin_tones_and_joined_emoji_stay_whole():
    assert ordinary_emoji("🇺🇦 👍🏽 🏃‍♂️ ❤️ 1️⃣") == ["🇺🇦", "👍🏽", "🏃‍♂", "❤", "1⃣"]


async def test_emoji_come_from_the_premium_accounts_packs_first():
    premium = FakePremium(packs=[[("⚽", 21), ("⚽", 22), ("⚽", 23), ("⚽", 24), ("🔥", 25)], [("🔥", 11), ("⚽️", 12)]])
    result = await PremiumEmoji(premium).apply("<b>🔥 Гол!</b> ⚽ на 90-й хвилині")
    # The first pack marks every crest ⚽, so its ⚽ is a crest, not a ball; its only 🔥 is a real one.
    assert result == '<b><tg-emoji emoji-id="25">🔥</tg-emoji> Гол!</b> <tg-emoji emoji-id="12">⚽</tg-emoji> на 90-й хвилині'
    assert "search" not in premium.calls


async def test_an_emoji_missing_from_the_packs_is_taken_from_telegram_but_never_a_crest():
    premium = FakePremium(suggestions={"🎾": [23, 31]})
    catalog = PremiumEmoji(premium)
    assert await catalog.apply("🎾 Світоліна у фіналі") == '<tg-emoji emoji-id="31">🎾</tg-emoji> Світоліна у фіналі'
    calls = len(premium.calls)
    assert await catalog.apply("🎾 Знову теніс") == '<tg-emoji emoji-id="31">🎾</tg-emoji> Знову теніс'
    assert len(premium.calls) == calls, "a found emoji is remembered"


async def test_an_emoji_without_a_twin_stays_ordinary():
    premium = FakePremium()
    catalog = PremiumEmoji(premium)
    assert await catalog.apply("🦄 Несподівано") == "🦄 Несподівано"
    assert await catalog.apply("🦄 Знову") == "🦄 Знову"
    assert premium.calls.count("search") == 1


async def test_without_a_premium_account_nothing_changes():
    premium = FakePremium(configured=False)
    assert await PremiumEmoji(premium).apply("🔥 Гол") == "🔥 Гол"
    assert premium.calls == []


async def test_an_offline_account_never_stops_a_post():
    premium = FakePremium(error=NotSent("Premium-акаунт офлайн"))
    catalog = PremiumEmoji(premium)
    assert await catalog.apply("🔥 Гол") == "🔥 Гол"
    assert await catalog.offer() == []


async def test_a_slow_telegram_does_not_hold_the_post(monkeypatch):
    monkeypatch.setattr(emoji_module, "LOOKUP_SECONDS", 0.05)
    premium = FakePremium(delay=5)
    assert await asyncio.wait_for(PremiumEmoji(premium).apply("🔥 Гол"), 2) == "🔥 Гол"


async def _ready_post(workspace, posts, text):
    await workspace.add_target(OWNER, "@main", "Main")
    await workspace.update_target(OWNER, (await workspace.default_target(OWNER))["id"], signature_html="<b>Підпис</b> 🔥")
    post_id = await posts.create(OWNER, source="src", source_message_id=1, original_text=text, status="ready")
    await posts.update(OWNER, post_id, rewritten_text=text)
    return post_id


class Sender:
    def __init__(self, via):
        self.via, self.online, self.configured, self.calls = via, True, True, []

    async def ensure_online(self):
        return True

    async def send(self, ref, text, media):
        self.calls.append(text)
        return [len(self.calls)]


async def test_published_posts_get_premium_emoji_but_the_signature_stays_as_written(repos):
    workspace, posts, _ = repos
    post_id = await _ready_post(workspace, posts, "<b>⚽ Гол на останній хвилині</b>")
    premium = Sender("premium")
    service = PublishingService(Settings(telegram_bot_token="1:x"), posts, workspace, Sender("bot"), premium, PremiumEmoji(FakePremium()))
    assert (await service.publish(OWNER, post_id)).ok
    assert premium.calls == ['<b><tg-emoji emoji-id="12">⚽</tg-emoji> Гол на останній хвилині</b>\n\n<b>Підпис</b> 🔥']
    assert (await service.send_html(OWNER, "🏆 Матчі дня")).ok
    assert premium.calls[-1].startswith('<tg-emoji emoji-id="13">🏆</tg-emoji> Матчі дня')


async def test_the_editor_offers_the_pack_emoji_and_returns_premium_ones(repos):
    workspace, _, feedback = repos
    editor = AIEditor(Settings(telegram_bot_token="1:x"), None, workspace, feedback, PremiumEmoji(FakePremium()))
    seen = []

    async def request(user_id, body):
        seen.append(body)
        return RewriteResult(True, 80, "<b>🔥 Шахтар виграв</b>\n\nДеталі матчу ⚽", "")

    editor._request = request
    result = await editor.rewrite(OWNER, "Шахтар виграв 2:1", "src")
    assert "PREMIUM EMOJI КАНАЛУ (обирай emoji з них): 🔥 ⚽ 🏆" in seen[0]
    assert result.text == (
        '<b><tg-emoji emoji-id="11">🔥</tg-emoji> Шахтар виграв</b>\n\nДеталі матчу <tg-emoji emoji-id="12">⚽</tg-emoji>'
    )
