from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from app.db.workspace import WorkspaceSettings
from app.services.policy import (
    QuotaPolicy,
    advertising_reason,
    current_period,
    dedupe_key,
    is_near_duplicate,
    is_russia_related,
    strip_timezone_labels,
)
from app.services.sources.web import WebItem, cluster_items, parse_feed

KYIV = ZoneInfo("Europe/Kyiv")


def test_filters():
    assert advertising_reason("Ставки тут #реклама") == "advertising hashtag"
    assert advertising_reason("Деталі на https://example.com") == "external link"
    assert advertising_reason("Звичайна новина без посилань") is None
    assert is_russia_related("Зеніт підписав гравця") is False  # cyrillic club names are caught by AI, latin by regex
    assert is_russia_related("Russian league club Zenit")
    assert strip_timezone_labels("Початок о 22:00 (МСК)") == "Початок о 22:00"


def test_near_duplicates():
    first = "Реал Мадрид оголосив про підписання нового захисника за 50 мільйонів євро"
    second = "Мадридський Реал оголосив підписання захисника, сума — 50 мільйонів євро"
    other = "Теніс: Світоліна вийшла у півфінал турніру в Римі після перемоги"
    keys = [dedupe_key(first)]
    assert is_near_duplicate(second, keys)
    assert not is_near_duplicate(other, keys)


def test_periods():
    assert current_period(KYIV, datetime(2026, 5, 1, 7, 0, tzinfo=UTC)) == "morning"  # 10:00 Kyiv
    assert current_period(KYIV, datetime(2026, 5, 1, 10, 0, tzinfo=UTC)) == "day"  # 13:00 Kyiv
    assert current_period(KYIV, datetime(2026, 5, 1, 0, 30, tzinfo=UTC)) is None  # 03:30 Kyiv


async def test_quota_and_cooldown(repos):
    _, posts, _ = repos
    policy = QuotaPolicy(posts, KYIV)
    ws = WorkspaceSettings()
    ws.quotas["day"] = 2
    ws.delays["day"] = 60
    now = datetime.now(UTC)
    local = now.astimezone(KYIV)
    if current_period(KYIV, now) != "day":
        now = datetime.combine(local.date(), datetime.min.time(), tzinfo=KYIV).replace(hour=13).astimezone(UTC)
    assert (await policy.check(1001, ws, now=now)).allowed
    post_id = await posts.create(1001, source="chan", source_message_id=1, original_text="a", status="ready")
    await posts.db.execute(
        "UPDATE news SET created_at=? WHERE id=?", ((now - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S"), post_id)
    )
    decision = await policy.check(1001, ws, now=now)
    assert not decision.allowed and decision.reason == "cooldown" and decision.wait_minutes > 0
    assert (await policy.check(1001, ws, check_cooldown=False, now=now)).allowed


def test_feed_parsing_and_clustering():
    rss = b"""<rss><channel>
      <item><title>Arsenal sign new striker in record deal</title><link>https://a/1</link>
        <description>Arsenal confirmed the signing.</description><pubDate>Mon, 01 Jun 2026 10:00:00 GMT</pubDate></item>
      <item><title>Quiz: name the champions</title><link>https://a/2</link></item>
    </channel></rss>"""
    items = parse_feed(rss, "Feed", 1.0)
    assert [i.url for i in items] == ["https://a/1", "https://a/2"]
    now = datetime(2026, 6, 1, 11, tzinfo=UTC)
    twin = WebItem("Other", "https://b/1", "Arsenal sign striker in record transfer deal", "", now, 0.9)
    clusters = cluster_items([*items, twin])
    assert any(len(c.items) == 2 for c in clusters)
