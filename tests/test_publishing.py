import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from telegram.error import BadRequest, RetryAfter

from app.core.config import Settings
from app.core.timeutil import to_db, utc_now
from app.services.publishing.senders import WriteForbidden
from app.services.publishing.service import PublishingService

OWNER = 1001


class FakeSender:
    def __init__(self, via, *, online=True, error=None):
        self.via, self.online, self.configured, self.error = via, online, online, error
        self.calls = []

    async def ensure_online(self):
        return self.online

    async def send(self, ref, text, media):
        self.calls.append((ref, text, media))
        await asyncio.sleep(0)
        if self.error:
            raise self.error
        return [len(self.calls)]


@pytest.fixture
def settings():
    return Settings(telegram_bot_token="1:x", admin_user_id=OWNER)


async def _ready_post(workspace, posts, text="<b>Новина</b>"):
    await workspace.add_target(OWNER, "@main", "Main")
    await workspace.update_target(OWNER, (await workspace.default_target(OWNER))["id"], signature_html="<b>Підпис</b>")
    post_id = await posts.create(OWNER, source="src", source_message_id=1, original_text=text, status="ready")
    await posts.update(OWNER, post_id, rewritten_text=text)
    return post_id


async def test_publish_once_even_when_clicked_twice(repos, settings):
    workspace, posts, _ = repos
    post_id = await _ready_post(workspace, posts)
    bot, premium = FakeSender("bot"), FakeSender("premium")
    service = PublishingService(settings, posts, workspace, bot, premium)
    first, second = await asyncio.gather(service.publish(OWNER, post_id), service.publish(OWNER, post_id))
    assert sum(o.ok and not o.already for o in (first, second)) == 1
    assert len(premium.calls) == 1 and not bot.calls
    ref, text, _ = premium.calls[0]
    assert ref == "@main" and text.endswith("<b>Підпис</b>")
    row = await posts.get(OWNER, post_id)
    assert row["status"] == "published" and row["published_via"] == "premium"


async def test_an_older_post_goes_out_without_the_gambling_notice(repos, settings):
    workspace, posts, _ = repos
    text = "<b>Новина</b>\n\nДеталі матчу.\n\n<i>Участь в азартних іграх може викликати ігрову залежність. Ліцензія КРАІЛ №1.</i>"
    post_id = await _ready_post(workspace, posts, text)
    premium = FakeSender("premium")
    await PublishingService(settings, posts, workspace, FakeSender("bot"), premium).publish(OWNER, post_id)
    _, sent, _ = premium.calls[0]
    assert sent.startswith("<b>Новина</b>\n\nДеталі матчу.") and "залежність" not in sent and "<i>" not in sent


async def test_falls_back_to_bot_when_premium_cannot_write(repos, settings):
    workspace, posts, _ = repos
    post_id = await _ready_post(workspace, posts)
    bot, premium = FakeSender("bot"), FakeSender("premium", error=WriteForbidden("no rights"))
    outcome = await PublishingService(settings, posts, workspace, bot, premium).publish(OWNER, post_id)
    assert outcome.ok and outcome.via == "bot" and len(bot.calls) == 1


async def test_transient_error_is_rescheduled_permanent_fails(repos, settings):
    workspace, posts, _ = repos
    post_id = await _ready_post(workspace, posts)
    service = PublishingService(settings, posts, workspace, FakeSender("bot", error=RetryAfter(60)), FakeSender("p", online=False))
    outcome = await service.publish(OWNER, post_id)
    assert not outcome.ok and outcome.retry_at is not None
    assert (await posts.get(OWNER, post_id))["status"] == "scheduled"

    other = await posts.create(OWNER, source="src", source_message_id=2, original_text="інший", status="ready")
    service.bot_sender = FakeSender("bot", error=BadRequest("chat not found"))
    outcome = await service.publish(OWNER, other)
    assert not outcome.ok and outcome.retry_at is None
    row = await posts.get(OWNER, other)
    assert row["status"] == "failed" and "chat not found" in row["last_error"].lower()


async def test_no_target_fails_cleanly(repos, settings):
    workspace, posts, _ = repos
    post_id = await posts.create(OWNER, source="src", source_message_id=1, original_text="x", status="ready")
    outcome = await PublishingService(settings, posts, workspace, FakeSender("bot"), FakeSender("p")).publish(OWNER, post_id)
    assert not outcome.ok and (await posts.get(OWNER, post_id))["status"] == "failed"


