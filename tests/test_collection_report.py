"""The collection summary: a quiet channel must be distinguishable from a broken one."""

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.core.health import HealthRegistry
from app.services.collection_report import NO_CREDITS_NOTICE, CollectionReport, ai_problem

NO_CREDITS = "Error code: 429 - {'error': {'message': 'You have no credits remaining. Add credits to continue.'}}"


def report():
    sent = []

    async def notify(text):
        sent.append(text)

    return CollectionReport(HealthRegistry(), notify), sent


def test_reasons_of_ai_errors_are_named():
    assert ai_problem(NO_CREDITS) == "no OpenAI credits"
    assert ai_problem("insufficient_quota") == "no OpenAI credits"
    assert ai_problem("Rate limit reached for gpt-5-mini") == "OpenAI rate limit"
    assert ai_problem("APITimeoutError") == "other"


async def test_summary_counts_what_came_in_and_why_it_stopped(caplog):
    r, sent = report()
    for _ in range(15):
        r.record("lateral_box1ng", "ai_error", NO_CREDITS)
    r.record("lateral_box1ng", "seen")
    r.record("web:bbc_sport", "candidate")
    r.record("web:espn", "rewritten")
    with caplog.at_level(logging.INFO):
        line = await r.flush()
    assert line == "telegram 16 (ai_error 15, seen 1); web 2 (candidate 1, rewritten 1); AI errors: no OpenAI credits 15"
    assert "Collection in the last 15 min: " + line in caplog.text
    assert r.health.get("collection")["detail"] == line
    assert sent == [NO_CREDITS_NOTICE]
    assert await r.flush() is None, "a period without candidates logs nothing"


async def test_no_credits_notice_is_sent_at_most_every_six_hours():
    r, sent = report()
    start = datetime(2026, 12, 5, 18, 0, tzinfo=UTC)
    for minutes in (0, 15, 5 * 60 + 59, 6 * 60, 6 * 60 + 15):
        r.record("chan", "ai_error", NO_CREDITS)
        await r.flush(start + timedelta(minutes=minutes))
    assert len(sent) == 2


async def test_other_ai_errors_do_not_alarm_the_owner():
    r, sent = report()
    r.record("chan", "ai_error", "APITimeoutError: timed out")
    r.record("chan", "rejected", "weak")
    assert "AI errors: other 1" in await r.flush()
    assert sent == []


async def test_pipeline_reports_every_outcome(repos):
    from app.core.config import Settings
    from app.services.pipeline import Candidate, Pipeline

    workspace, posts, _ = repos
    settings = Settings(_env_file=None, telegram_bot_token="1:x", admin_user_id=1001)

    class Broken:
        async def rewrite(self, *args, **kwargs):
            raise RuntimeError(NO_CREDITS)

    r, _ = report()
    pipeline = Pipeline(settings, posts, workspace, Broken(), r)
    await workspace.set_setting(1001, "require_media", False)
    text = "Клуб офіційно оголосив про підписання нового захисника на п'ять років"
    post_id = (await pipeline.collect(Candidate("chan", 1, text), 1001)).post_id
    assert (await pipeline.collect(Candidate("chan", 1, text), 1001)).status == "seen"
    assert (await pipeline.collect(Candidate("web:bbc", 2, "інший текст новини достатньої довжини"), 1001)).status == "candidate"
    assert (await pipeline.develop(1001, post_id, approved=True)).status == "ai_error"
    assert r.summary() == "telegram 3 (candidate 1, ai_error 1, seen 1); web 1 (candidate 1); AI errors: no OpenAI credits 1"


async def test_site_collection_says_when_it_is_off_everywhere(repos, caplog):
    from app.core.config import Settings
    from app.services.sources.web import WebDiscovery

    workspace, posts, _ = repos
    health = HealthRegistry()
    web = WebDiscovery(Settings(_env_file=None, telegram_bot_token="1:x"), workspace, posts, None, None, health)
    with caplog.at_level(logging.INFO):
        assert await web.run_once() == {}
    assert "Web discovery: news from sites are off in every workspace" in caplog.text
    assert health.get("web_discovery")["detail"] == "off in every workspace"
    await web.close()


async def test_site_collection_reports_each_cycle(repos, caplog, monkeypatch):
    from app.core.config import Settings
    from app.services.sources.web import FEEDS, WebDiscovery

    workspace, posts, _ = repos
    await workspace.set_setting(1001, "web_sources_enabled", True)
    await workspace.set_setting(1001, "web_min_score", 80)
    health = HealthRegistry()
    web = WebDiscovery(Settings(_env_file=None, telegram_bot_token="1:x"), workspace, posts, None, None, health)

    async def ranked(limit=10):
        web._unavailable = {FEEDS[0][0]}
        return [(SimpleNamespace(items=[]), 71.4)]

    monkeypatch.setattr(web, "ranked", ranked)
    with caplog.at_level(logging.INFO):
        await web.run_once()
    expected = f"Web discovery: 1 stories from {len(FEEDS) - 1}/{len(FEEDS)} feeds, best score 71; user 1001: nothing scores 80+"
    assert expected in caplog.text
    await web.close()
