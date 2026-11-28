import sqlite3

from app.db import Database, migrate
from app.db.migrations import SCHEMA_VERSION

LEGACY_SCHEMA = """
CREATE TABLE news (id INTEGER PRIMARY KEY AUTOINCREMENT, fingerprint TEXT UNIQUE NOT NULL, source TEXT NOT NULL,
  source_message_id INTEGER NOT NULL, original_text TEXT, rewritten_text TEXT, score INTEGER DEFAULT 0,
  status TEXT DEFAULT 'received', created_at DATETIME DEFAULT CURRENT_TIMESTAMP, media_type TEXT,
  media_file_id TEXT, original_media_file_id TEXT, scheduled_at DATETIME, published_at DATETIME, user_id INTEGER);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE generation_stats (key TEXT PRIMARY KEY, value INTEGER NOT NULL DEFAULT 0, updated_at DATETIME DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE users (telegram_user_id INTEGER PRIMARY KEY, role TEXT NOT NULL DEFAULT 'user', display_name TEXT,
  is_active INTEGER NOT NULL DEFAULT 1, created_at DATETIME DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE user_targets (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, channel_ref TEXT NOT NULL,
  title TEXT, is_default INTEGER NOT NULL DEFAULT 0, is_active INTEGER NOT NULL DEFAULT 1,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP, UNIQUE(user_id, channel_ref));
CREATE TABLE preview_media_messages (news_id INTEGER, position INTEGER, chat_id INTEGER, message_id INTEGER,
  updated_at DATETIME, PRIMARY KEY(news_id, position));
INSERT INTO users VALUES (1001, 'owner', 'Owner', 1, '2026-01-01 00:00:00');
INSERT INTO users VALUES (2002, 'user', 'Ann', 1, '2026-01-01 00:00:00');
INSERT INTO settings VALUES ('u:1001:publish_mode', 'auto');
INSERT INTO settings VALUES ('u:1001:sports_news_logo_b64', 'AAAA');
INSERT INTO settings VALUES ('u:2002:web_sources_enabled', 'false');
INSERT INTO settings VALUES ('reader_status', 'ONLINE');
INSERT INTO generation_stats(key, value) VALUES ('u:1001:text_generations', 42);
INSERT INTO news(fingerprint, source, source_message_id, original_text, rewritten_text, score, status, media_type,
  media_file_id, original_media_file_id, user_id)
  VALUES ('fp1', 'chan', 5, 'orig', 'text', 80, 'ready', 'photo', 'EDITED', 'ORIG', 1001);
"""


async def test_legacy_database_is_adopted(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(LEGACY_SCHEMA)

    db = Database(path)
    await db.connect()
    try:
        assert await migrate(db) == SCHEMA_VERSION
        settings = {(r["user_id"], r["key"]): r["value"] for r in await db.fetchall("SELECT * FROM user_settings")}
        assert settings[(1001, "publish_mode")] == "auto"
        assert settings[(1001, "brand_logo_b64")] == "AAAA"
        # explicit user choice survives; missing defaults keep the old "enabled" behaviour
        assert settings[(2002, "web_sources_enabled")] == "false"
        assert settings[(1001, "web_sources_enabled")] == "true"
        assert settings[(2002, "daily_fixtures_enabled")] == "true"
        assert await db.fetchval("SELECT COUNT(*) FROM settings WHERE key LIKE 'u:%'") == 0
        assert await db.fetchval("SELECT value FROM settings WHERE key='reader_status'") == "ONLINE"
        assert await db.fetchval("SELECT value FROM usage_stats WHERE user_id=1001 AND key='text_generations'") == 42

        media = await db.fetchone("SELECT * FROM news_media WHERE news_id=1")
        assert media["original_file_id"] == "ORIG"
        assert media["edited_file_id"] == "EDITED"
        assert media["edit_status"] == "edited"
        assert await db.fetchval("SELECT COUNT(*) FROM sqlite_master WHERE name='preview_media_messages'") == 0

        # idempotent: re-running is a no-op
        assert await migrate(db) == SCHEMA_VERSION
    finally:
        await db.close()


async def test_fresh_database(db):
    assert await db.fetchval("PRAGMA user_version") == SCHEMA_VERSION
    assert await db.fetchval("PRAGMA journal_mode") == "wal"
