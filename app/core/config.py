"""Application configuration.

All environment parsing lives here. The module has no side effects: nothing is
patched, created or connected on import. Runtime paths are resolved explicitly by
:func:`resolve_database_path` during startup.
"""

from __future__ import annotations

import math
import os
import sqlite3
from functools import cached_property
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_DB_NAME = "autoposting.db"


def _chunked_env(prefix: str) -> str | None:
    """Join ``PREFIX_1``, ``PREFIX_2`` ... values (large base64 sessions are split on Railway)."""
    chunks: list[str] = []
    index = 1
    while value := os.getenv(f"{prefix}_{index}"):
        chunks.append(value.strip())
        index += 1
    return "".join(chunks) or None


_LIMITS: dict[str, tuple[float, float]] = {
    "telegram_concurrent_updates": (1, 64),
    "bot_chat_cleanup_hours": (1, 24 * 14),
    "openai_timeout_seconds": (10, 600),
    "ai_text_concurrency": (1, 32),
    "ai_image_concurrency": (1, 8),
    "min_publish_score": (0, 100),
    "web_news_max_age_hours": (1, 72),
    "web_news_min_score": (40, 95),
    "web_news_max_per_day": (1, 20),
    "web_news_interval_seconds": (300, 3600),
    "web_news_initial_delay_seconds": (0, 900),
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", populate_by_name=True, env_ignore_empty=True, hide_input_in_errors=True
    )

    # --- Product -------------------------------------------------------------
    brand_name: str = "Auto Posting"
    log_level: str = "INFO"

    # --- Telegram bot ----------------------------------------------------------
    telegram_bot_token: str
    admin_user_id: int | None = None
    target_channel: str | None = None  # legacy: seeds the owner's first publication channel
    telegram_concurrent_updates: int = 8
    bot_chat_cleanup_hours: int = 24

    # --- Telegram reader (Telethon) -------------------------------------------
    telegram_api_id: int | None = None
    telegram_api_hash: str | None = None
    telegram_session: str | None = None
    telegram_session_file_b64: str | None = None
    session_file_path: str = "data/telegram_reader.session"
    publisher_session_file_path: str = "data/telegram_publisher.session"
    telegram_publisher_session: str | None = None  # string session of a Premium account, see scripts/create_session.py

    telegram_proxy_host: str | None = None
    telegram_proxy_port: int | None = None
    telegram_proxy_user: str | None = None
    telegram_proxy_password: str | None = None
    telegram_proxy_rdns: bool = True

    # --- OpenAI ------------------------------------------------------------------
    openai_api_key: str | None = None
    openai_model: str = "gpt-5-mini"
    openai_reasoning_effort: str = "low"
    openai_image_model: str = "gpt-image-2"
    openai_image_quality: str = "auto"
    openai_timeout_seconds: float = 120.0
    ai_text_concurrency: int = 4
    ai_image_concurrency: int = 2
    min_publish_score: int = 70

    # --- Publishing ----------------------------------------------------------------
    auto_publish: bool = False  # default mode for new workspaces
    publish_timezone: str = "Europe/Kyiv"

    # --- Security --------------------------------------------------------------------
    # Dedicated secret for encrypting stored API keys and signing Mini App links.
    # Falls back to a key derived from the bot token (legacy behaviour) when unset.
    app_secret: str | None = None

    # --- Mini App / HTTP ---------------------------------------------------------------
    miniapp_public_url: str | None = None
    port: int = 8080

    # --- Web discovery -----------------------------------------------------------------
    web_news_max_age_hours: float = 12
    web_news_min_score: int = 62
    web_news_max_per_day: int = 8
    web_news_interval_seconds: int = 900
    web_news_initial_delay_seconds: int = 75

    # --- Daily fixtures --------------------------------------------------------------
    daily_fixtures_time: str = "09:00"

    # --- Storage -----------------------------------------------------------------------
    database_path: str | None = None

    @field_validator(*_LIMITS, mode="before")
    @classmethod
    def _clamp(cls, value, info: ValidationInfo):
        """Out-of-range values are clamped: a typo in a variable must not stop the whole service."""
        low, high = _LIMITS[info.field_name]
        default = cls.model_fields[info.field_name].default
        try:
            number = float(str(value).strip())
        except ValueError:
            number = float(default)
        if math.isnan(number):
            number = float(default)
        number = max(low, min(high, number))
        return int(number) if isinstance(default, int) else number

    @field_validator(
        "openai_api_key", "telegram_session", "telegram_session_file_b64", "telegram_publisher_session", "app_secret", mode="before"
    )
    @classmethod
    def _blank_to_none(cls, value):
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("admin_user_id", "telegram_api_id", "telegram_proxy_port", mode="before")
    @classmethod
    def _blank_int(cls, value):
        if isinstance(value, str) and not value.strip():
            return None
        return value

    # ---------------------------------------------------------------------------------
    @cached_property
    def tz(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.publish_timezone)
        except (ZoneInfoNotFoundError, ValueError):
            return ZoneInfo("Europe/Kyiv")

    @property
    def reader_session_b64(self) -> str | None:
        return self.telegram_session_file_b64 or _chunked_env("TELEGRAM_SESSION_FILE_B64")

    @property
    def publisher_session_b64(self) -> str | None:
        return os.getenv("TELEGRAM_PUBLISHER_SESSION_FILE_B64") or _chunked_env("TELEGRAM_PUBLISHER_SESSION_FILE_B64")

    @property
    def proxy(self) -> dict | None:
        """Telethon/python-socks proxy dict, or ``None`` when proxy mode is disabled."""
        host = (self.telegram_proxy_host or "").strip()
        if not host and not self.telegram_proxy_port:
            return None
        if not host or not self.telegram_proxy_port:
            raise ValueError("TELEGRAM_PROXY_HOST and TELEGRAM_PROXY_PORT must be set together")
        proxy = {
            "proxy_type": "socks5",
            "addr": host,
            "port": int(self.telegram_proxy_port),
            "rdns": bool(self.telegram_proxy_rdns),
        }
        if self.telegram_proxy_user:
            proxy["username"] = self.telegram_proxy_user
            proxy["password"] = self.telegram_proxy_password or ""
        return proxy

    @property
    def public_base_url(self) -> str | None:
        raw = (self.miniapp_public_url or os.getenv("RAILWAY_PUBLIC_DOMAIN") or os.getenv("RAILWAY_STATIC_URL") or "").strip()
        if not raw:
            return None
        raw = raw.rstrip("/")
        if raw.endswith("/miniapp"):
            raw = raw[: -len("/miniapp")]
        if not raw.startswith(("https://", "http://")):
            raw = "https://" + raw
        return raw

    @property
    def miniapp_url(self) -> str | None:
        base = self.public_base_url
        return f"{base}/miniapp/" if base else None

    @property
    def daily_fixtures_hm(self) -> tuple[int, int]:
        try:
            hours, minutes = self.daily_fixtures_time.strip().split(":", 1)
            return max(0, min(23, int(hours))), max(0, min(59, int(minutes)))
        except ValueError:
            return 9, 0

    def is_owner(self, user_id: int | None) -> bool:
        return bool(user_id and self.admin_user_id and int(user_id) == int(self.admin_user_id))


