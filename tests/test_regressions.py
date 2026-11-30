"""One test per defect found after the platform rebuild. Each must fail on the code that had the defect."""

import asyncio
import hashlib
import re
import sqlite3
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut

from app.bot.cards import CardService
from app.core import config as config_module
from app.core.config import Settings, resolve_database_path
from app.core.health import ERROR, HealthRegistry
from app.core.timeutil import utc_now
from app.db import Database, migrate
from app.services import policy
from app.services.actions import ActionError, PostActions
from app.services.pipeline import Candidate, MediaItem
from app.services.publishing.senders import BotSender, OutgoingMedia, PremiumSender, WriteForbidden
from app.services.publishing.service import PublishingService, PublishScheduler
from app.services.sources.fixtures import DailyFixtures, Fixture
from app.services.sources.telegram import TelegramReader

OWNER = 1001
TOKEN = "123456:TEST-token"


def make_settings(**values) -> Settings:
    return Settings(_env_file=None, telegram_bot_token=TOKEN, admin_user_id=OWNER, **values)


class Sender:
    def __init__(self, via="bot", *, configured=True, online=True, errors=()):
        self.via, self.configured, self.online, self.errors = via, configured, online, list(errors)
        self.calls = 0

    async def ensure_online(self):
        return self.online

    async def send(self, ref, text, media):
        self.calls += 1
        await asyncio.sleep(0)
        if self.errors:
            raise self.errors.pop(0)
        return [self.calls]


NO_PREMIUM = {"configured": False, "online": False}


def caused(error: Exception, cause: Exception) -> Exception:
    error.__cause__ = cause
    return error


async def new_post(workspace, posts, text="<b>Новина</b>", status="ready"):
    if not await workspace.list_targets(OWNER):
        await workspace.add_target(OWNER, "@main", "Main")
    post_id = await posts.create(OWNER, source="src", source_message_id=1, original_text=text, status=status)
    await posts.update(OWNER, post_id, rewritten_text=text)
    return post_id


# ---- publishing: no duplicates ----------------------------------------------------------------------


@pytest.mark.parametrize("error", [TimedOut(), caused(NetworkError("lost"), httpx.ReadError("reset")), ConnectionResetError("reset")])
async def test_lost_response_is_never_retried(repos, error):
    workspace, posts, _ = repos
    post_id = await new_post(workspace, posts)
    sender = Sender(errors=[error])
    service = PublishingService(make_settings(), posts, workspace, sender, Sender(**NO_PREMIUM))
    outcome = await service.publish(OWNER, post_id)
    row = await posts.get(OWNER, post_id)
    assert outcome.retry_at is None and row["status"] == "failed" and sender.calls == 1
    assert "Перевір канал" in row["last_error"]
    assert not await posts.due(utc_now() + timedelta(days=1))


@pytest.mark.parametrize(
    "error, wait",
    [(caused(NetworkError("x"), httpx.ConnectError("x")), 60), (caused(TimedOut(), httpx.PoolTimeout("x")), 60), (RetryAfter(2000), 2000)],
)
async def test_failure_before_sending_is_retried_with_the_full_delay(repos, error, wait):
    workspace, posts, _ = repos
    post_id = await new_post(workspace, posts)
    service = PublishingService(make_settings(), posts, workspace, Sender(errors=[error]), Sender(**NO_PREMIUM))
    outcome = await service.publish(OWNER, post_id)
    assert outcome.retry_at is not None
    assert abs((outcome.retry_at - utc_now()).total_seconds() - wait) < 5


async def test_refusal_is_permanent(repos):
    workspace, posts, _ = repos
    post_id = await new_post(workspace, posts)
    service = PublishingService(make_settings(), posts, workspace, Sender(errors=[BadRequest("Chat not found")]), Sender(**NO_PREMIUM))
    outcome = await service.publish(OWNER, post_id)
    assert outcome.retry_at is None and "Chat not found" in outcome.error
    assert (await posts.get(OWNER, post_id))["status"] == "failed"


class PartialBot:
    def __init__(self):
        self.photos = 0

    async def send_photo(self, *args, **kwargs):
        self.photos += 1
        return SimpleNamespace(message_id=77)

    async def send_message(self, *args, **kwargs):
        raise RetryAfter(5)


