from dataclasses import dataclass

import pytest

from app.core.config import Settings
from app.services.ai.editor import RewriteResult
from app.services.pipeline import Candidate, MediaItem, Pipeline

OWNER = 1001


async def test_targets_sources_and_routing(repos):
    workspace, _, _ = repos
    main = await workspace.add_target(OWNER, "https://t.me/main_channel", "Main")
    second = await workspace.add_target(OWNER, "-1001234567890", "Second")
    assert (await workspace.default_target(OWNER))["id"] == main
    name = await workspace.add_source(OWNER, "@Source_One", second)
    assert name == "source_one"
    routed = await workspace.resolve_target(OWNER, source="source_one")
    assert routed["id"] == second
    assert (await workspace.resolve_target(OWNER, source="unknown"))["id"] == main
    assert (await workspace.resolve_target(OWNER, source="source_one", target_id=main))["id"] == main
    await workspace.add_source(OWNER, "unrouted_src")  # no explicit route -> counted under the default channel
    counts = {t["id"]: t["source_count"] for t in await workspace.list_targets(OWNER)}
    assert counts == {main: 1, second: 1}
    await workspace.delete_source(OWNER, next(s["id"] for s in await workspace.list_sources(OWNER) if s["username"] == "unrouted_src"))
    await workspace.delete_target(OWNER, main)
    assert (await workspace.default_target(OWNER))["id"] == second
    assert await workspace.all_active_sources() == {"source_one": [OWNER]}
    with pytest.raises(ValueError):
        await workspace.add_source(OWNER, "https://t.me/+private")


async def test_settings_validation_and_cache(repos):
    workspace, _, _ = repos
    await workspace.set_setting(OWNER, "quota_day", 99)
    await workspace.set_setting(OWNER, "publish_mode", "auto")
    ws = await workspace.settings(OWNER)
    assert ws.quotas["day"] == 20 and ws.publish_auto
    with pytest.raises(ValueError):
        await workspace.set_setting(OWNER, "publish_mode", "sometimes")
    with pytest.raises(KeyError):
        await workspace.set_setting(OWNER, "admin", "1")


async def test_authorization(repos):
    workspace, _, _ = repos
    assert await workspace.is_authorized(OWNER)
    assert not await workspace.is_authorized(5)
    await workspace.add_user(5, "Ann")
    assert await workspace.is_authorized(5)
    await workspace.set_user_active(5, False)
    assert not await workspace.is_authorized(5)
    await workspace.set_user_active(OWNER, False)  # owner can never be disabled
    assert await workspace.is_authorized(OWNER)


@dataclass
class FakeEditor:
    result: RewriteResult
    calls: int = 0

    async def rewrite(self, user_id, text, source, **_):
        self.calls += 1
        return self.result


def _media():
    async def load():
        return b"jpeg"

    return [MediaItem("photo", 1, load)]


async def test_collecting_costs_no_ai_and_counts_mentions(repos):
    workspace, posts, _ = repos
    settings = Settings(telegram_bot_token="1:x", admin_user_id=OWNER)
    editor = FakeEditor(RewriteResult(True, 88, "<b>🔥 Готово</b>\n\nДеталі.", "ok"))
    pipeline = Pipeline(settings, posts, workspace, editor)

    text = "Клуб офіційно оголосив про підписання нового захисника на п'ять років"
    outcome = await pipeline.collect(Candidate("chan", 10, text, _media(), source_ref={"message_ids": [10, 11]}), OWNER)
    assert outcome.status == "candidate"
    assert (await pipeline.collect(Candidate("chan", 10, text, _media()), OWNER)).status == "seen"
    near = "Клуб оголосив офіційно про підписання захисника на п'ять років контракту"
    assert (await pipeline.collect(Candidate("other", 11, near, _media()), OWNER)).status == "duplicate"
    post = await posts.get(OWNER, outcome.post_id)
    assert post["mentions"] == 2, "a story told by two channels counts twice"
    assert await posts.source_ref(outcome.post_id) == {"message_ids": [10, 11], "media": 1}
    assert (await pipeline.collect(Candidate("chan", 12, "Деталі на https://bet.example", _media()), OWNER)).status == "advertising"
    assert (await pipeline.collect(Candidate("chan", 13, "коротко", _media()), OWNER)).status == "raw"
    no_media = Candidate("chan", 14, "Новий текст без медіа, але достатньо довгий для обробки", [])
    assert (await pipeline.collect(no_media, OWNER)).status == "no_media"
    web = Candidate("web:bbc", 15, "Новина з сайту без картинки, вона з’явиться після схвалення", [])
    assert (await pipeline.collect(web, OWNER)).status == "candidate", "a web picture is made after approval"
    assert editor.calls == 0, "collecting never pays for AI"

    await workspace.set_setting(OWNER, "processing_paused", True)
    assert (
        await pipeline.collect(Candidate("chan", 16, "Ще одна довга новина для перевірки паузи збору", _media()), OWNER)
    ).status == "paused"


async def test_developing_pays_once_and_respects_the_person(repos):
    workspace, posts, _ = repos
    settings = Settings(telegram_bot_token="1:x", admin_user_id=OWNER)
    editor = FakeEditor(RewriteResult(False, 30, "<b>Текст</b> новини", "weak"))
    pipeline = Pipeline(settings, posts, workspace, editor)
    post_id = (
        await pipeline.collect(Candidate("chan", 1, "Довга новина про трансфер нападника в англійський клуб", _media()), OWNER)
    ).post_id

    assert (await pipeline.develop(OWNER, post_id, approved=False)).status == "rejected", "the autopilot trusts the AI's doubts"
    assert (await pipeline.develop(OWNER, post_id, approved=True)).status == "rewritten", "a person's yes overrides them"
    assert (await posts.get(OWNER, post_id))["rewritten_text"] == "<b>Текст</b> новини" and editor.calls == 2

    class Broke:
        async def rewrite(self, *args, **kwargs):
            raise RuntimeError("You have no credits remaining")

    pipeline.editor = Broke()
    outcome = await pipeline.develop(OWNER, post_id, approved=True)
    assert outcome.status == "ai_error" and "no credits" in outcome.reason
