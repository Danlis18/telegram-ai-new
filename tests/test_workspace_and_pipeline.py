from dataclasses import dataclass

import pytest

from app.core.config import Settings
from app.services.ai.editor import RewriteResult
from app.services.pipeline import Candidate, MediaItem, Pipeline
from app.services.policy import QuotaPolicy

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


class FakeActions:
    def __init__(self):
        self.delivered = []

    async def deliver_ready(self, user_id, post_id, candidate):
        self.delivered.append(post_id)


def _media():
    async def load():
        return b"jpeg"

    return [MediaItem("photo", 1, load)]


async def test_pipeline_gates_and_ai(repos, monkeypatch):
    workspace, posts, _ = repos
    settings = Settings(telegram_bot_token="1:x", admin_user_id=OWNER)
    quotas = QuotaPolicy(posts, settings.tz)

    async def always_allowed(*args, **kwargs):
        from app.services.policy import QuotaDecision

        return QuotaDecision(True, "day")

    monkeypatch.setattr(quotas, "check", always_allowed)
    editor = FakeEditor(RewriteResult(True, 88, "<b>🔥 Готово</b>\n\nДеталі.", "ok"))
    actions = FakeActions()
    pipeline = Pipeline(settings, posts, workspace, quotas, editor, None, actions)

    text = "Клуб офіційно оголосив про підписання нового захисника на п'ять років"
    outcome = await pipeline.process(Candidate("chan", 10, text, _media()), OWNER)
    assert outcome.status == "ready" and actions.delivered == [outcome.post_id]
    assert (await pipeline.process(Candidate("chan", 10, text, _media()), OWNER)).status == "seen"
    near = "Клуб оголосив офіційно про підписання захисника на п'ять років контракту"
    assert (await pipeline.process(Candidate("other", 11, near, _media()), OWNER)).status == "duplicate"
    assert (await pipeline.process(Candidate("chan", 12, "Деталі на https://bet.example", _media()), OWNER)).status == "advertising"
    assert (await pipeline.process(Candidate("chan", 13, "коротко", _media()), OWNER)).status == "raw"
    assert (
        await pipeline.process(Candidate("chan", 14, "Новий текст без медіа, але достатньо довгий для обробки", []), OWNER)
    ).status == "no_media"
    assert editor.calls == 1  # AI was paid only for the first real candidate

    editor.result = RewriteResult(False, 30, "", "weak")
    outcome = await pipeline.process(Candidate("chan", 15, "Зовсім інша історія про тенісний турнір у Мадриді та фінал", _media()), OWNER)
    assert outcome.status == "rejected"