async def test_partially_published_post_is_not_sent_again(repos):
    workspace, posts, _ = repos
    post_id = await new_post(workspace, posts, "слово " * 400)
    await posts.replace_media(post_id, [{"media_type": "photo", "original_file_id": "F"}])
    bot = PartialBot()
    service = PublishingService(make_settings(), posts, workspace, BotSender(bot), Sender(**NO_PREMIUM))
    await service.publish(OWNER, post_id)
    for row in await posts.due(utc_now() + timedelta(days=1)):
        await service.publish(OWNER, row["id"])
    row = await posts.get(OWNER, post_id)
    assert bot.photos == 1 and row["status"] == "failed" and row["published_message_ids"] == "[77]"


class PremiumClient:
    def __init__(self):
        self.files = 0

    def is_connected(self):
        return True

    async def get_entity(self, ref):
        return ref

    async def send_file(self, *args, **kwargs):
        self.files += 1
        return SimpleNamespace(id=5)

    async def send_message(self, *args, **kwargs):
        raise RuntimeError("You can't write in this chat")


async def test_partial_premium_post_does_not_fall_back_to_the_bot(repos):
    workspace, posts, _ = repos
    post_id = await new_post(workspace, posts, "слово " * 1500)
    await posts.replace_media(post_id, [{"media_type": "photo", "original_file_id": "F"}])

    class Media:
        async def download(self, file_id):
            return b"jpg"

    premium = PremiumSender(make_settings(), HealthRegistry(), Media())
    premium.client, premium.online = PremiumClient(), True
    with pytest.raises(Exception) as caught:
        await premium.send("@main", "слово " * 1500, [OutgoingMedia("photo", "F")])
    assert not isinstance(caught.value, WriteForbidden)


async def test_offline_premium_is_retried_and_never_replaced_by_the_bot(repos, monkeypatch):
    workspace, posts, _ = repos
    post_id = await new_post(workspace, posts)
    monkeypatch.setenv("TELEGRAM_PUBLISHER_SESSION_FILE_B64", "c2Vzc2lvbg==")
    premium = PremiumSender(make_settings(), HealthRegistry(), None)
    starts = []

    async def start():
        starts.append(1)
        premium._last_start = __import__("time").monotonic()

    monkeypatch.setattr(premium, "start", start)
    bot = Sender()
    service = PublishingService(make_settings(), posts, workspace, bot, premium)
    outcome = await service.publish(OWNER, post_id)
    assert bot.calls == 0 and outcome.retry_at is not None and len(starts) == 1
    await premium.ensure_online()
    assert len(starts) == 1  # reconnect attempts are rate limited


async def test_scheduling_a_post_that_is_being_published_is_refused(repos):
    workspace, posts, feedback = repos
    post_id = await new_post(workspace, posts)
    release, calls = asyncio.Event(), []

    class Slow(Sender):
        async def send(self, *args):
            calls.append(1)
            await release.wait()
            return [1]

    service = PublishingService(make_settings(), posts, workspace, Slow(), Sender(**NO_PREMIUM))
    stale = await posts.get(OWNER, post_id)

    async def stale_get(user_id, pid):  # another request read the post before publication started
        return stale

    task = asyncio.create_task(service.publish(OWNER, post_id))
    await asyncio.sleep(0.05)
    original = posts.get
    posts.get = stale_get
    with pytest.raises(ValueError):
        await service.schedule(OWNER, post_id, utc_now() + timedelta(hours=1))
    actions = PostActions(make_settings(), posts, workspace, feedback, None, None, service, None, None)
    with pytest.raises(ActionError):
        await actions.reject(OWNER, post_id, "skip")
    posts.get = original
    release.set()
    await task
    assert (await posts.get(OWNER, post_id))["status"] == "published" and len(calls) == 1


async def test_scheduler_restart_does_not_touch_a_publication_in_progress(repos):
    workspace, posts, _ = repos
    post_id = await new_post(workspace, posts)
    assert await posts.claim(OWNER, post_id)
    scheduler = PublishScheduler(PublishingService(make_settings(), posts, workspace, Sender(), Sender(**NO_PREMIUM)), posts)
    task = asyncio.create_task(scheduler.run())
    await asyncio.sleep(0.05)
    task.cancel()
    assert (await posts.get(OWNER, post_id))["status"] == "publishing"


