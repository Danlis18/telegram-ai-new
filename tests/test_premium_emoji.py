"""Every ordinary emoji of a post becomes a Premium one: from the owner's packs, Telegram's own sets or its suggestions.
Advertising and blocked packs are never used, and their emoji already in a post are taken out."""

import asyncio
from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.text import ordinary_emoji, premiumize
from app.services import premium_emoji as module
from app.services.ai.editor import AIEditor, RewriteResult
from app.services.premium_emoji import PackError, PremiumEmoji, pack_name
from app.services.publishing.senders import OFFICIAL_EMOJI, NotSent
from app.services.publishing.service import PublishingService

OWNER = 1001
TOPICS, STATUSES, CHANNEL = OFFICIAL_EMOJI


def pack(pack_id, short, title, emoji):
    return SimpleNamespace(id=pack_id, short_name=short, title=title, emoji=emoji)


class FakeTelegram:
    """The Telegram side of the Premium account: packs by name or reference, suggestions and documents."""

    def __init__(self, *, configured=True, suggestions=None, error=None, delay=0.0):
        self.configured, self.online, self.username = configured, configured, "publisher"
        self.packs = {
            TOPICS: pack(1, "Topics", "Topic icons", [("🔥", 11), ("⚽️", 12), ("🏆", 13), ("📰", 14)]),
            STATUSES: pack(2, "Statuses", "Statuses", [("⭐", 21), ("⭐", 22), ("⭐", 23), ("⭐", 24), ("❤️", 25)]),
            CHANNEL: pack(3, "ChannelStatuses", "Channel statuses", [("💰", 31)]),
            "johnbit": pack(4, "johnbit", "johnbit", [("🔥", 41), ("💸", 42), ("🎰", 43), ("🎁", 44)]),
            "crests": pack(5, "crests", "Football clubs", [("🎾", 51), ("🎾", 52), ("🎾", 53), ("🎾", 54), ("⚽", 55)]),
            "tennis": pack(6, "tennis", "Tennis", [("🎾", 61), ("🏸", 62), ("🏓", 63)]),
            "mine": pack(7, "mine", "My style", [("🔥", 71), ("⚡", 72)]),
            "memes": pack(8, "memes", "Memes", [("💸", 81), ("😂", 82)]),
        }
        self.by_id = {p.id: p for p in self.packs.values()}
        self.documents = {emoji_id: (alt, p.id) for p in self.packs.values() for alt, emoji_id in p.emoji}
        self.suggestions = suggestions or {}
        self.error, self.delay = error, delay
        self.calls = []

    async def _call(self, name):
        self.calls.append(name)
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error

    async def emoji_pack(self, ref):
        await self._call("pack")
        found = self.by_id[ref.id] if hasattr(ref, "id") else self.packs.get(ref)
        if found is None:
            raise ValueError("STICKERSET_INVALID")
        return found

    async def search_emoji(self, emoticon):
        await self._call("search")
        return self.suggestions.get(emoticon, [])

    async def emoji_documents(self, ids):
        await self._call("documents")
        return [(i, self.documents[i][0], SimpleNamespace(id=self.documents[i][1])) for i in ids if i in self.documents]


def test_ordinary_emoji_are_found_and_premium_ones_left_alone():
    text = '<b>🔥 Гол!</b> ⚽️ і ⚽ <tg-emoji emoji-id="5">🏆</tg-emoji> © 2026 ™ → <a href="https://x.ua/🔥">лінк</a> &amp; 1:0'
    assert ordinary_emoji(text) == ["🔥", "⚽", "⚽"]
    assert premiumize(text, {"🔥": 1, "⚽": 2, "🏆": 3}) == (
        '<b><tg-emoji emoji-id="1">🔥</tg-emoji> Гол!</b> <tg-emoji emoji-id="2">⚽️</tg-emoji> і <tg-emoji emoji-id="2">⚽</tg-emoji> '
        '<tg-emoji emoji-id="5">🏆</tg-emoji> © 2026 ™ → <a href="https://x.ua/🔥">лінк</a> &amp; 1:0'
    )