async def test_schedule_and_queue_slots(repos, settings):
    workspace, posts, _ = repos
    first = await _ready_post(workspace, posts, "перший")
    service = PublishingService(settings, posts, workspace, FakeSender("bot"), FakeSender("p", online=False))
    with pytest.raises(ValueError):
        await service.schedule(OWNER, first, utc_now() - timedelta(minutes=1))
    when = await service.schedule(OWNER, first, utc_now() + timedelta(minutes=20))
    assert (await posts.get(OWNER, first))["status"] == "scheduled"
    second = await posts.create(OWNER, source="src", source_message_id=2, original_text="другий", status="ready")
    slot = await service.next_slot(OWNER, await posts.get(OWNER, second))
    assert slot > when  # queued after the already planned post
    await service.unschedule(OWNER, first)
    assert (await posts.get(OWNER, first))["status"] == "ready"


async def test_interrupted_publications_are_not_retried(repos):
    _, posts, _ = repos
    post_id = await posts.create(OWNER, source="s", source_message_id=1, original_text="x", status="ready")
    assert await posts.claim(OWNER, post_id)
    assert await posts.recover_interrupted() == 1
    assert (await posts.get(OWNER, post_id))["status"] == "failed"


async def test_queue_uses_the_first_free_gap_of_the_same_channel(repos):
    """Before: one post planned for next week moved the whole queue behind it."""
    workspace, posts, _ = repos
    await workspace.add_target(OWNER, "@main", "Main")
    other = await workspace.add_target(OWNER, "@other", "Other")
    for key in ("morning", "day", "evening"):
        await workspace.set_setting(OWNER, f"quota_delay_{key}", 60)
    service = PublishingService(Settings(telegram_bot_token="1:x"), posts, workspace, FakeSender("bot"), FakeSender("p", online=False))
    now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)

    async def plan(hours, target_id=None):
        post_id = await posts.create(OWNER, source="s", source_message_id=1, original_text=f"{hours} {target_id}", status="scheduled")
        await posts.update(OWNER, post_id, scheduled_at=to_db(now + timedelta(hours=hours)), target_id=target_id)
        return post_id

    async def slot(post=None):
        return (await service.next_slot(OWNER, post or {"source": "s"}, now) - now).total_seconds() / 3600

    assert await slot() == 0
    await plan(24 * 7)
    assert await slot() == 0, "a post of next week does not hold the queue"
    await plan(0.5, target_id=other)
    assert await slot() == 0, "another channel does not matter"
    first = await plan(0.5)
    assert await slot() == 1.5
    await plan(5)
    assert await slot() == 1.5, "the gap before the next post is used"
    await plan(2.2)
    assert await slot() == 3.2, "a gap too narrow for the interval on both sides is skipped"
    assert await slot({"id": first, "source": "s"}) == 0, "a post does not wait for itself"
    sent = await posts.create(OWNER, source="s", source_message_id=2, original_text="sent", status="published")
    await posts.update(OWNER, sent, published_at=to_db(now - timedelta(minutes=45)), published_target="@main")
    assert await slot({"id": first, "source": "s"}) == 0.25


def _string_session() -> str:
    from telethon.crypto import AuthKey
    from telethon.sessions import StringSession

    session = StringSession()
    session.set_dc(2, "149.154.167.51", 443)
    session.auth_key = AuthKey(bytes(256))
    return session.save()


async def test_premium_account_can_be_connected_with_a_string_session():
    from app.core.health import HealthRegistry
    from app.services.publishing.senders import PremiumSender

    publisher, reader = _string_session(), _string_session() + "x"

    def sender(**env):
        settings = Settings(_env_file=None, telegram_bot_token="1:x", **env)
        return PremiumSender(settings, HealthRegistry(), None)

    assert not sender().configured
    connected = sender(telegram_publisher_session=publisher, telegram_api_id=1, telegram_api_hash="h", telegram_session=reader)
    assert connected.configured and type(connected._build()).__module__.startswith("telethon")

    same = sender(telegram_publisher_session=publisher, telegram_api_id=1, telegram_api_hash="h", telegram_session=publisher)
    with pytest.raises(RuntimeError, match="same as TELEGRAM_SESSION"):
        same._build()
    with pytest.raises(RuntimeError, match="needs TELEGRAM_API_ID"):
        sender(telegram_publisher_session=publisher)._build()


async def test_a_failed_premium_start_is_reported_without_the_session(monkeypatch):
    from app.core.health import HealthRegistry
    from app.services.publishing import senders

    publisher = _string_session()
    health = HealthRegistry()
    settings = Settings(_env_file=None, telegram_bot_token="1:x", telegram_publisher_session=publisher, telegram_session=publisher)
    monkeypatch.setattr(senders.log, "exception", lambda *a, **k: None)
    sender = senders.PremiumSender(settings, health, None)
    await sender.start()
    state = health.get("premium_publisher")
    assert not sender.online and state["status"] == "error" and "separate session" in state["detail"]
    assert publisher not in str(state) and publisher not in sender.error