async def test_retry_button_asks_first(repos):
    from app.bot import keyboards

    buttons = [
        b.callback_data
        for row in keyboards.post_actions(
            {"id": 7, "status": "failed"}, has_photo=False, has_edited=False, multi_target=False
        ).inline_keyboard
        for b in row
    ]
    assert "pub:7" in buttons and "pubok:7" not in buttons


async def test_unconfirmed_fixtures_post_is_not_sent_twice(repos, monkeypatch):
    workspace, posts, feedback = repos
    await workspace.add_target(OWNER, "@main", "Main")
    await workspace.set_setting(OWNER, "daily_fixtures_enabled", True)
    sender = Sender(errors=[TimedOut()])
    service = PublishingService(make_settings(), posts, workspace, sender, Sender(**NO_PREMIUM))
    fixtures = DailyFixtures(make_settings(), workspace, feedback, service, None, HealthRegistry())

    async def top(now, limit=5):
        return [Fixture("1", "L", "⚽", 40, now, "A", "B")]

    async def render(items, now):
        return "post"

    monkeypatch.setattr(fixtures, "top", top)
    monkeypatch.setattr(fixtures, "render", render)
    await fixtures.run_once(utc_now())
    await fixtures.run_once(utc_now())
    assert sender.calls == 1


# ---- geo filter -------------------------------------------------------------------------------------

LEGACY_EDITORIAL = (
    r"(?iu)\b(росі(?:я|ї|єю|ю)|російськ\w*|рф\b|russia\b|russian\w*|москв\w*|збірн\w*\s+росі\w*|россия|российск\w*|сборн\w*\s+росси\w*)"
)
LEGACY_WEB = (
    r"(?iu)\b(russia|russian|россия|российск\w*|росі(?:я|ї|єю|ю)|російськ\w*|рф\b|russian premier league|russia fnl|fnl 2|zenit|"
    r"spartak(?: moscow)?|cska(?: moscow)?|lokomotiv(?: moscow)?|dynamo moscow|rubin kazan|krasnodar|rostov|akhmat|sochi)\b"
)
LEGACY_FIXTURES = (
    r"(?iu)\b(russia|russian|россия|российск\w*|росі(?:я|ї|єю|ю)|російськ\w*|рф\b|fnl(?: 2)?|zenit|spartak(?: moscow)?|cska(?: moscow)?|"
    r"lokomotiv(?: moscow)?|dynamo moscow|rubin kazan|krasnodar|rostov|akhmat|sochi|sevastopol|yalta)\b"
)
PHRASES = [
    "сборная России обыграла соперника", "сборной Россией", "Збірна Росії", "збірною Росією", "російський клуб", "Росія", "росіяни виграли",
    "россияне выиграли", "в Россию", "российский тренер", "РФ", "Москва", "московський Спартак", "московский клуб", "Russia", "Russian league",
    "FC Krasnodar", "FC Rostov", "PFC Sochi", "FNL 2", "Russia FNL", "Zenit", "Spartak Moscow", "CSKA", "Lokomotiv", "Dynamo Moscow",
    "Rubin Kazan", "Akhmat", "Sevastopol", "Yalta",
]  # fmt: skip


@pytest.mark.parametrize("phrase", PHRASES)
def test_geo_filter_blocks_everything_the_previous_release_blocked(phrase):
    if re.search(LEGACY_EDITORIAL, phrase):
        assert policy.is_russia_related(phrase), phrase
    if re.search(LEGACY_WEB, phrase) or re.search(LEGACY_FIXTURES, phrase):
        assert policy.is_blocked_geo(phrase), phrase


@pytest.mark.parametrize("phrase", ["сборная России", "россиянин забил", "росіянин забив", "в Россию"])
def test_geo_filter_word_forms(phrase):
    assert policy.is_russia_related(phrase)


@pytest.mark.parametrize("phrase", ["Паоло Россі", "Валентино Росси выиграл", "CSKA Sofia", "Spartak Trnava", "Севастополь"])
def test_geo_filter_does_not_block_ordinary_posts(phrase):
    assert not policy.is_russia_related(phrase)


# ---- database: rollback and backups ------------------------------------------------------------------


