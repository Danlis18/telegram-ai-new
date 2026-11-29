import asyncio
from datetime import timedelta

import pytest
from telegram.error import BadRequest, RetryAfter

from app.core.config import Settings
from app.core.timeutil import utc_now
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
    when = await service.schedule(OWNER, first, utc_now() + timedelta(hours=2))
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
