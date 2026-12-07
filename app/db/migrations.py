"""Versioned schema migrations (``PRAGMA user_version``).

Migration 1 reproduces the schema the previous releases created lazily from many
modules, so an existing production database is adopted as-is. Every later step is
an explicit, ordered change. Never edit an applied migration: append a new one.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from app.core.timeutil import utc_now
from app.db.database import Database, Transaction

log = logging.getLogger(__name__)


async def _columns(tx: Transaction, table: str) -> set[str]:
    return {row["name"] for row in await tx.fetchall(f"PRAGMA table_info({table})")}


async def _ensure_column(tx: Transaction, table: str, name: str, definition: str) -> None:
    if name not in await _columns(tx, table):
        await tx.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


async def _m001_baseline(tx: Transaction) -> None:
    statements = [
        """CREATE TABLE IF NOT EXISTS news (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fingerprint TEXT UNIQUE NOT NULL,
            source TEXT NOT NULL,
            source_message_id INTEGER NOT NULL,
            original_text TEXT,
            rewritten_text TEXT,
            score INTEGER DEFAULT 0,
            status TEXT DEFAULT 'received',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP)""",
        "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        """CREATE TABLE IF NOT EXISTS editorial_feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            news_id INTEGER,
            original_text TEXT NOT NULL,
            ai_text TEXT NOT NULL,
            corrected_text TEXT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP)""",
        """CREATE TABLE IF NOT EXISTS generation_stats (
            key TEXT PRIMARY KEY,
            value INTEGER NOT NULL DEFAULT 0,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)""",
        """CREATE TABLE IF NOT EXISTS custom_image_templates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            image_blob BLOB NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP)""",
        """CREATE TABLE IF NOT EXISTS users (
            telegram_user_id INTEGER PRIMARY KEY,
            role TEXT NOT NULL DEFAULT 'user',
            display_name TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP)""",
        """CREATE TABLE IF NOT EXISTS user_sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            username TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, username))""",
        """CREATE TABLE IF NOT EXISTS user_targets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            channel_ref TEXT NOT NULL,
            title TEXT,
            is_default INTEGER NOT NULL DEFAULT 0,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, channel_ref))""",
        """CREATE TABLE IF NOT EXISTS news_media (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            news_id INTEGER NOT NULL,
            position INTEGER NOT NULL,
            source_message_id INTEGER,
            media_type TEXT NOT NULL,
            original_file_id TEXT NOT NULL,
            edited_file_id TEXT,
            edit_status TEXT NOT NULL DEFAULT 'original',
            edit_error TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(news_id, position))""",
        """CREATE TABLE IF NOT EXISTS target_source_routes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            target_id INTEGER NOT NULL,
            username TEXT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, username))""",
        """CREATE TABLE IF NOT EXISTS rejection_feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            news_id INTEGER,
            source TEXT,
            original_text TEXT,
            rewritten_text TEXT,
            reason TEXT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP)""",
        """CREATE TABLE IF NOT EXISTS replacement_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            rejected_news_id INTEGER,
            period_key TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            fulfilled_at DATETIME)""",
        """CREATE TABLE IF NOT EXISTS bot_message_cleanup (
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(chat_id, message_id))""",
        """CREATE TABLE IF NOT EXISTS premium_emoji_aliases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            alias TEXT NOT NULL,
            alias_norm TEXT NOT NULL UNIQUE,
            emoji_id TEXT NOT NULL,
            fallback TEXT NOT NULL DEFAULT '⚽',
            source TEXT,
            confidence INTEGER NOT NULL DEFAULT 50,
            seen_count INTEGER NOT NULL DEFAULT 1,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)""",
        """CREATE TABLE IF NOT EXISTS daily_match_posts (
            day TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            fixture_ids TEXT,
            post_text TEXT,
            published_at DATETIME,
            error TEXT,
            PRIMARY KEY(day, user_id))""",
    ]
    for statement in statements:
        await tx.execute(statement)
    for name, definition in (
        ("media_type", "TEXT"),
        ("media_file_id", "TEXT"),
        ("original_media_file_id", "TEXT"),
        ("scheduled_at", "DATETIME"),
        ("published_at", "DATETIME"),
        ("user_id", "INTEGER"),
    ):
        await _ensure_column(tx, "news", name, definition)
    await _ensure_column(tx, "editorial_feedback", "user_id", "INTEGER")
    await _ensure_column(tx, "custom_image_templates", "user_id", "INTEGER")


async def _m002_platform(tx: Transaction) -> None:
    # Publication lifecycle + per-post routing.
    for name, definition in (
        ("target_id", "INTEGER"),
        ("publish_attempts", "INTEGER NOT NULL DEFAULT 0"),
        ("last_error", "TEXT"),
        ("published_via", "TEXT"),
        ("published_target", "TEXT"),
        ("published_message_ids", "TEXT"),
        ("dedupe_key", "TEXT"),
        ("origin_url", "TEXT"),
        ("updated_at", "DATETIME"),
    ):
        await _ensure_column(tx, "news", name, definition)
    await _ensure_column(tx, "user_targets", "signature_html", "TEXT")

    await tx.execute(
        """CREATE TABLE IF NOT EXISTS user_settings (
            user_id INTEGER NOT NULL,
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            PRIMARY KEY(user_id, key))"""
    )
    await tx.execute(
        """CREATE TABLE IF NOT EXISTS usage_stats (
            user_id INTEGER NOT NULL,
            key TEXT NOT NULL,
            value INTEGER NOT NULL DEFAULT 0,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(user_id, key))"""
    )
    await tx.execute(
        """CREATE TABLE IF NOT EXISTS post_cards (
            news_id INTEGER PRIMARY KEY,
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            kind TEXT NOT NULL DEFAULT 'text',
            media_message_ids TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP)"""
    )

    # Workspace settings were stored in the global table as "u:<uid>:<key>".
    rows = await tx.fetchall("SELECT key, value FROM settings WHERE key LIKE 'u:%'")
    renamed = {"sports_news_logo_b64": "brand_logo_b64"}
    for row in rows:
        try:
            _, uid, key = str(row["key"]).split(":", 2)
            user_id = int(uid)
        except ValueError:
            continue
        await tx.execute(
            "INSERT OR REPLACE INTO user_settings(user_id, key, value) VALUES (?,?,?)",
            (user_id, renamed.get(key, key), row["value"]),
        )
    await tx.execute("DELETE FROM settings WHERE key LIKE 'u:%'")

    stats = await tx.fetchall("SELECT key, value, updated_at FROM generation_stats WHERE key LIKE 'u:%'")
    for row in stats:
        try:
            _, uid, key = str(row["key"]).split(":", 2)
            user_id = int(uid)
        except ValueError:
            continue
        await tx.execute(
            "INSERT OR REPLACE INTO usage_stats(user_id, key, value, updated_at) VALUES (?,?,?,?)",
            (user_id, key, int(row["value"] or 0), row["updated_at"]),
        )

    # Existing workspaces had web discovery and daily fixtures enabled by default.
    # New workspaces start with them off, so persist the old behaviour explicitly.
    for key in ("web_sources_enabled", "daily_fixtures_enabled"):
        await tx.execute(
            """INSERT OR IGNORE INTO user_settings(user_id, key, value)
               SELECT telegram_user_id, ?, 'true' FROM users""",
            (key,),
        )

    # Single-media posts from before album support -> news_media.
    await tx.execute(
        """INSERT OR IGNORE INTO news_media
           (news_id, position, source_message_id, media_type, original_file_id, edited_file_id, edit_status)
           SELECT id, 0, source_message_id,
                  CASE WHEN media_type='video' THEN 'video' ELSE 'photo' END,
                  original_media_file_id,
                  CASE WHEN media_file_id IS NOT NULL AND media_file_id<>original_media_file_id THEN media_file_id END,
                  CASE WHEN media_file_id IS NOT NULL AND media_file_id<>original_media_file_id THEN 'edited' ELSE 'original' END
           FROM news WHERE original_media_file_id IS NOT NULL"""
    )
    await tx.execute("DROP TABLE IF EXISTS preview_media_messages")

    for statement in (
        "CREATE INDEX IF NOT EXISTS idx_news_user_status ON news(user_id, status, id)",
        "CREATE INDEX IF NOT EXISTS idx_news_user_created ON news(user_id, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_news_status_scheduled ON news(status, scheduled_at)",
        "CREATE INDEX IF NOT EXISTS idx_news_media_news ON news_media(news_id, position)",
        "CREATE INDEX IF NOT EXISTS idx_user_sources_name ON user_sources(username, is_active)",
        "CREATE INDEX IF NOT EXISTS idx_targets_user ON user_targets(user_id, is_active, is_default)",
        "CREATE INDEX IF NOT EXISTS idx_routes_target ON target_source_routes(user_id, target_id, username)",
        "CREATE INDEX IF NOT EXISTS idx_rejection_feedback_user ON rejection_feedback(user_id, id)",
        "CREATE INDEX IF NOT EXISTS idx_replacement_pending ON replacement_requests(status, user_id, id)",
        "CREATE INDEX IF NOT EXISTS idx_feedback_user ON editorial_feedback(user_id, id)",
        "CREATE INDEX IF NOT EXISTS idx_cleanup_created ON bot_message_cleanup(created_at)",
    ):
        await tx.execute(statement)


async def _m003_curation(tx: Transaction) -> None:
    """News are collected without AI and offered one by one; decisions teach the ranking."""
    await _ensure_column(tx, "news", "mentions", "INTEGER NOT NULL DEFAULT 1")
    await _ensure_column(tx, "news", "selected_at", "DATETIME")
    await _ensure_column(tx, "news", "source_ref", "TEXT")
    await tx.execute(
        """CREATE TABLE IF NOT EXISTS selection_feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            news_id INTEGER,
            source TEXT NOT NULL,
            tokens TEXT NOT NULL DEFAULT '',
            decision TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            first_offer INTEGER NOT NULL DEFAULT 1,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP)"""
    )
    await tx.execute("CREATE INDEX IF NOT EXISTS idx_selection_user ON selection_feedback(user_id, id)")
    # News that only failed because the OpenAI account had no money were never really judged:
    # offer the recent ones again instead of losing them.
    await tx.execute(
        """UPDATE news SET status='candidate', last_error=NULL
           WHERE status='ai_error' AND created_at>=datetime('now','-2 day')
             AND (last_error LIKE '%no credits remaining%' OR last_error LIKE '%insufficient_quota%')"""
    )


Migration = Callable[[Transaction], Awaitable[None]]
MIGRATIONS: tuple[Migration, ...] = (_m001_baseline, _m002_platform, _m003_curation)
SCHEMA_VERSION = len(MIGRATIONS)


async def migrate(db: Database, backup_dir: Path | None = None) -> int:
    """Upgrade the schema. An existing database is copied to ``backup_dir`` first."""
    current = int(await db.fetchval("PRAGMA user_version", default=0))
    if current > SCHEMA_VERSION:
        raise RuntimeError(f"Database schema v{current} is newer than this build (v{SCHEMA_VERSION})")
    has_data = bool(await db.fetchval("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1"))
    if current < SCHEMA_VERSION and has_data and backup_dir is not None:
        # No backup, no migration: a failure here stops startup before anything is changed.
        destination = backup_dir / f"{db.path.stem}.before-v{SCHEMA_VERSION}-{utc_now():%Y%m%d-%H%M%S}.db"
        await db.backup_to(destination)
        log.info("Pre-migration backup saved to %s", destination)
    for version in range(current + 1, SCHEMA_VERSION + 1):
        migration = MIGRATIONS[version - 1]
        async with db.transaction() as tx:
            await migration(tx)
            await tx.execute(f"PRAGMA user_version={version}")
        log.info("Database migrated to schema v%d (%s)", version, migration.__name__)
    return SCHEMA_VERSION