@pytest.fixture
def volume(tmp_path, monkeypatch):
    root = tmp_path / "volume"
    root.mkdir()
    monkeypatch.setenv("RAILWAY_VOLUME_MOUNT_PATH", str(root))
    monkeypatch.setattr(config_module, "_LEGACY_RELATIVE_DB", tmp_path / "absent.db")
    return root


def legacy_db(path, value="1"):
    conn = sqlite3.connect(path)
    conn.executescript(
        "PRAGMA journal_mode=WAL; CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "CREATE TABLE users (telegram_user_id INTEGER PRIMARY KEY, role TEXT NOT NULL DEFAULT 'user', display_name TEXT,"
        " is_active INTEGER NOT NULL DEFAULT 1, created_at DATETIME DEFAULT CURRENT_TIMESTAMP);"
    )
    conn.execute("INSERT INTO settings VALUES ('u:1001:quota_day', ?)", (value,))
    conn.commit()
    return conn


async def test_previous_release_database_is_copied_and_never_modified(volume):
    old = volume / "sports_news.db"
    conn = legacy_db(old)  # left open: the row exists only in the WAL file
    path, persistent = resolve_database_path(make_settings())
    conn.close()
    assert persistent and path.name == "autoposting.db" and old.exists()
    before = hashlib.sha256(old.read_bytes()).hexdigest()

    db = Database(path)
    await db.connect()
    await migrate(db, path.parent / "backups")
    assert await db.fetchval("SELECT value FROM user_settings WHERE user_id=1001 AND key='quota_day'") == "1"
    await db.execute("INSERT INTO settings VALUES ('marker', 'new')")
    await db.close()

    assert hashlib.sha256(old.read_bytes()).hexdigest() == before
    with sqlite3.connect(old) as check:  # what the previous release reads after a rollback
        assert check.execute("SELECT value FROM settings WHERE key='u:1001:quota_day'").fetchone() == ("1",)
    resolve_database_path(make_settings())  # the next start must not import the old file again
    with sqlite3.connect(path) as check:
        assert check.execute("SELECT value FROM settings WHERE key='marker'").fetchone() == ("new",)


async def test_existing_database_is_backed_up_before_migration(volume):
    legacy_db(volume / "sports_news.db").close()
    path, _ = resolve_database_path(make_settings())
    db = Database(path)
    await db.connect()
    await migrate(db, path.parent / "backups")
    await migrate(db, path.parent / "backups")  # already current: no second backup
    await db.close()
    backups = list((volume / "backups").glob("*before-v*.db"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as check:
        assert check.execute("SELECT COUNT(*) FROM settings WHERE key LIKE 'u:%'").fetchone() == (1,)


async def test_failed_backup_stops_before_anything_changes(volume):
    legacy_db(volume / "sports_news.db").close()
    path, _ = resolve_database_path(make_settings())
    blocker = volume / "not-a-directory"
    blocker.write_text("x")
    db = Database(path)
    await db.connect()
    with pytest.raises(OSError):
        await migrate(db, blocker / "backups")
    assert await db.fetchval("PRAGMA user_version", default=0) == 0
    assert await db.fetchval("SELECT COUNT(*) FROM settings WHERE key LIKE 'u:%'") == 1
    await db.close()


async def test_missing_database_is_restored_from_the_last_snapshot(volume):
    (volume / "backups").mkdir()
    legacy_db(volume / "backups" / "sports_news.latest.db", "7").close()
    path, _ = resolve_database_path(make_settings())
    with sqlite3.connect(path) as check:
        assert check.execute("SELECT value FROM settings").fetchone() == ("7",)


# ---- startup ------------------------------------------------------------------------------------------


def test_out_of_range_or_blank_variables_do_not_stop_the_service(monkeypatch):
    values = {
        "WEB_NEWS_INTERVAL_SECONDS": "120", "WEB_NEWS_MIN_SCORE": "62.5", "WEB_NEWS_MAX_PER_DAY": "0", "BOT_CHAT_CLEANUP_HOURS": "soon",
        "TELEGRAM_PROXY_RDNS": "", "AUTO_PUBLISH": "", "MIN_PUBLISH_SCORE": "", "PORT": "",
    }  # fmt: skip
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    s = make_settings()
    assert (s.web_news_interval_seconds, s.web_news_min_score, s.web_news_max_per_day, s.bot_chat_cleanup_hours) == (300, 62, 1, 24)
    assert (s.min_publish_score, s.port, s.auto_publish, s.telegram_proxy_rdns) == (70, 8080, False, True)


def test_configuration_error_never_prints_secrets(monkeypatch, tmp_path):
    from app.__main__ import load_settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-LEAKCANARY")
    with pytest.raises(SystemExit) as stopped:
        load_settings()
    assert "TELEGRAM_BOT_TOKEN" in str(stopped.value) and "LEAKCANARY" not in str(stopped.value)
    with pytest.raises(ValueError) as raised:
        Settings(_env_file=None)
    assert "LEAKCANARY" not in str(raised.value)


async def test_reader_restarts_after_a_lost_connection(repos, monkeypatch):
    workspace, _, feedback = repos

    class Client:
        async def connect(self): ...
        async def disconnect(self): ...
        async def is_user_authorized(self):
            return True

        async def get_me(self):
            return SimpleNamespace(id=1, username="r", first_name="R", last_name=None)

        def add_event_handler(self, *args): ...
        def is_connected(self):
            return True

        async def run_until_disconnected(self): ...  # Telethon gives up and returns normally

    settings = make_settings(telegram_session="s", telegram_api_id=1, telegram_api_hash="h")
    health = HealthRegistry()
    reader = TelegramReader(settings, workspace, feedback, None, None, None, health, None)
    monkeypatch.setattr(reader, "_build", Client)

    async def nothing(*args, **kwargs): ...

    for name in ("sync_sources", "_sync_loop", "_replacement_loop", "backfill"):
        monkeypatch.setattr(reader, name, nothing)
    with pytest.raises(ConnectionError):
        await reader.run()
    await reader.stop()
    reader_again = reader.run
    await reader_again()  # a deliberate stop is not a failure


async def test_fatal_worker_status_stays_visible():
    health = HealthRegistry()

    async def worker():
        health.mark("reader", ERROR, "session invalid")

    await health.spawn("reader", worker)
    assert health.get("reader")["status"] == ERROR and not health.snapshot()["healthy"]


# ---- delivery and cards -------------------------------------------------------------------------------


def message(message_id=10):
    return SimpleNamespace(message_id=message_id, photo=[SimpleNamespace(file_id=f"NEW{message_id}")], video=None)


class CardBot:
    def __init__(self, on_send=None):
        self.groups, self.photos, self.edits, self.on_send = [], [], [], on_send

    async def send_photo(self, *args, **kwargs):
        self.photos.append(kwargs)
        if self.on_send:
            await self.on_send(kwargs)
        return message(len(self.photos) + 10)

    async def send_message(self, *args, **kwargs):
        return message(1)

    async def send_media_group(self, chat, media):
        self.groups.append(len(media))
        return [message(i) for i in range(len(media))]

    async def edit_message_media(self, *args, **kwargs):
        self.edits.append(kwargs["message_id"])
        return message(kwargs["message_id"])

    async def edit_message_text(self, *args, **kwargs): ...
    async def edit_message_caption(self, *args, **kwargs): ...


@pytest.mark.parametrize("kind, expected", [("text", 44), ("media", 5)])
async def test_single_photo_is_replaced_without_a_media_group(repos, kind, expected):
    workspace, posts, feedback = repos
    post_id = await new_post(workspace, posts, "слово " * 300)
    await posts.replace_media(post_id, [{"media_type": "photo", "original_file_id": "F"}])
    await posts.set_card(post_id, OWNER, 5, kind=kind, media_message_ids=[44] if kind == "text" else [])
    bot = CardBot()
    result = await CardService(make_settings(), bot, posts, workspace, feedback).replace_media(OWNER, post_id, {0: b"jpg"})
    assert bot.groups == [] and bot.edits == [expected] and result == {0: f"NEW{expected}"}


def photo_candidate():
    async def load():
        return b"jpg"

    return Candidate("src", 1, "text", [MediaItem("photo", 1, load)])


async def test_post_cannot_be_published_before_its_photo_is_stored(repos):
    workspace, posts, feedback = repos
    post_id = await new_post(workspace, posts, status="received")
    seen = []

    async def while_uploading(kwargs):
        labels = [b.text for row in kwargs["reply_markup"].inline_keyboard for b in row]
        seen.append((await posts.claim(OWNER, post_id), any("фото" in label for label in labels)))

    cards = CardService(make_settings(), CardBot(while_uploading), posts, workspace, feedback)
    service = PublishingService(make_settings(), posts, workspace, Sender(), Sender(**NO_PREMIUM))
    actions = PostActions(make_settings(), posts, workspace, feedback, None, None, service, cards, None)
    await actions.deliver_ready(OWNER, post_id, photo_candidate())
    assert seen == [(False, True)]  # not publishable yet, and the first card already offers photo cleanup
    assert (await posts.get(OWNER, post_id))["status"] == "ready" and len(await posts.media(post_id)) == 1


async def test_automation_failure_keeps_the_delivered_post(repos, monkeypatch):
    workspace, posts, feedback = repos
    post_id = await new_post(workspace, posts, status="received")
    await workspace.set_setting(OWNER, "publish_mode", "auto")
    cards = CardService(make_settings(), CardBot(), posts, workspace, feedback)
    service = PublishingService(make_settings(), posts, workspace, Sender(), Sender(**NO_PREMIUM))
    actions = PostActions(make_settings(), posts, workspace, feedback, None, None, service, cards, None)

    async def boom(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr(actions, "enqueue", boom)
    await actions.deliver_ready(OWNER, post_id, photo_candidate())
    assert (await posts.get(OWNER, post_id))["status"] == "ready"


async def test_unreachable_chat_does_not_fail_the_action(repos):
    workspace, posts, feedback = repos
    post_id = await new_post(workspace, posts)
    await posts.set_card(post_id, OWNER, 5)

    class Blocked:
        async def edit_message_text(self, *args, **kwargs):
            raise TimedOut()

    await CardService(make_settings(), Blocked(), posts, workspace, feedback).refresh(OWNER, post_id)


# ---- input --------------------------------------------------------------------------------------------


def test_links_in_a_manual_edit_do_not_become_visible_tags():
    from app.core.text import supported_only
    from app.services.ai.editor import normalize_post_html

    html_text = (
        'Є <a href="https://x.ua">посилання</a> <b>й</b> <tg-emoji emoji-id="5">🔥</tg-emoji> 1 &lt; 2 <span class="tg-spoiler">s</span>'
    )
    assert normalize_post_html(supported_only(html_text)) == 'Є посилання <b>й</b> <tg-emoji emoji-id="5">🔥</tg-emoji> 1 &lt; 2 s'


@pytest.mark.parametrize(
    "source, expected",
    [
        ("<b>Хук", "<b>Хук</b>"),
        ("Текст</b> далі", "Текст далі"),
        ("<b><i>x</b></i>", "<b><i>x</i></b>"),
        ("<blockquote>a<blockquote>b</blockquote>c</blockquote>", "<blockquote>abc</blockquote>"),
        ('<tg-emoji emoji-id="5">🔥', '<tg-emoji emoji-id="5">🔥</tg-emoji>'),
        ("<b>ok</b> 1 < 2", "<b>ok</b> 1 &lt; 2"),
    ],
)
def test_unbalanced_tags_are_repaired(source, expected):
    from app.services.ai.editor import normalize_post_html

    assert normalize_post_html(source) == expected
    assert normalize_post_html(expected) == expected


def test_signature_with_crossed_link_is_repaired():
    from app.core.text import safe_signature

    assert safe_signature('<b><a href="https://t.me/x">Канал</b></a>') == '<b><a href="https://t.me/x">Канал</a></b>'


async def test_long_signature_is_refused_instead_of_cut(repos):
    workspace, _, _ = repos
    target = await workspace.add_target(OWNER, "@main", "Main")
    with pytest.raises(ValueError):
        await workspace.update_target(OWNER, target, signature_html="x" * 990 + "<b>жирний кінець</b>")


class Channels:
    id = 999

    def __init__(self, bot_status="administrator", can_post=True, person="member"):
        self.bot_status, self.can_post, self.person = bot_status, can_post, person

    async def get_chat(self, ref):
        if ref == "@missing_channel":
            raise BadRequest("Chat not found")
        return SimpleNamespace(id=-100123, type="channel", title="Канал", username="chan_name")

    async def get_chat_member(self, chat_id, user_id):
        if user_id == self.id:
            return SimpleNamespace(status=self.bot_status, can_post_messages=self.can_post)
        return SimpleNamespace(status=self.person)


@pytest.mark.parametrize(
    "bot, user, ref, allowed",
    [
        (Channels(person="member"), 5, "@chan_name", False),  # somebody else's channel
        (Channels(person="left"), 5, "@chan_name", False),
        (Channels(person="administrator"), 5, "@chan_name", True),
        (Channels(person="creator"), 5, "-1001234567", True),
        (Channels(person="left"), OWNER, "@chan_name", True),
        (Channels(bot_status="member", person="creator"), 5, "@chan_name", False),
        (Channels(can_post=False, person="creator"), 5, "@chan_name", False),
        (Channels(person="creator"), 5, "@missing_channel", False),
    ],
)
async def test_only_a_channel_admin_may_connect_the_channel(bot, user, ref, allowed):
    from app.services.channel_access import ChannelAccess

    access = ChannelAccess(make_settings(), bot)
    if allowed:
        assert (await access.verify(user, ref)).ref == "@chan_name"
    else:
        with pytest.raises(ValueError):
            await access.verify(user, ref)


# ---- proxy and OpenAI ------------------------------------------------------------------------------------


async def test_broken_proxy_stops_the_connection_and_hides_the_password():
    from app.services.telegram_proxy import ProxyUnavailable, ensure_proxy

    await ensure_proxy(make_settings())
    with pytest.raises(ProxyUnavailable):
        await ensure_proxy(make_settings(telegram_proxy_host="h"))
    broken = make_settings(
        telegram_proxy_host="127.0.0.1", telegram_proxy_port=1, telegram_proxy_user="u", telegram_proxy_password="s3cret"
    )
    with pytest.raises(ProxyUnavailable) as caught:
        await ensure_proxy(broken, seconds=2)
    assert "s3cret" not in str(caught.value)


async def test_unsupported_openai_parameter_is_dropped_and_remembered(repos):
    from openai import BadRequestError

    from app.services.ai.client import OpenAIRouter

    workspace, _, feedback = repos
    router = OpenAIRouter(make_settings(), workspace, feedback, None)
    seen = []

    def refuse(text):
        return BadRequestError(text, response=httpx.Response(400, request=httpx.Request("POST", "https://x")), body=None)

    async def call(**extra):
        seen.append(sorted(extra))
        if "input_fidelity" in extra:
            raise refuse("Unknown parameter: 'input_fidelity'")
        return "ok"

    assert await router.with_optional(call, "image_edit", input_fidelity="high", output_format="jpeg") == "ok"
    assert await router.with_optional(call, "image_edit", input_fidelity="high", output_format="jpeg") == "ok"
    assert seen == [["input_fidelity", "output_format"], ["output_format"], ["output_format"]]

    async def rejected(**extra):
        raise refuse("content policy violation")

    with pytest.raises(BadRequestError):
        await router.with_optional(rejected, "image_edit", output_format="jpeg")
    await router.close()


# ---- rollback tool ---------------------------------------------------------------------------------------


async def test_rollback_export_restores_settings_for_the_previous_release(tmp_path):
    from scripts.export_legacy_db import export

    source = tmp_path / "autoposting.db"
    db = Database(source)
    await db.connect()
    await migrate(db)
    await db.execute("INSERT INTO user_settings VALUES (1001, 'quota_day', '4'), (1001, 'brand_logo_b64', 'AAAA')")
    await db.execute("INSERT INTO usage_stats(user_id, key, value) VALUES (1001, 'text_generations', 9)")
    await db.close()
    target = tmp_path / "export.db"
    export(source, target)
    with sqlite3.connect(target) as check:
        rows = dict(check.execute("SELECT key, value FROM settings WHERE key LIKE 'u:%'").fetchall())
        assert rows == {"u:1001:quota_day": "4", "u:1001:sports_news_logo_b64": "AAAA"}
        assert check.execute("SELECT value FROM generation_stats WHERE key='u:1001:text_generations'").fetchone() == (9,)
    with pytest.raises(FileExistsError):
        export(source, target)
