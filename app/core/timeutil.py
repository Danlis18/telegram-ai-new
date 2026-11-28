"""Time helpers. The database stores UTC as ``YYYY-MM-DD HH:MM:SS`` (SQLite CURRENT_TIMESTAMP format)."""

from __future__ import annotations

from datetime import UTC, datetime

DB_FORMAT = "%Y-%m-%d %H:%M:%S"


def utc_now() -> datetime:
    return datetime.now(UTC)


def to_db(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime(DB_FORMAT)


def db_now() -> str:
    return to_db(utc_now())


def from_db(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip().replace("T", " ").replace("Z", "")
    try:
        parsed = datetime.strptime(text[:19], DB_FORMAT)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def iso(value: str | None) -> str | None:
    """DB timestamp -> ISO 8601 with explicit UTC offset (for API clients)."""
    parsed = from_db(value)
    return parsed.isoformat() if parsed else None
