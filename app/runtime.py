"""Composition root and process lifecycle.

Every service is constructed exactly once here and passed explicitly to its
dependants. Startup order: storage -> services -> HTTP API -> bot -> workers.
Shutdown runs in reverse on SIGTERM/SIGINT.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from dataclasses import dataclass
from pathlib import Path

from telegram import Bot
from telegram.request import HTTPXRequest

from app.bot.cards import CardService
from app.core.config import Settings, resolve_database_path
from app.core.health import ONLINE, WARNING, HealthRegistry
from app.core.security import SecretBox, UrlSigner
from app.core.timeutil import utc_now
from app.db import Database, FeedbackRepo, PostsRepo, WorkspaceRepo, migrate
from app.services.actions import PostActions
from app.services.ai.client import OpenAIRouter
from app.services.ai.editor import AIEditor
from app.services.ai.images import AIImages
from app.services.ai.memes import AIMemes
from app.services.channel_access import ChannelAccess
from app.services.collection_report import CollectionReport
from app.services.curator import Curator
from app.services.emoji import EmojiService
from app.services.overview import OverviewService
from app.services.pipeline import Pipeline
from app.services.policy import QuotaPolicy
from app.services.premium_emoji import PremiumEmoji
from app.services.publishing.senders import BotSender, PremiumSender
from app.services.publishing.service import PublishingService, PublishScheduler
from app.services.sources.fixtures import DailyFixtures
from app.services.sources.telegram import TelegramReader
from app.services.sources.web import WebDiscovery
from app.services.telegram_media import TelegramMedia

log = logging.getLogger(__name__)
BACKUP_INTERVAL = 1800


@dataclass
class Services:
    settings: Settings
    health: HealthRegistry
    db: Database
    persistent: bool
    workspace: WorkspaceRepo
    posts: PostsRepo
    feedback: FeedbackRepo
    secrets: SecretBox
    signer: UrlSigner
    bot: Bot
    media: TelegramMedia
    ai: OpenAIRouter
    editor: AIEditor
    images: AIImages
    emoji: EmojiService
    quotas: QuotaPolicy
    premium: PremiumSender
    premium_emoji: PremiumEmoji
    publishing: PublishingService
    scheduler: PublishScheduler
    cards: CardService
    channel_access: ChannelAccess
    actions: PostActions
    pipeline: Pipeline
    reader: TelegramReader
    web: WebDiscovery
    fixtures: DailyFixtures
    overview: OverviewService
    report: CollectionReport
    curator: Curator
    bot_username: str = ""  # known after the bot has started
    memes: AIMemes | None = None

    def sources_changed(self) -> None:
        self.reader.sync_requested.set()


async def build_services(settings: Settings) -> Services:
    health = HealthRegistry()
    db_path, persistent = resolve_database_path(settings)
    db = Database(db_path)
    await db.connect()
    version = await migrate(db, db_path.parent / "backups")
    health.mark("storage", ONLINE if persistent else WARNING, f"schema v{version}", persistent=persistent, database=db_path.name)

    workspace = WorkspaceRepo(
        db,
        owner_id=settings.admin_user_id,
        publish_default=settings.auto_publish,
        web_score=settings.web_news_min_score,
        web_daily=settings.web_news_max_per_day,
    )
    await workspace.ensure_owner()
    posts, feedback = PostsRepo(db), FeedbackRepo(db)
    secrets = SecretBox(settings.telegram_bot_token, settings.app_secret)
    signer = UrlSigner(settings.app_secret or settings.telegram_bot_token)

    bot = Bot(
        settings.telegram_bot_token,
        request=HTTPXRequest(connection_pool_size=16, read_timeout=60, write_timeout=120, media_write_timeout=180),
    )
    media = TelegramMedia(bot)
    ai = OpenAIRouter(settings, workspace, feedback, secrets)
    premium = PremiumSender(settings, health, media)
    premium_emoji = PremiumEmoji(premium, workspace)
    editor = AIEditor(settings, ai, workspace, feedback, premium_emoji)
    images = AIImages(settings, ai, workspace, feedback)
    memes = AIMemes(settings, ai, workspace, feedback, images)
    emoji = EmojiService(feedback)
    quotas = QuotaPolicy(posts, settings.tz)
    publishing = PublishingService(settings, posts, workspace, BotSender(bot), premium, premium_emoji)
    cards = CardService(settings, bot, posts, workspace, feedback)
    actions = PostActions(settings, posts, workspace, feedback, editor, images, publishing, cards, media, memes)

    async def tell_owner(text: str) -> None:
        if settings.admin_user_id:
            await cards.notify(settings.admin_user_id, text)

    report = CollectionReport(health, tell_owner)
    pipeline = Pipeline(settings, posts, workspace, editor, report)

    services = Services(
        settings=settings,
        health=health,
        db=db,
        persistent=persistent,
        workspace=workspace,
        posts=posts,
        feedback=feedback,
        secrets=secrets,
        signer=signer,
        bot=bot,
        media=media,
        ai=ai,
        editor=editor,
        images=images,
        memes=memes,
        emoji=emoji,
        quotas=quotas,
        premium=premium,
        premium_emoji=premium_emoji,
        publishing=publishing,
        scheduler=PublishScheduler(publishing, posts),
        cards=cards,
        channel_access=ChannelAccess(settings, bot),
        actions=actions,
        pipeline=pipeline,
        report=report,
        curator=None,  # type: ignore[arg-type]
        reader=None,
        web=None,
        fixtures=None,
        overview=None,  # type: ignore[arg-type]
    )
    services.reader = TelegramReader(settings, workspace, pipeline, emoji, health, tell_owner)
    services.web = WebDiscovery(settings, workspace, posts, pipeline, images, health)
    services.fixtures = DailyFixtures(settings, workspace, feedback, publishing, emoji, health)
    services.overview = OverviewService(workspace, posts, ai, services.reader)
    services.curator = Curator(
        settings, posts, workspace, feedback, quotas, pipeline, actions, cards, services.reader, services.web, health
    )
    actions.after_reject = services.curator.wake

    if settings.admin_user_id and settings.target_channel and not await workspace.default_target(settings.admin_user_id):
        try:
            await workspace.add_target(settings.admin_user_id, settings.target_channel)
        except ValueError:
            log.warning("TARGET_CHANNEL=%r is not a valid channel reference", settings.target_channel)
    # Once per process, before anything can publish: a supervised scheduler restart must not
    # touch a publication that another task is sending right now.
    recovered = await posts.recover_interrupted()
    if recovered:
        log.warning("Marked %d interrupted publications as failed", recovered)
    rotated = await ai.rotate_encryption()
    if rotated:
        log.info("Re-encrypted %d workspace API keys with APP_SECRET", rotated)
    if not settings.app_secret:
        log.warning("APP_SECRET is not set: stored API keys are encrypted with a key derived from the bot token")
    return services


async def _backup_loop(services: Services) -> None:
    destination = services.db.path.parent / "backups" / f"{services.db.path.stem}.latest.db"
    while True:
        await asyncio.sleep(BACKUP_INTERVAL)
        await services.db.backup_to(destination)
        services.health.mark("backup", ONLINE, destination.name, at=utc_now().isoformat(timespec="seconds"))


async def _cleanup_loop(services: Services) -> None:
    while True:
        removed = await services.cards.cleanup_once(utc_now())
        if removed:
            log.info("Removed %d expired bot chat messages", removed)
        await asyncio.sleep(1800)


async def run() -> None:
    from app.api.server import ApiServer
    from app.bot.application import BotApplication

    settings = Settings()
    services = await build_services(settings)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop.set)

    api = ApiServer(services)
    bot_app = BotApplication(services)
    health = services.health
    try:
        await services.premium.start()
        await api.start()
        await bot_app.start()
        health.spawn("scheduler", services.scheduler.run, detail="event-driven publication queue")
        health.spawn("reader", services.reader.run, detail="Telegram sources", restart_delay=60)
        health.spawn("web_discovery", services.web.run, detail="RSS discovery")
        health.spawn("daily_fixtures", services.fixtures.run, detail="daily top fixtures")
        health.spawn("chat_cleanup", lambda: _cleanup_loop(services), detail="bot chat cleanup")
        health.spawn("collection_report", services.report.run, detail="collection summary every 15 min")
        health.spawn("curator", services.curator.run, detail="offers the best news when a slot opens")
        if services.persistent:
            health.spawn("backup", lambda: _backup_loop(services), detail="rolling SQLite snapshot")
        health.mark("runtime", ONLINE, "started")
        log.info("%s is running", settings.brand_name)
        await stop.wait()
    finally:
        log.info("Shutting down")
        await health.stop_all()
        for closer in (
            services.reader.stop,
            bot_app.stop,
            api.stop,
            services.premium.stop,
            services.web.close,
            services.ai.close,
            *([services.memes.close] if services.memes else []),
        ):
            with contextlib.suppress(Exception):
                await closer()
        await services.db.close()


def ensure_dirs(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
