"""Users, workspace settings, sources, publication targets and routes."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, fields
from typing import Any

from app.core.text import safe_signature
from app.db.database import Database

PERIODS: dict[str, tuple[int, int, str, int]] = {
    # key: (start hour, end hour, label, default quota)
    "morning": (6, 12, "🌅 Ранок 06:00–12:00", 1),
    "day": (12, 18, "☀️ День 12:00–18:00", 2),
    "evening": (18, 24, "🌙 Вечір 18:00–00:00", 3),
}


@dataclass(frozen=True)
class Preset:
    """A ready-made posting rhythm, so nobody has to tune six numbers by hand."""

    label: str
    quotas: dict[str, int]
    delay: int


PRESETS: dict[str, Preset] = {
    "calm": Preset("Спокійно", {"morning": 1, "day": 1, "evening": 1}, 120),
    "normal": Preset("Звичайно", {"morning": 1, "day": 2, "evening": 3}, 60),
    "active": Preset("Активно", {"morning": 3, "day": 4, "evening": 5}, 30),
}


def matching_preset(quotas: dict[str, int], delays: dict[str, int]) -> str | None:
    """Key of the preset these numbers correspond to, or ``None`` for a custom rhythm."""
    for key, preset in PRESETS.items():
        if quotas == preset.quotas and set(delays.values()) == {preset.delay}:
            return key
    return None


_SOURCE_RE = re.compile(r"^[a-z0-9_]{4,64}$")
_PUBLIC_REF_RE = re.compile(r"^@?[A-Za-z0-9_]{4,64}$")
_NUMERIC_REF_RE = re.compile(r"^-?\d{5,20}$")


def normalize_source(value: str) -> str:
    value = (value or "").strip()
    value = re.sub(r"^(?:https?://)?(?:www\.)?(?:t|telegram)\.me/", "", value, flags=re.I)
    value = value.split("?", 1)[0].strip("/ ").lstrip("@").lower()
    if not _SOURCE_RE.fullmatch(value):
        raise ValueError("Потрібен публічний @username Telegram-каналу")
    return value


def normalize_target(value: str) -> str:
    value = (value or "").strip()
    value = re.sub(r"^(?:https?://)?(?:www\.)?(?:t|telegram)\.me/", "@", value, flags=re.I)
    value = value.split("?", 1)[0].strip("/ ")
    if _NUMERIC_REF_RE.fullmatch(value):
        return value
    if _PUBLIC_REF_RE.fullmatch(value):
        return "@" + value.lstrip("@")
    raise ValueError("Вкажи @username каналу або його числовий ID (-100…)")


def public_url(channel_ref: str | None) -> str | None:
    ref = (channel_ref or "").strip()
    if _PUBLIC_REF_RE.fullmatch(ref):
        return f"https://t.me/{ref.lstrip('@')}"
    return None


def _as_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on", "auto"}


def _as_int(value: str | None, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(value))) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


@dataclass
class WorkspaceSettings:
    """Typed view over ``user_settings`` rows with defaults and validation."""

    publish_auto: bool = False
    photo_auto: bool = False
    paused: bool = False
    require_media: bool = True
    text_prompt: str = ""
    emoji_prompt: str = ""
    image_prompt: str = ""
    channel_topic: str = ""
    brand_logo_b64: str = ""
    template_enabled: bool = False
    selected_template_id: int | None = None
    quotas: dict[str, int] = field(default_factory=lambda: {k: v[3] for k, v in PERIODS.items()})
    delays: dict[str, int] = field(default_factory=lambda: dict.fromkeys(PERIODS, 60))
    web_enabled: bool = False
    web_min_score: int = 62
    web_max_per_day: int = 8
    fixtures_enabled: bool = False
    openai_key_encrypted: str = ""
    autopilot: bool = False  # off: every chosen news waits for the person's approval
    autopilot_offered: bool = False

    @classmethod
    def from_rows(cls, raw: dict[str, str], *, publish_default: bool, web_score: int, web_daily: int) -> WorkspaceSettings:
        selected = raw.get("selected_template_id", "")
        return cls(
            publish_auto=(raw.get("publish_mode") or ("auto" if publish_default else "manual")) == "auto",
            photo_auto=raw.get("photo_edit_mode") == "auto",
            paused=_as_bool(raw.get("processing_paused"), False),
            require_media=_as_bool(raw.get("require_media"), True),
            text_prompt=raw.get("text_prompt_custom", ""),
            emoji_prompt=raw.get("emoji_prompt_custom", ""),
            image_prompt=raw.get("image_prompt_custom", ""),
            channel_topic=raw.get("channel_topic", ""),
            brand_logo_b64=raw.get("brand_logo_b64", ""),
            template_enabled=(raw.get("template_mode") or "off") == "on",
            selected_template_id=int(selected) if str(selected).isdigit() else None,
            quotas={k: _as_int(raw.get(f"quota_{k}"), v[3], 0, 20) for k, v in PERIODS.items()},
            delays={k: _as_int(raw.get(f"quota_delay_{k}"), 60, 0, 360) for k in PERIODS},
            web_enabled=_as_bool(raw.get("web_sources_enabled"), False),
            web_min_score=_as_int(raw.get("web_min_score"), web_score, 40, 95),
            web_max_per_day=_as_int(raw.get("web_max_per_day"), web_daily, 1, 20),
            fixtures_enabled=_as_bool(raw.get("daily_fixtures_enabled"), False),
            openai_key_encrypted=raw.get("openai_api_key_encrypted", ""),
            autopilot=raw.get("selection_mode") == "autopilot",
            autopilot_offered=_as_bool(raw.get("autopilot_offered"), False),
        )


# Public setting keys that API/bot callers may write, with validators.
SETTING_KEYS: dict[str, Any] = {
    "publish_mode": lambda v: v if v in {"auto", "manual"} else None,
    "photo_edit_mode": lambda v: v if v in {"auto", "manual"} else None,
    "processing_paused": lambda v: "true" if _as_bool(v, False) else "false",
    "require_media": lambda v: "true" if _as_bool(v, True) else "false",
    "text_prompt_custom": lambda v: str(v)[:8000],
    "emoji_prompt_custom": lambda v: str(v)[:8000],
    "image_prompt_custom": lambda v: str(v)[:8000],
    "channel_topic": lambda v: str(v)[:600],
    "brand_logo_b64": lambda v: str(v),
    "template_mode": lambda v: v if v in {"on", "off"} else None,
    "selected_template_id": lambda v: str(v) if str(v).isdigit() or v == "" else None,
    "web_sources_enabled": lambda v: "true" if _as_bool(v, False) else "false",
    "web_min_score": lambda v: str(_as_int(v, 62, 40, 95)),
    "web_max_per_day": lambda v: str(_as_int(v, 8, 1, 20)),
    "daily_fixtures_enabled": lambda v: "true" if _as_bool(v, False) else "false",
    "openai_api_key_encrypted": lambda v: str(v),
    "selection_mode": lambda v: v if v in {"approve", "autopilot"} else None,
    "autopilot_offered": lambda v: "true" if _as_bool(v, False) else "false",
    **{f"quota_{k}": (lambda v: str(_as_int(v, 1, 0, 20))) for k in PERIODS},
    **{f"quota_delay_{k}": (lambda v: str(_as_int(v, 60, 0, 360))) for k in PERIODS},
}


class WorkspaceRepo:
    def __init__(self, db: Database, *, owner_id: int | None, publish_default: bool, web_score: int, web_daily: int) -> None:
        self.db = db
        self.owner_id = owner_id
        self._defaults = {"publish_default": publish_default, "web_score": web_score, "web_daily": web_daily}
        self._settings_cache: dict[int, WorkspaceSettings] = {}
        self._active_users: set[int] | None = None

    # ---- users ------------------------------------------------------------------
    async def ensure_owner(self) -> None:
        if not self.owner_id:
            return
        await self.db.execute(
            """INSERT INTO users(telegram_user_id, role, display_name, is_active) VALUES (?, 'owner', 'Owner', 1)
               ON CONFLICT(telegram_user_id) DO UPDATE SET role='owner', is_active=1""",
            (self.owner_id,),
        )
        self._active_users = None

    async def add_user(self, user_id: int, display_name: str = "") -> None:
        await self.db.execute(
            """INSERT INTO users(telegram_user_id, role, display_name, is_active) VALUES (?, 'user', ?, 1)
               ON CONFLICT(telegram_user_id) DO UPDATE SET display_name=excluded.display_name, is_active=1""",
            (int(user_id), display_name.strip()[:120]),
        )
        self._active_users = None

    async def set_user_active(self, user_id: int, active: bool) -> None:
        if self.owner_id and int(user_id) == self.owner_id:
            return
        await self.db.execute("UPDATE users SET is_active=? WHERE telegram_user_id=?", (int(active), int(user_id)))
        self._active_users = None

    async def get_user(self, user_id: int) -> dict | None:
        return await self.db.fetchone("SELECT * FROM users WHERE telegram_user_id=?", (int(user_id),))

    async def list_users(self, *, active_only: bool = False) -> list[dict]:
        where = "WHERE is_active=1" if active_only else ""
        return await self.db.fetchall(f"SELECT * FROM users {where} ORDER BY CASE role WHEN 'owner' THEN 0 ELSE 1 END, created_at")

    async def active_user_ids(self) -> set[int]:
        if self._active_users is None:
            rows = await self.db.fetchall("SELECT telegram_user_id FROM users WHERE is_active=1")
            ids = {int(row["telegram_user_id"]) for row in rows}
            if self.owner_id:
                ids.add(self.owner_id)
            self._active_users = ids
        return set(self._active_users)

    async def is_authorized(self, user_id: int | None) -> bool:
        return bool(user_id) and int(user_id) in await self.active_user_ids()

    # ---- settings ---------------------------------------------------------------
    async def settings(self, user_id: int) -> WorkspaceSettings:
        cached = self._settings_cache.get(int(user_id))
        if cached is not None:
            return cached
        rows = await self.db.fetchall("SELECT key, value FROM user_settings WHERE user_id=?", (int(user_id),))
        result = WorkspaceSettings.from_rows({r["key"]: r["value"] for r in rows}, **self._defaults)
        self._settings_cache[int(user_id)] = result
        return result

    async def set_setting(self, user_id: int, key: str, value: Any) -> None:
        validator = SETTING_KEYS.get(key)
        if validator is None:
            raise KeyError(f"Unknown setting {key}")
        normalized = validator(value)
        if normalized is None:
            raise ValueError(f"Invalid value for {key}")
        await self.db.execute(
            "INSERT INTO user_settings(user_id, key, value) VALUES (?,?,?) ON CONFLICT(user_id, key) DO UPDATE SET value=excluded.value",
            (int(user_id), key, normalized),
        )
        self._settings_cache.pop(int(user_id), None)

    async def users_with_setting(self, key: str, value: str) -> list[int]:
        rows = await self.db.fetchall(
            """SELECT s.user_id FROM user_settings s JOIN users u ON u.telegram_user_id=s.user_id
               WHERE s.key=? AND s.value=? AND u.is_active=1""",
            (key, value),
        )
        return [int(row["user_id"]) for row in rows]

    async def encrypted_keys(self) -> list[dict]:
        return await self.db.fetchall("SELECT user_id, value FROM user_settings WHERE key='openai_api_key_encrypted' AND value<>''")

    # ---- global key/value (service state) -----------------------------------------
    async def get_global(self, key: str, default: str = "") -> str:
        return str(await self.db.fetchval("SELECT value FROM settings WHERE key=?", (key,), default=default))

    async def set_global(self, key: str, value: str) -> None:
        await self.db.execute(
            "INSERT INTO settings(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    # ---- sources -------------------------------------------------------------------
    async def list_sources(self, user_id: int) -> list[dict]:
        """Active sources with their *effective* target: explicit route, otherwise the default channel."""
        rows = await self.db.fetchall(
            """SELECT s.*, t.id AS target_id FROM user_sources s
               LEFT JOIN target_source_routes r ON r.user_id=s.user_id AND lower(r.username)=lower(s.username)
               LEFT JOIN user_targets t ON t.id=r.target_id AND t.user_id=s.user_id AND t.is_active=1
               WHERE s.user_id=? AND s.is_active=1 ORDER BY s.username""",
            (int(user_id),),
        )
        default = await self.default_target(user_id)
        for row in rows:
            row["routed"] = row["target_id"] is not None
            if row["target_id"] is None and default:
                row["target_id"] = default["id"]
        return rows

    async def count_sources(self, user_id: int) -> int:
        return int(await self.db.fetchval("SELECT COUNT(*) FROM user_sources WHERE user_id=? AND is_active=1", (int(user_id),), default=0))

    async def add_source(self, user_id: int, username: str, target_id: int | None = None) -> str:
        name = normalize_source(username)
        async with self.db.transaction() as tx:
            if target_id is not None:
                owned = await tx.fetchval(
                    "SELECT 1 FROM user_targets WHERE id=? AND user_id=? AND is_active=1", (int(target_id), int(user_id))
                )
                if not owned:
                    raise ValueError("Канал публікації не знайдено")
            await tx.execute(
                """INSERT INTO user_sources(user_id, username, is_active) VALUES (?,?,1)
                   ON CONFLICT(user_id, username) DO UPDATE SET is_active=1""",
                (int(user_id), name),
            )
            if target_id is not None:
                await tx.execute(
                    """INSERT INTO target_source_routes(user_id, target_id, username) VALUES (?,?,?)
                       ON CONFLICT(user_id, username) DO UPDATE SET target_id=excluded.target_id""",
                    (int(user_id), int(target_id), name),
                )
        return name

    async def route_source(self, user_id: int, source_id: int, target_id: int) -> None:
        async with self.db.transaction() as tx:
            source = await tx.fetchone("SELECT username FROM user_sources WHERE id=? AND user_id=?", (int(source_id), int(user_id)))
            target = await tx.fetchval(
                "SELECT 1 FROM user_targets WHERE id=? AND user_id=? AND is_active=1", (int(target_id), int(user_id))
            )
            if not source or not target:
                raise ValueError("Джерело або канал не знайдено")
            await tx.execute(
                """INSERT INTO target_source_routes(user_id, target_id, username) VALUES (?,?,?)
                   ON CONFLICT(user_id, username) DO UPDATE SET target_id=excluded.target_id""",
                (int(user_id), int(target_id), str(source["username"]).lower()),
            )

    async def delete_source(self, user_id: int, source_id: int) -> None:
        async with self.db.transaction() as tx:
            row = await tx.fetchone("SELECT username FROM user_sources WHERE id=? AND user_id=?", (int(source_id), int(user_id)))
            if not row:
                return
            await tx.execute(
                "DELETE FROM target_source_routes WHERE user_id=? AND lower(username)=?",
                (int(user_id), str(row["username"]).lower()),
            )
            await tx.execute("DELETE FROM user_sources WHERE id=? AND user_id=?", (int(source_id), int(user_id)))

    async def all_active_sources(self) -> dict[str, list[int]]:
        """``{username: [subscriber user ids]}`` for every active source of every active user."""
        rows = await self.db.fetchall(
            """SELECT lower(s.username) AS username, s.user_id FROM user_sources s
               JOIN users u ON u.telegram_user_id=s.user_id
               WHERE s.is_active=1 AND u.is_active=1"""
        )
        result: dict[str, list[int]] = {}
        for row in rows:
            result.setdefault(row["username"], []).append(int(row["user_id"]))
        return result

    async def seed_sources(self, user_id: int, usernames: list[str]) -> None:
        async with self.db.transaction() as tx:
            for username in usernames:
                await tx.execute(
                    "INSERT OR IGNORE INTO user_sources(user_id, username, is_active) VALUES (?,?,1)",
                    (int(user_id), normalize_source(username)),
                )

    # ---- targets --------------------------------------------------------------------
    async def list_targets(self, user_id: int) -> list[dict]:
        rows = await self.db.fetchall(
            "SELECT * FROM user_targets WHERE user_id=? AND is_active=1 ORDER BY is_default DESC, id", (int(user_id),)
        )
        counts: dict[int, int] = {}
        for source in await self.list_sources(user_id):
            if source["target_id"] is not None:
                counts[source["target_id"]] = counts.get(source["target_id"], 0) + 1
        for row in rows:
            row["url"] = public_url(row.get("channel_ref"))
            row["source_count"] = counts.get(row["id"], 0)
        return rows

    async def get_target(self, user_id: int, target_id: int) -> dict | None:
        return await self.db.fetchone("SELECT * FROM user_targets WHERE id=? AND user_id=? AND is_active=1", (int(target_id), int(user_id)))

    async def add_target(self, user_id: int, channel_ref: str, title: str = "") -> int:
        ref = normalize_target(channel_ref)
        async with self.db.transaction() as tx:
            has_default = await tx.fetchval("SELECT 1 FROM user_targets WHERE user_id=? AND is_active=1 AND is_default=1", (int(user_id),))
            await tx.execute(
                """INSERT INTO user_targets(user_id, channel_ref, title, is_default, is_active) VALUES (?,?,?,?,1)
                   ON CONFLICT(user_id, channel_ref) DO UPDATE SET title=excluded.title, is_active=1""",
                (int(user_id), ref, title.strip()[:160], 0 if has_default else 1),
            )
            return int(await tx.fetchval("SELECT id FROM user_targets WHERE user_id=? AND channel_ref=?", (int(user_id), ref)))

    async def update_target(self, user_id: int, target_id: int, *, title: str | None = None, signature_html: str | None = None) -> None:
        if title is not None:
            await self.db.execute(
                "UPDATE user_targets SET title=? WHERE id=? AND user_id=?", (title.strip()[:160], int(target_id), int(user_id))
            )
        if signature_html is not None:
            signature = safe_signature(signature_html)
            if len(signature) > 1000:
                # Cutting HTML could leave an open tag, and Telegram would refuse every post.
                raise ValueError("Підпис задовгий (до 1000 символів разом з розміткою)")
            await self.db.execute(
                "UPDATE user_targets SET signature_html=? WHERE id=? AND user_id=?",
                (signature or None, int(target_id), int(user_id)),
            )

    async def set_default_target(self, user_id: int, target_id: int) -> None:
        async with self.db.transaction() as tx:
            if not await tx.fetchval("SELECT 1 FROM user_targets WHERE id=? AND user_id=? AND is_active=1", (int(target_id), int(user_id))):
                raise ValueError("Канал не знайдено")
            await tx.execute(
                "UPDATE user_targets SET is_default=CASE WHEN id=? THEN 1 ELSE 0 END WHERE user_id=?",
                (int(target_id), int(user_id)),
            )

    async def delete_target(self, user_id: int, target_id: int) -> None:
        async with self.db.transaction() as tx:
            was_default = await tx.fetchval(
                "SELECT is_default FROM user_targets WHERE id=? AND user_id=?", (int(target_id), int(user_id)), default=0
            )
            await tx.execute("DELETE FROM target_source_routes WHERE user_id=? AND target_id=?", (int(user_id), int(target_id)))
            await tx.execute("DELETE FROM user_targets WHERE id=? AND user_id=?", (int(target_id), int(user_id)))
            if was_default:
                await tx.execute(
                    """UPDATE user_targets SET is_default=1 WHERE id=(
                         SELECT id FROM user_targets WHERE user_id=? AND is_active=1 ORDER BY id LIMIT 1)""",
                    (int(user_id),),
                )

    async def default_target(self, user_id: int) -> dict | None:
        return await self.db.fetchone(
            "SELECT * FROM user_targets WHERE user_id=? AND is_active=1 ORDER BY is_default DESC, id LIMIT 1",
            (int(user_id),),
        )

    async def resolve_target(self, user_id: int, *, source: str | None, target_id: int | None = None) -> dict | None:
        """Explicit per-post target -> source route -> workspace default."""
        if target_id:
            target = await self.get_target(user_id, int(target_id))
            if target:
                return target
        name = (source or "").strip().lstrip("@").lower()
        if name and not name.startswith("web:"):
            routed = await self.db.fetchone(
                """SELECT t.* FROM target_source_routes r
                   JOIN user_targets t ON t.id=r.target_id AND t.user_id=r.user_id AND t.is_active=1
                   WHERE r.user_id=? AND lower(r.username)=? LIMIT 1""",
                (int(user_id), name),
            )
            if routed:
                return routed
        return await self.default_target(user_id)


def settings_field_names() -> list[str]:
    return [f.name for f in fields(WorkspaceSettings)]