def _volume_root() -> Path | None:
    configured = (os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or "").strip()
    if configured:
        root = Path(configured)
        root.mkdir(parents=True, exist_ok=True)
        return root
    data = Path("/data")
    if data.exists() and os.path.ismount(data):
        return data
    return None


# Database files of earlier releases. They are *copied* on first start and never modified,
# so rolling back to the previous release keeps working with its own data.
_LEGACY_DB_NAMES = ("sports_news.db",)
_LEGACY_RELATIVE_DB = Path("data/news.db")
_SNAPSHOT_NAMES = ("autoposting.latest.db", "sports_news.latest.db")


def _usable(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def _copy_database(source: Path, destination: Path) -> None:
    """Consistent SQLite copy (includes the WAL). The source file is left untouched."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp = destination.with_name(destination.name + ".importing")
    temp.unlink(missing_ok=True)
    src, dst = sqlite3.connect(source, timeout=30), sqlite3.connect(temp)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    os.replace(temp, destination)


def _adopt(path: Path, candidates: list[Path]) -> None:
    if path.exists():
        return
    source = next((item for item in candidates if _usable(item)), None)
    if source is not None:
        _copy_database(source, path)


def resolve_database_path(settings: Settings) -> tuple[Path, bool]:
    """Return ``(database_path, persistent)`` and adopt legacy database files.

    * explicit ``DATABASE_PATH`` always wins;
    * on a mounted volume the database lives at ``<volume>/autoposting.db``;
    * otherwise ``data/autoposting.db`` (ephemeral, local development).
    """
    root = _volume_root()
    explicit = Path(settings.database_path) if settings.database_path else None
    # A relative DATABASE_PATH (the old ``data/news.db`` default) is ignored when a
    # volume is mounted, exactly like earlier releases did, so data stays durable.
    if explicit is not None and (root is None or (explicit.is_absolute() and root in explicit.resolve().parents)):
        path = explicit
        persistent = root is not None
    elif root is not None:
        path = root / DEFAULT_DB_NAME
        persistent = True
        # Newest data first: live legacy file, then durable snapshots, then the old local file.
        _adopt(
            path,
            [
                *(root / name for name in _LEGACY_DB_NAMES),
                *(root / "backups" / name for name in _SNAPSHOT_NAMES),
                _LEGACY_RELATIVE_DB,
            ],
        )
    else:
        path = Path("data") / DEFAULT_DB_NAME
        persistent = False
        _adopt(path, [_LEGACY_RELATIVE_DB])
    path.parent.mkdir(parents=True, exist_ok=True)
    return path, persistent
