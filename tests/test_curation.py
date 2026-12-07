"""Choosing the news to offer: free signals, learning from decisions, AI only after a choice."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_bot_screens import OWNER, Person, build

from app.bot import keyboards as kb
from app.bot.application import BotApplication
from app.core.timeutil import to_db, utc_now
from app.services.actions import ActionError
from app.services.curator import AUTOPILOT_WINDOW
from app.services.pipeline import Candidate, MediaItem
from app.services.selection import Preferences, rank

OTHER = "Тенісистка виграла турнір у Мадриді, обігравши в трьох сетах першу ракетку світу на ґрунтовому покритті. " * 3
LONG = "Подробиці матчу, склади команд, заяви тренерів і реакція вболівальників після фінального свистка. " * 3


@pytest.fixture
async def desk(repos):
    """One channel, a few collected news, nothing offered yet."""
    s = build(repos)
    await s.workspace.add_target(OWNER, "@main", "Main")
    app = BotApplication(s)

    async def collect(source, message_id, text, *, media=True):
        async def load():
            return b"jpg"

        items = [MediaItem("photo", message_id, load)] if media else []
        ref = {"message_ids": [message_id, message_id + 1]} if media else {}
        return (await s.pipeline.collect(Candidate(source, message_id, text, items, source_ref=ref), OWNER)).post_id

    yield SimpleNamespace(s=s, app=app, me=Person(app, s.bot), chat=s.bot, collect=collect)
    await s.ai.close()


def row(post_id, source, tokens, *, mentions=1, media=True, minutes=10, now=None):
    now = now or datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    return {"id": post_id, "source": source, "mentions": mentions, "has_media": media, "ref": {}, "dedupe_key": tokens,
            "original_text": LONG, "created_at": to_db(now - timedelta(minutes=minutes))}  # fmt: skip


# ---- ranking without AI ---------------------------------------------------------------------------


def test_a_story_from_several_channels_and_fresh_ranks_first():
    now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    posts = [row(1, "a", "x", minutes=300, now=now), row(2, "b", "y", mentions=3, now=now), row(3, "c", "z", media=False, now=now)]
    ranked = rank(posts, Preferences(), now)
    assert [r.post["id"] for r in ranked] == [2, 3, 1]
    assert ranked[0].reasons[0] == "про це написали 3 джерела"


def test_decisions_teach_sources_and_topics():
    decisions = [{"source": "good", "tokens": "трансф клуб", "decision": "approved", "first_offer": 1}] * 4
    decisions += [{"source": "bad", "tokens": "ставк букмек", "decision": "declined", "first_offer": 1}] * 4
    preferences = Preferences.learn(decisions)
    now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    ranked = rank([row(1, "bad", "ставк букмек", now=now), row(2, "good", "трансф клуб", now=now)], preferences, now)
    assert ranked[0].post["id"] == 2
    assert "з @good ти зазвичай береш" in ranked[0].reasons and "з @bad ти рідко береш" in ranked[1].reasons
    assert preferences.source_rate("unknown") is None, "two or three decisions are too few to judge a source"


# ---- offering, approving, declining -----------------------------------------------------------------


async def test_offer_shows_the_raw_news_with_its_photo_and_costs_no_ai(desk):
    post_id = await desk.collect("chan", 10, "Головна новина дня: " + LONG)
    assert await desk.s.curator.tick(OWNER) == "offered"
    post = await desk.s.posts.get(OWNER, post_id)
    assert post["status"] == "proposed" and post["selected_at"]
    assert desk.s.reader.fetched == [("chan", [10, 11])], "the photo is fetched from the source again"
    assert desk.chat.last.photo and "🧪 Пропозиція" in desk.chat.last.caption and "Головна новина дня" in desk.chat.last.caption
    assert set(desk.chat.buttons()) == {f"cpa:{post_id}", f"cpn:{post_id}", f"cpr:{post_id}"}
    assert len(await desk.s.posts.media(post_id)) == 1 and desk.s.editor.calls == 0
    assert await desk.s.curator.tick(OWNER) == "waiting", "one offer at a time"


async def test_approval_rewrites_and_the_offer_becomes_a_post(desk):
    post_id = await desk.collect("chan", 10, "Новина: " + LONG)
    await desk.s.curator.tick(OWNER, force=True)
    desk.s.editor.result = desk.s.editor.result.__class__(False, 20, "<b>Переписано</b> AI", "AI сумнівається")
    await desk.me.press(f"cpa:{post_id}")
    post = await desk.s.posts.get(OWNER, post_id)
    assert post["status"] == "ready" and post["rewritten_text"] == "<b>Переписано</b> AI", "the person's yes wins"
    assert desk.s.editor.calls == 1
    assert f"pub:{post_id}" in desk.chat.buttons() and desk.chat.last.photo, "the same card, now with post buttons"
    assert (await desk.s.feedback.selections(OWNER))[0]["decision"] == "approved"


async def test_approval_without_openai_money_keeps_the_offer(desk):
    post_id = await desk.collect("chan", 10, "Новина: " + LONG)
    await desk.s.curator.tick(OWNER, force=True)

    async def broke(*args, **kwargs):
        raise RuntimeError("Error code: 429 - You have no credits remaining")

    desk.s.editor.rewrite = broke
    await desk.me.press(f"cpa:{post_id}")
    assert "OpenAI закінчилися кошти" in desk.chat.last.text, "explained after «Переписую…»"
    assert (await desk.s.posts.get(OWNER, post_id))["status"] == "proposed", "it can be approved again later"
    assert await desk.s.feedback.selections(OWNER) == [], "nothing was learned from a failure"


async def test_declining_teaches_and_offers_the_next_best(desk):
    first = await desk.collect("chan", 10, "Перша новина: " + LONG)
    second = await desk.collect("other", 20, OTHER)
    await desk.s.curator.tick(OWNER, force=True)
    offered = (await desk.s.posts.proposal(OWNER))["id"]
    await desk.me.press(f"cpr:{offered}")
    await desk.me.press(f"cprr:{offered}:topic")
    rows = await desk.s.feedback.selections(OWNER)
    assert rows[0]["decision"] == "declined" and rows[0]["reason"] == "Не підходить тематика" and rows[0]["first_offer"]
    nxt = await desk.s.posts.proposal(OWNER)
    assert nxt["id"] == ({first, second} - {offered}).pop()
    assert (await desk.s.posts.source_ref(nxt["id"]))["first_offer"] is False, "a second choice says less about the ranking"
    await desk.me.press(f"cpn:{nxt['id']}")
    assert "Інших цікавих новин поки немає" in desk.chat.last.text
    assert desk.s.editor.calls == 0, "declining never pays for AI"


async def test_custom_reason_is_remembered(desk):
    await desk.collect("chan", 10, "Новина: " + LONG)
    await desk.s.curator.tick(OWNER, force=True)
    offered = (await desk.s.posts.proposal(OWNER))["id"]
    await desk.me.press(f"cpr:{offered}")
    await desk.me.press(f"cprc:{offered}")
    await desk.me.write("Про цей клуб не пишемо")
    assert (await desk.s.feedback.selections(OWNER))[0]["reason"] == "Про цей клуб не пишемо"


async def test_offers_follow_the_posting_rhythm(desk):
    await desk.collect("chan", 10, "Перша новина: " + LONG)
    await desk.collect("other", 20, OTHER)
    for key in ("morning", "day", "evening"):
        await desk.s.workspace.set_setting(OWNER, f"quota_{key}", 0)
    assert await desk.s.curator.tick(OWNER) == "limit"
    assert await desk.s.curator.tick(OWNER, force=True) == "offered", "«Запропонувати зараз» does not wait for a slot"


async def test_nothing_to_offer_and_no_channel(desk, repos):
    assert await desk.s.curator.tick(OWNER, force=True) == "empty"
    assert "Поки нічого не зібрано" in await desk.me.press("cnow", desk.chat._add("x", kb.markup([[kb.button("x", "cnow")]])))
    lonely = build(repos)
    await lonely.workspace.delete_target(OWNER, (await lonely.workspace.default_target(OWNER))["id"])
    assert await lonely.curator.tick(OWNER, force=True) == "no_channel"


async def test_old_news_are_not_offered(desk):
    post_id = await desk.collect("chan", 10, "Стара новина: " + LONG)
    await desk.s.posts.update(OWNER, post_id, status="candidate")
    await desk.s.posts.db.execute("UPDATE news SET created_at=? WHERE id=?", (to_db(utc_now() - timedelta(hours=9)), post_id))
    assert await desk.s.curator.tick(OWNER, force=True) == "empty"


async def test_web_news_gets_its_picture_only_after_approval(desk):
    await desk.s.pipeline.collect(
        Candidate("web:bbc", 5, "Новина з сайту: " + LONG, source_ref={"url": "https://bbc.example/a", "web_score": 80}), OWNER
    )
    await desk.s.curator.tick(OWNER, force=True)
    offered = await desk.s.posts.proposal(OWNER)
    assert not desk.chat.last.photo and desk.s.reader.fetched == []
    await desk.me.press(f"cpa:{offered['id']}")
    assert desk.chat.last.photo and f"pub:{offered['id']}" in desk.chat.buttons(), "a new card with the generated picture"
    assert (await desk.s.posts.get(OWNER, offered["id"]))["status"] == "ready"


async def test_chosen_posts_count_in_the_period_they_were_chosen(desk):
    post_id = await desk.collect("chan", 10, "Новина: " + LONG)
    await desk.s.posts.db.execute("UPDATE news SET created_at=? WHERE id=?", (to_db(utc_now() - timedelta(hours=7)), post_id))
    await desk.s.posts.update(OWNER, post_id, status="ready", selected_at=to_db(utc_now()))
    now = utc_now()
    assert await desk.s.posts.count_active_between(OWNER, now - timedelta(minutes=5), now + timedelta(minutes=5)) == 1


# ---- autopilot ---------------------------------------------------------------------------------------------


async def test_autopilot_is_offered_once_after_enough_good_guesses(desk):
    for index in range(AUTOPILOT_WINDOW + 2):
        await desk.s.feedback.add_selection(OWNER, {"id": index, "source": "chan"}, "approved", first_offer=True)
    await desk.collect("chan", 99, "Новина: " + LONG)
    await desk.s.curator.tick(OWNER, force=True)
    offered = (await desk.s.posts.proposal(OWNER))["id"]
    await desk.me.press(f"cpa:{offered}")
    offers = [m for m in desk.chat.messages.values() if "auto:on" in desk.chat.buttons(m)]
    assert len(offers) == 1 and "Схоже, я вже знаю" in offers[0].text
    await desk.me.press("auto:on", offers[0])
    assert (await desk.s.workspace.settings(OWNER)).autopilot


async def test_autopilot_chooses_rewrites_and_publishes(desk):
    await desk.s.workspace.set_setting(OWNER, "selection_mode", "autopilot")
    post_id = await desk.collect("chan", 10, "Новина: " + LONG)
    assert await desk.s.curator.tick(OWNER) == "published"
    assert desk.s.sender.sent and (await desk.s.posts.get(OWNER, post_id))["status"] == "published"
    assert desk.s.editor.calls == 1


async def test_autopilot_respects_the_ai_and_tries_the_next(desk):
    await desk.s.workspace.set_setting(OWNER, "selection_mode", "autopilot")
    desk.s.editor.result = desk.s.editor.result.__class__(False, 20, "<b>Слабко</b>", "нецікаво")
    post_id = await desk.collect("chan", 10, "Новина: " + LONG)
    assert await desk.s.curator.tick(OWNER) == "skipped"
    assert (await desk.s.posts.get(OWNER, post_id))["status"] == "rejected" and desk.s.sender.sent == []


async def test_autopilot_without_money_keeps_the_news_for_later(desk):
    await desk.s.workspace.set_setting(OWNER, "selection_mode", "autopilot")

    async def broke(*args, **kwargs):
        raise RuntimeError("You have no credits remaining")

    desk.s.editor.rewrite = broke
    post_id = await desk.collect("chan", 10, "Новина: " + LONG)
    await desk.s.curator.tick(OWNER)
    assert (await desk.s.posts.get(OWNER, post_id))["status"] == "candidate"


# ---- migration -----------------------------------------------------------------------------------------------


async def test_news_lost_to_an_empty_openai_account_are_offered_again(db):
    from app.db import PostsRepo
    from app.db.migrations import _m003_curation

    posts = PostsRepo(db)
    lost = await posts.create(OWNER, source="chan", source_message_id=1, original_text="a", status="ai_error")
    await posts.update(OWNER, lost, last_error="RateLimitError: Error code: 429 - You have no credits remaining")
    broken = await posts.create(OWNER, source="chan", source_message_id=2, original_text="b", status="ai_error")
    await posts.update(OWNER, broken, last_error="APITimeoutError")
    async with db.transaction() as tx:
        await _m003_curation(tx)
    assert (await posts.get(OWNER, lost))["status"] == "candidate"
    assert (await posts.get(OWNER, broken))["status"] == "ai_error"


def test_a_failed_approval_message_is_an_action_error():
    assert issubclass(ActionError, ValueError)


def _no_picture(ref):
    async def make(user_id, text):
        raise RuntimeError("image model unavailable")

    return make


async def test_autopilot_holds_a_post_whose_picture_failed(desk):
    await desk.s.workspace.set_setting(OWNER, "selection_mode", "autopilot")
    await desk.s.workspace.set_setting(OWNER, "publish_mode", "auto")
    desk.s.web.creative_for = _no_picture
    await desk.s.pipeline.collect(Candidate("web:bbc", 5, "Новина з сайту: " + LONG, source_ref={"web_score": 80}), OWNER)
    assert await desk.s.curator.tick(OWNER) == "held"
    post = (await desk.s.posts.list(OWNER, ("ready",)))[0]
    assert desk.s.sender.sent == [] and post["status"] == "ready", "not queued without the person seeing it"
    assert any(f"pub:{post['id']}" in desk.chat.buttons(m) for m in desk.chat.messages.values()), "a card to publish it by hand"
    assert "Картинку для поста не вдалося зробити" in desk.chat.last.text


async def test_approved_web_news_without_a_picture_still_becomes_a_post(desk):
    desk.s.web.creative_for = _no_picture
    await desk.s.pipeline.collect(Candidate("web:bbc", 5, "Новина з сайту: " + LONG, source_ref={"web_score": 80}), OWNER)
    await desk.s.curator.tick(OWNER, force=True)
    offered = await desk.s.posts.proposal(OWNER)
    await desk.me.press(f"cpa:{offered['id']}")
    assert (await desk.s.posts.get(OWNER, offered["id"]))["status"] == "ready"
    assert any(f"pub:{offered['id']}" in desk.chat.buttons(m) for m in desk.chat.messages.values())
    assert "Картинку для поста не вдалося зробити" in desk.chat.last.text


# ---- an offer Telegram does not take ---------------------------------------------------------------


def _refuse(chat, error) -> list:
    attempts = []

    async def refuse(*args, **kwargs):
        attempts.append(args)
        raise error

    chat.send_message = chat.send_photo = refuse
    return attempts


async def test_an_offer_to_a_person_who_blocked_the_bot_does_not_freeze_the_offers(desk, monkeypatch):
    from telegram.error import Forbidden

    post_id = await desk.collect("chan", 10, "Новина: " + LONG)
    sends = desk.chat.send_photo
    attempts = _refuse(desk.chat, Forbidden("bot was blocked by the user"))
    assert await desk.s.curator.tick(OWNER) == "unreachable"
    assert (await desk.s.posts.get(OWNER, post_id))["status"] == "candidate", "still there to offer later"
    assert await desk.s.curator.tick(OWNER) == "unreachable" and len(attempts) == 1, "not retried every minute"

    desk.chat.send_photo = sends
    later = utc_now() + timedelta(hours=7)
    monkeypatch.setattr("app.services.curator.utc_now", lambda: later)
    assert await desk.s.curator.tick(OWNER) == "offered", "tried again once the pause is over"


async def test_a_waiting_offer_whose_card_never_arrived_is_sent_again(desk):
    post_id = await desk.collect("chan", 10, "Новина: " + LONG)
    await desk.s.posts.update(OWNER, post_id, status="proposed")  # what the old version left behind
    assert await desk.s.curator.tick(OWNER) == "waiting"
    assert desk.chat.last.photo and f"cpa:{post_id}" in desk.chat.buttons()


async def test_asking_for_an_offer_says_when_telegram_does_not_take_it(desk):
    from telegram.error import NetworkError

    post_id = await desk.collect("chan", 10, "Новина: " + LONG)
    _refuse(desk.chat, NetworkError("timed out"))
    with pytest.raises(ActionError, match="Не вдалося надіслати пропозицію"):
        await desk.s.curator.tick(OWNER, force=True)
    assert (await desk.s.posts.get(OWNER, post_id))["status"] == "candidate"


# ---- the source's own ending is not part of the news ---------------------------------------------------


def test_the_source_channel_signature_is_removed():
    from app.services.policy import strip_source_footer

    news = "Еліні Світоліній приписують роман.\n\nСамі вони цього не підтверджували."
    assert strip_source_footer(news + "\n\n🥇 <b>SPECTATOR SPORTS</b>", "spectator_sports") == news
    assert strip_source_footer(news + "\n⚡️ Підписуйся: @football_ua\n👉 t.me/football_ua", "other") == news
    assert strip_source_footer(news + "\nФутбол 24", "f24", {"футбол24"}) == news, "an ending this channel repeats"
    assert strip_source_footer(news, "spectator_sports") == news, "the news itself stays"
    assert strip_source_footer("🥇 SPECTATOR SPORTS", "spectator_sports") == "🥇 SPECTATOR SPORTS", "never an empty news"
    long_line = "Наприкінці Шахтар оголосив, що матч із Динамо пройде у Львові, а квитки з’являться в продажу вже завтра зранку."
    assert strip_source_footer(news + "\n" + long_line, "shakhtar") == news + "\n" + long_line


async def test_collected_news_is_stored_without_the_source_ending(desk):
    post_id = await desk.collect("spectator_sports", 10, "Новина: " + LONG + "\n\n🥇 SPECTATOR SPORTS")
    stored = (await desk.s.posts.get(OWNER, post_id))["original_text"]
    assert "SPECTATOR" not in stored and stored.startswith("Новина:")
    photo = [MediaItem("photo", 10, lambda: b"jpg")]
    again = await desk.s.pipeline.collect(Candidate("spectator_sports", 10, "Новина: " + LONG + "\n\n🥇 SPECTATOR SPORTS", photo), OWNER)
    assert again.status == "seen", "the same message is recognised as it arrived"


async def test_a_channel_repeating_a_story_is_not_another_source(desk):
    post_id = await desk.collect("chan", 10, "Новина: " + LONG)
    await desk.collect("chan", 20, "Ще раз: " + LONG)
    assert (await desk.s.posts.get(OWNER, post_id))["mentions"] == 1
    await desk.collect("other", 30, "Інший канал: " + LONG)
    await desk.collect("third", 40, "Третій канал: " + LONG)
    assert (await desk.s.posts.get(OWNER, post_id))["mentions"] == 3, "each other channel counts, also after a copy"


async def test_an_offer_collected_before_the_cleaning_shows_no_signature(desk):
    post_id = await desk.s.posts.create(
        OWNER, source="spectator_sports", source_message_id=1, original_text="Новина: " + LONG + "\n🥇 SPECTATOR SPORTS", status="candidate"
    )
    await desk.s.curator.tick(OWNER, force=True)
    assert (await desk.s.posts.proposal(OWNER))["id"] == post_id
    assert "SPECTATOR SPORTS" not in desk.chat.last.text


# ---- the logo goes on by itself, the post is seen before it goes out -------------------------------------------


@pytest.fixture
def branded(desk):
    """A workspace with a logo; Telegram edits the card photo in place."""
    from test_bot_screens import png

    async def branding(user_id):
        return png((40, 20), transparent=False), None

    async def download(file_id):
        return png((400, 300), transparent=False)

    async def edit_message_media(media, chat_id, message_id, reply_markup=None, **kwargs):
        message = desk.chat.messages[message_id]
        message.photo = [SimpleNamespace(file_id=f"LOGO{message_id}")]
        return message

    desk.s.actions.images = SimpleNamespace(branding=branding)
    desk.s.actions.media = SimpleNamespace(download=download)
    desk.chat.edit_message_media = edit_message_media
    return desk


async def _approved(desk) -> int:
    await desk.collect("chan", 10, "Новина: " + LONG)
    await desk.s.curator.tick(OWNER, force=True)
    post_id = (await desk.s.posts.proposal(OWNER))["id"]
    await desk.me.press(f"cpa:{post_id}")
    return post_id


async def test_an_approved_post_gets_the_logo_without_any_ai(branded):
    post_id = await _approved(branded)
    media = await branded.s.posts.media(post_id)
    assert [m["edited_file_id"] for m in media] == [f"LOGO{(await branded.s.posts.card(post_id))['message_id']}"]
    assert branded.s.editor.calls == 1, "only the text rewrite was paid for"


async def test_a_post_whose_logo_failed_is_not_published_by_itself(branded):
    await branded.s.workspace.set_setting(OWNER, "publish_mode", "auto")

    async def broken(file_id):
        raise RuntimeError("Telegram is down")

    branded.s.actions.media = SimpleNamespace(download=broken)
    post_id = await _approved(branded)
    assert branded.s.sender.sent == [] and (await branded.s.posts.get(OWNER, post_id))["status"] == "ready"


async def test_publishing_shows_the_post_as_the_channel_will_see_it(branded):
    target = (await branded.s.workspace.list_targets(OWNER))[0]
    await branded.s.workspace.update_target(OWNER, target["id"], signature_html="<b>Мій канал</b>")
    post_id = await _approved(branded)
    card = await branded.s.posts.card(post_id)

    photos_sent = []
    send_photo = branded.chat.send_photo

    async def recording_send_photo(chat_id, photo, **kwargs):
        photos_sent.append(photo)
        return await send_photo(chat_id, photo, **kwargs)

    branded.chat.send_photo = recording_send_photo
    await branded.me.press(f"pub:{post_id}")
    preview = branded.chat.last
    assert preview.message_id != card["message_id"] and photos_sent == [f"LOGO{card['message_id']}"], "the photo with the logo"
    assert "Мій канал" in preview.caption and "Пропозиція" not in preview.caption and "оцінка AI" not in preview.caption
    assert set(branded.chat.buttons(preview)) == {f"pubok:{post_id}", f"pvx:{post_id}"} and branded.s.sender.sent == []

    await branded.me.press(f"pvx:{post_id}", preview)
    assert preview.message_id not in branded.chat.messages and card["message_id"] in branded.chat.messages

    await branded.me.press(f"pub:{post_id}")
    preview = branded.chat.last
    await branded.me.press(f"pubok:{post_id}", preview)
    assert branded.s.sender.sent and preview.message_id not in branded.chat.messages


async def test_a_video_too_big_for_a_bot_does_not_block_the_next_news(desk, monkeypatch):
    monkeypatch.setattr("app.services.curator.FILE_UPLOAD_LIMIT", 3)

    async def big():
        return b"0123456789"

    async def fetch_media(source, message_ids):
        if source == "chan":
            return [MediaItem("video", message_ids[0], big)]
        return [MediaItem("photo", message_ids[0], lambda: _jpg())]

    async def _jpg():
        return b"jpg"

    desk.s.curator.reader = SimpleNamespace(fetch_media=fetch_media)
    huge = await desk.s.pipeline.collect(
        Candidate("chan", 10, "Відео з матчу: " + LONG, [MediaItem("video", 10, big)], source_ref={"message_ids": [10]}), OWNER
    )
    await desk.s.posts.db.execute("UPDATE news SET mentions=5 WHERE id=?", (huge.post_id,))  # the best one
    fine = await desk.collect("other", 20, OTHER)
    assert await desk.s.curator.tick(OWNER) == "offered"
    assert (await desk.s.posts.get(OWNER, huge.post_id))["status"] == "rejected"
    assert (await desk.s.posts.proposal(OWNER))["id"] == fine


async def test_a_card_telegram_refuses_is_set_aside_and_the_next_is_offered(desk):
    from telegram.error import NetworkError

    first = await desk.collect("chan", 10, "Новина: " + LONG)
    await desk.s.posts.db.execute("UPDATE news SET mentions=5 WHERE id=?", (first,))  # the best one
    second = await desk.collect("other", 20, OTHER)
    send_photo, calls = desk.chat.send_photo, []

    async def refuse_once(chat_id, photo, **kwargs):
        calls.append(photo)
        if len(calls) == 1:
            raise NetworkError("Request Entity Too Large")
        return await send_photo(chat_id, photo, **kwargs)

    desk.chat.send_photo = refuse_once
    assert await desk.s.curator.tick(OWNER) == "offered"
    assert (await desk.s.posts.get(OWNER, first))["status"] == "rejected"
    assert (await desk.s.posts.proposal(OWNER))["id"] == second
    assert await desk.s.curator.tick(OWNER) == "waiting", "the person is not paused for the news' fault"


async def test_a_photo_in_another_channels_card_is_cut_out_even_without_a_logo(desk):
    """The source's card (its logo, a bookmaker banner, a label) is cut off for free, before anything else."""
    import io

    from PIL import Image
    from test_imaging_frames import card, jpeg

    async def download(file_id):
        return jpeg(card())

    async def edit_message_media(media, chat_id, message_id, reply_markup=None, **kwargs):
        message = desk.chat.messages[message_id]
        message.photo = [SimpleNamespace(file_id=f"CUT{message_id}")]
        return message

    uploaded = []
    replace_media = desk.s.cards.replace_media

    async def recording_replace_media(user_id, post_id, replacements):
        uploaded.extend(replacements.values())
        return await replace_media(user_id, post_id, replacements)

    desk.s.actions.media = SimpleNamespace(download=download)
    desk.chat.edit_message_media = edit_message_media
    desk.s.cards.replace_media = recording_replace_media
    post_id = await _approved(desk)
    assert [Image.open(io.BytesIO(data)).size[0] < 1000 for data in uploaded] == [True], "only the photo, not the 1080 px card"
    assert (await desk.s.posts.media(post_id))[0]["edited_file_id"].startswith("CUT")
    assert desk.s.editor.calls == 1, "no AI for the photo"