def test_flags_skin_tones_and_joined_emoji_stay_whole():
    assert ordinary_emoji("🇺🇦 👍🏽 🏃‍♂️ ❤️ 1️⃣") == ["🇺🇦", "👍🏽", "🏃‍♂", "❤", "1⃣"]


def test_pack_links_are_read():
    assert pack_name("https://t.me/addemoji/Football_stickers_24") == "Football_stickers_24"
    assert pack_name("t.me/addstickers/mine") == "mine" and pack_name(" mine ") == "mine"
    with pytest.raises(PackError):
        pack_name("not a link at all")


async def test_telegrams_own_sets_are_used_and_labels_skipped(repos):
    workspace, _, _ = repos
    telegram = FakeTelegram()
    result = await PremiumEmoji(telegram, workspace).apply("<b>🔥 Гол!</b> ⚽ 💰 ⭐")
    # Telegram's statuses mark many stars ⭐, so ⭐ stays ordinary rather than a random status.
    assert result == (
        '<b><tg-emoji emoji-id="11">🔥</tg-emoji> Гол!</b> <tg-emoji emoji-id="12">⚽</tg-emoji> <tg-emoji emoji-id="31">💰</tg-emoji> ⭐'
    )
    assert "pack" in telegram.calls


async def test_the_packs_on_the_premium_account_are_not_used(repos):
    """The account held an advertising pack; only the owner's, Telegram's and suggested packs count now."""
    workspace, _, _ = repos
    catalog = PremiumEmoji(FakeTelegram(), workspace)
    assert "🎰" not in await catalog.offer()
    assert await catalog.apply("🎰 Казино") == "🎰 Казино"


async def test_the_owners_pack_comes_first(repos):
    workspace, _, _ = repos
    catalog = PremiumEmoji(FakeTelegram(), workspace)
    added, usable = await catalog.add_pack("https://t.me/addemoji/mine")
    assert (added.title, usable) == ("My style", 2)
    assert await catalog.apply("🔥 ⚡") == '<tg-emoji emoji-id="71">🔥</tg-emoji> <tg-emoji emoji-id="72">⚡</tg-emoji>'
    await catalog.remove_pack("mine")
    assert await catalog.apply("🔥") == '<tg-emoji emoji-id="11">🔥</tg-emoji>'


async def test_advertising_packs_cannot_be_added_and_bad_links_are_explained(repos):
    workspace, _, _ = repos
    catalog = PremiumEmoji(FakeTelegram(), workspace)
    with pytest.raises(PackError, match="рекламний"):
        await catalog.add_pack("t.me/addemoji/johnbit")
    with pytest.raises(PackError, match="Не вдалося відкрити"):
        await catalog.add_pack("t.me/addemoji/missing_pack")
    assert await catalog.owner_packs() == []


async def test_advertising_emoji_already_in_a_post_are_replaced(repos):
    """A post written before the fix carries johnbit emoji: they become Telegram's own before publishing."""
    workspace, _, _ = repos
    catalog = PremiumEmoji(FakeTelegram(), workspace)
    old = '<b><tg-emoji emoji-id="41">🔥</tg-emoji> Гол!</b> Трансфер <tg-emoji emoji-id="42">💸</tg-emoji>'
    assert await catalog.apply(old) == '<b><tg-emoji emoji-id="11">🔥</tg-emoji> Гол!</b> Трансфер 💸'


async def test_suggestions_skip_advertising_and_label_packs(repos):
    workspace, _, _ = repos
    telegram = FakeTelegram(suggestions={"💸": [42, 81], "🎾": [51, 61]})
    catalog = PremiumEmoji(telegram, workspace)
    assert await catalog.apply("💸 🎾") == '<tg-emoji emoji-id="81">💸</tg-emoji> <tg-emoji emoji-id="61">🎾</tg-emoji>'
    calls = len(telegram.calls)
    assert await catalog.apply("💸") == '<tg-emoji emoji-id="81">💸</tg-emoji>'
    assert len(telegram.calls) == calls, "a found emoji is remembered"


async def test_a_blocked_pack_is_dropped_from_posts_and_suggestions(repos):
    workspace, _, _ = repos
    catalog = PremiumEmoji(FakeTelegram(suggestions={"💸": [81]}), workspace)
    assert await catalog.apply("💸") == '<tg-emoji emoji-id="81">💸</tg-emoji>'
    used = await catalog.used_packs()
    assert [(row["short"], row["title"]) for row in used] == [("memes", "Memes")]
    await catalog.block("memes")
    assert await catalog.blocked_packs() == ["memes"]
    assert await catalog.apply('<tg-emoji emoji-id="81">💸</tg-emoji> гроші') == "💸 гроші"
    await catalog.unblock("memes")
    assert await catalog.apply("💸") == '<tg-emoji emoji-id="81">💸</tg-emoji>'


async def test_an_emoji_without_a_twin_stays_ordinary(repos):
    workspace, _, _ = repos
    telegram = FakeTelegram()
    catalog = PremiumEmoji(telegram, workspace)
    assert await catalog.apply("🦄 Несподівано") == "🦄 Несподівано"
    assert await catalog.apply("🦄 Знову") == "🦄 Знову"
    assert telegram.calls.count("search") == 1


async def test_without_a_premium_account_nothing_changes(repos):
    telegram = FakeTelegram(configured=False)
    assert await PremiumEmoji(telegram, repos[0]).apply("🔥 Гол") == "🔥 Гол"
    assert telegram.calls == []


async def test_an_offline_account_never_stops_a_post(repos):
    catalog = PremiumEmoji(FakeTelegram(error=NotSent("Premium-акаунт офлайн")), repos[0])
    assert await catalog.apply("🔥 Гол") == "🔥 Гол"
    assert await catalog.offer() == []


async def test_a_slow_telegram_does_not_hold_the_post(monkeypatch, repos):
    monkeypatch.setattr(module, "LOOKUP_SECONDS", 0.05)
    assert await asyncio.wait_for(PremiumEmoji(FakeTelegram(delay=5), repos[0]).apply("🔥 Гол"), 2) == "🔥 Гол"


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
    await workspace.add_target(OWNER, "@main", "Main")
    await workspace.update_target(OWNER, (await workspace.default_target(OWNER))["id"], signature_html="<b>Підпис</b> 🔥")
    text = '<b>⚽ Гол на останній хвилині</b> <tg-emoji emoji-id="43">🎰</tg-emoji>'
    post_id = await posts.create(OWNER, source="src", source_message_id=1, original_text=text, status="ready")
    await posts.update(OWNER, post_id, rewritten_text=text)
    premium = Sender("premium")
    catalog = PremiumEmoji(FakeTelegram(), workspace)
    service = PublishingService(Settings(telegram_bot_token="1:x"), posts, workspace, Sender("bot"), premium, catalog)
    assert (await service.publish(OWNER, post_id)).ok
    assert premium.calls == ['<b><tg-emoji emoji-id="12">⚽</tg-emoji> Гол на останній хвилині</b> 🎰\n\n<b>Підпис</b> 🔥']
    assert (await service.send_html(OWNER, "🏆 Матчі дня")).ok
    assert premium.calls[-1].startswith('<tg-emoji emoji-id="13">🏆</tg-emoji> Матчі дня')


async def test_the_editor_offers_the_pack_emoji_and_returns_premium_ones(repos):
    workspace, _, feedback = repos
    editor = AIEditor(Settings(telegram_bot_token="1:x"), None, workspace, feedback, PremiumEmoji(FakeTelegram(), workspace))
    seen = []

    async def request(user_id, body):
        seen.append(body)
        return RewriteResult(True, 80, "<b>🔥 Шахтар виграв</b>\n\nДеталі матчу ⚽", "")

    editor._request = request
    result = await editor.rewrite(OWNER, "Шахтар виграв 2:1", "src")
    assert "PREMIUM EMOJI КАНАЛУ (обирай emoji з них): 🔥 ⚽ 🏆 📰 ❤ 💰" in seen[0]
    assert result.text == (
        '<b><tg-emoji emoji-id="11">🔥</tg-emoji> Шахтар виграв</b>\n\nДеталі матчу <tg-emoji emoji-id="12">⚽</tg-emoji>'
    )
