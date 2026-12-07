"""Posts (``news`` table), their media and bot cards."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from app.core.timeutil import db_now, to_db
from app.db.database import Database

# Lifecycle
RECEIVED, READY, SCHEDULED, PUBLISHING, PUBLISHED, FAILED = "received", "ready", "scheduled", "publishing", "published", "failed"
REJECTED, SKIPPED, AI_ERROR, RAW, ADVERTISING, DUPLICATE = "rejected", "skipped", "ai_error", "raw", "advertising", "duplicate"
# Curation: collected without AI -> offered to a person -> approved (RECEIVED, then READY) or declined.
CANDIDATE, PROPOSED, DECLINED = "candidate", "proposed", "declined"

ACTIVE_STATUSES = (READY, SCHEDULED, PUBLISHING, PUBLISHED)  # count towards quotas
PUBLISHABLE_STATUSES = (READY, SCHEDULED, FAILED)
ARCHIVE_STATUSES = (PUBLISHED, SKIPPED, REJECTED, DECLINED, AI_ERROR, RAW, ADVERTISING, DUPLICATE)
# Posts count towards the period in which they were chosen, not in which they arrived.
_CHOSEN_AT = "COALESCE(selected_at, created_at)"

_UPDATABLE = {
    "rewritten_text",
    "score",
    "status",
    "scheduled_at",
    "published_at",
    "target_id",
    "last_error",
    "publish_attempts",
    "published_via",
    "published_target",
    "published_message_ids",
    "dedupe_key",
    "selected_at",
}


def fingerprint(text: str, user_id: int) -> str:
    normalized = " ".join((text or "").lower().split())
    return hashlib.sha256(f"{int(user_id)}:{normalized}".encode()).hexdigest()


class PostsRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ---- create / read ---------------------------------------------------------------
    async def seen(self, user_id: int, original_text: str) -> bool:
        return bool(await self.db.fetchval("SELECT 1 FROM news WHERE fingerprint=? LIMIT 1", (fingerprint(original_text, user_id),)))

    async def create(
        self,
        user_id: int,
        *,
        source: str,
        source_message_id: int,
        original_text: str,
        status: str,
        dedupe_key: str | None = None,
        origin_url: str | None = None,
        source_ref: dict | None = None,
        received_text: str | None = None,
    ) -> int | None:
        """Insert a candidate. Returns ``None`` when the same text already exists (race-safe).

        ``source_ref`` keeps what is needed to fetch the media or picture later, after approval.
        ``received_text`` is the text as it arrived, when ``original_text`` was cleaned: the same
        message must be recognised as seen whatever the cleaning does.
        """
        rowid, rowcount = await self.db.execute(
            """INSERT OR IGNORE INTO news
               (fingerprint, user_id, source, source_message_id, original_text, rewritten_text, score, status,
                dedupe_key, origin_url, source_ref, updated_at)
               VALUES (?,?,?,?,?,'',0,?,?,?,?,?)""",
            (
                fingerprint(received_text or original_text, user_id),
                int(user_id),
                source,
                int(source_message_id),
                original_text,
                status,
                dedupe_key,
                origin_url,
                json.dumps(source_ref) if source_ref else None,
                db_now(),
            ),
        )
        return int(rowid) if rowcount and rowid else None

    async def mention(self, user_id: int, post_id: int) -> None:
        """Another source told the same story: a sign that it matters."""
        await self.db.execute("UPDATE news SET mentions=mentions+1 WHERE id=? AND user_id=?", (int(post_id), int(user_id)))

    async def candidates(self, user_id: int, since: datetime, limit: int = 300) -> list[dict]:
        return await self.db.fetchall(
            "SELECT * FROM news WHERE user_id=? AND status='candidate' AND created_at>=? ORDER BY id DESC LIMIT ?",
            (int(user_id), to_db(since), int(limit)),
        )

    async def proposal(self, user_id: int) -> dict | None:
        """The news offered to the person and still waiting for an answer."""
        return await self.db.fetchone("SELECT * FROM news WHERE user_id=? AND status='proposed' ORDER BY id DESC LIMIT 1", (int(user_id),))

    async def count_candidates(self, user_id: int, since: datetime) -> int:
        return int(
            await self.db.fetchval(
                "SELECT COUNT(*) FROM news WHERE user_id=? AND status='candidate' AND created_at>=?",
                (int(user_id), to_db(since)),
                default=0,
            )
        )

    async def has_origin(self, user_id: int, urls: list[str]) -> bool:
        if not urls:
            return False
        placeholders = ",".join("?" for _ in urls)
        return bool(
            await self.db.fetchval(f"SELECT 1 FROM news WHERE user_id=? AND origin_url IN ({placeholders}) LIMIT 1", (int(user_id), *urls))
        )

    async def get(self, user_id: int, post_id: int) -> dict | None:
        return await self.db.fetchone("SELECT * FROM news WHERE id=? AND user_id=?", (int(post_id), int(user_id)))

    async def update(self, user_id: int, post_id: int, **fields: Any) -> None:
        items = [(key, value) for key, value in fields.items() if key in _UPDATABLE]
        if not items:
            return
        sql = "UPDATE news SET " + ", ".join(f"{key}=?" for key, _ in items) + ", updated_at=? WHERE id=? AND user_id=?"
        await self.db.execute(sql, [value for _, value in items] + [db_now(), int(post_id), int(user_id)])

    async def list(self, user_id: int, statuses: tuple[str, ...], *, limit: int = 30, order: str = "id DESC") -> list[dict]:
        placeholders = ",".join("?" for _ in statuses)
        return await self.db.fetchall(
            f"SELECT * FROM news WHERE user_id=? AND status IN ({placeholders}) ORDER BY {order} LIMIT ?",
            (int(user_id), *statuses, int(limit)),
        )

    async def recent_texts(self, user_id: int, since: datetime, limit: int = 250) -> list[dict]:
        return await self.db.fetchall(
            """SELECT id, source, dedupe_key, original_text, rewritten_text, status FROM news
               WHERE user_id=? AND created_at>=? AND status NOT IN ('raw','advertising')
               ORDER BY id DESC LIMIT ?""",
            (int(user_id), to_db(since), int(limit)),
        )

    # ---- quotas ------------------------------------------------------------------------
    async def count_active_between(self, user_id: int, start: datetime, end: datetime, *, source_prefix: str | None = None) -> int:
        placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
        extra = " AND source LIKE ?" if source_prefix else ""
        params: list[Any] = [int(user_id), to_db(start), to_db(end), *ACTIVE_STATUSES]
        if source_prefix:
            params.append(source_prefix + "%")
        return int(
            await self.db.fetchval(
                f"SELECT COUNT(*) FROM news WHERE user_id=? AND {_CHOSEN_AT}>=? AND {_CHOSEN_AT}<? AND status IN ({placeholders}){extra}",
                params,
                default=0,
            )
        )

    async def last_active_between(self, user_id: int, start: datetime, end: datetime) -> str | None:
        placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
        return await self.db.fetchval(
            f"""SELECT MAX({_CHOSEN_AT}) FROM news WHERE user_id=? AND {_CHOSEN_AT}>=? AND {_CHOSEN_AT}<?
                AND status IN ({placeholders})""",
            (int(user_id), to_db(start), to_db(end), *ACTIVE_STATUSES),
        )

    # ---- publication lifecycle ------------------------------------------------------------
    async def claim(self, user_id: int, post_id: int) -> bool:
        """Atomically move a publishable post to ``publishing``. Prevents double publication."""
        placeholders = ",".join("?" for _ in PUBLISHABLE_STATUSES)
        _, rowcount = await self.db.execute(
            f"""UPDATE news SET status='publishing', publish_attempts=publish_attempts+1, updated_at=?
                WHERE id=? AND user_id=? AND status IN ({placeholders})""",
            (db_now(), int(post_id), int(user_id), *PUBLISHABLE_STATUSES),
        )
        return rowcount == 1

    async def transition(self, user_id: int, post_id: int, allowed: tuple[str, ...], status: str, **fields: Any) -> bool:
        """Change status only if the post is still in one of ``allowed``.

        A check followed by an unconditional update could overwrite ``publishing`` or
        ``published`` and send the post a second time.
        """
        items = [("status", status), *((k, v) for k, v in fields.items() if k in _UPDATABLE), ("updated_at", db_now())]
        placeholders = ",".join("?" for _ in allowed)
        _, rowcount = await self.db.execute(
            f"UPDATE news SET {', '.join(f'{k}=?' for k, _ in items)} WHERE id=? AND user_id=? AND status IN ({placeholders})",
            [*(v for _, v in items), int(post_id), int(user_id), *allowed],
        )
        return rowcount == 1

    async def mark_published(self, user_id: int, post_id: int, *, via: str, target: str, message_ids: list[int]) -> None:
        now = db_now()
        await self.db.execute(
            """UPDATE news SET status='published', published_at=?, scheduled_at=NULL, last_error=NULL,
                   published_via=?, published_target=?, published_message_ids=?, updated_at=?
               WHERE id=? AND user_id=?""",
            (now, via, target, json.dumps(message_ids), now, int(post_id), int(user_id)),
        )

    async def mark_failed(
        self, user_id: int, post_id: int, error: str, *, retry_at: datetime | None = None, message_ids: list[int] | None = None
    ) -> None:
        status, scheduled = (SCHEDULED, to_db(retry_at)) if retry_at else (FAILED, None)
        await self.db.execute(
            """UPDATE news SET status=?, scheduled_at=?, last_error=?,
                   published_message_ids=COALESCE(?, published_message_ids), updated_at=? WHERE id=? AND user_id=?""",
            (status, scheduled, error[:1500], json.dumps(message_ids) if message_ids else None, db_now(), int(post_id), int(user_id)),
        )

    async def recover_interrupted(self) -> int:
        """Posts left in ``publishing`` by a crash may or may not be out: never auto-retry them."""
        _, rowcount = await self.db.execute(
            """UPDATE news SET status='failed', updated_at=?,
                   last_error='Публікацію перервано перезапуском. Перевір канал і повтори за потреби.'
               WHERE status='publishing'""",
            (db_now(),),
        )
        return rowcount

    async def next_due_at(self) -> str | None:
        return await self.db.fetchval("SELECT MIN(scheduled_at) FROM news WHERE status='scheduled' AND scheduled_at IS NOT NULL")

    async def due(self, now: datetime, limit: int = 20) -> list[dict]:
        return await self.db.fetchall(
            "SELECT * FROM news WHERE status='scheduled' AND scheduled_at<=? ORDER BY scheduled_at LIMIT ?",
            (to_db(now), int(limit)),
        )

    async def planned(self, user_id: int) -> list[dict]:
        return await self.db.fetchall(
            "SELECT id, source, target_id, scheduled_at FROM news WHERE user_id=? AND status='scheduled' AND scheduled_at IS NOT NULL",
            (int(user_id),),
        )

    async def published_since(self, user_id: int, target_ref: str, since: datetime) -> list[str]:
        rows = await self.db.fetchall(
            "SELECT published_at FROM news WHERE user_id=? AND status='published' AND published_target=? AND published_at>=?",
            (int(user_id), target_ref, to_db(since)),
        )
        return [row["published_at"] for row in rows]

    # ---- media ------------------------------------------------------------------------------
    async def media(self, post_id: int) -> list[dict]:
        return await self.db.fetchall("SELECT * FROM news_media WHERE news_id=? ORDER BY position", (int(post_id),))

    async def media_summary(self, post_ids: list[int]) -> dict[int, list[dict]]:
        if not post_ids:
            return {}
        placeholders = ",".join("?" for _ in post_ids)
        rows = await self.db.fetchall(f"SELECT * FROM news_media WHERE news_id IN ({placeholders}) ORDER BY news_id, position", post_ids)
        result: dict[int, list[dict]] = {}
        for row in rows:
            result.setdefault(int(row["news_id"]), []).append(row)
        return result

    async def replace_media(self, post_id: int, items: list[dict]) -> None:
        async with self.db.transaction() as tx:
            await tx.execute("DELETE FROM news_media WHERE news_id=?", (int(post_id),))
            for position, item in enumerate(items):
                await tx.execute(
                    """INSERT INTO news_media(news_id, position, source_message_id, media_type, original_file_id,
                                              edited_file_id, edit_status, edit_error) VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        int(post_id),
                        position,
                        item.get("source_message_id"),
                        item["media_type"],
                        item["original_file_id"],
                        item.get("edited_file_id"),
                        item.get("edit_status") or "original",
                        item.get("edit_error"),
                    ),
                )

    async def set_media_edit(self, media_id: int, edited_file_id: str | None, error: str | None = None) -> None:
        status = "edited" if edited_file_id else ("error" if error else "original")
        await self.db.execute(
            "UPDATE news_media SET edited_file_id=?, edit_status=?, edit_error=?, updated_at=? WHERE id=?",
            (edited_file_id, status, error, db_now(), int(media_id)),
        )

    async def restore_media(self, post_id: int) -> None:
        await self.db.execute(
            """UPDATE news_media SET edited_file_id=NULL, edit_status='original', edit_error=NULL, updated_at=?
               WHERE news_id=?""",
            (db_now(), int(post_id)),
        )

    # ---- bot cards ----------------------------------------------------------------------------
    async def set_card(
        self, post_id: int, chat_id: int, message_id: int, *, kind: str = "text", media_message_ids: list[int] | None = None
    ) -> None:
        await self.db.execute(
            """INSERT INTO post_cards(news_id, chat_id, message_id, kind, media_message_ids) VALUES (?,?,?,?,?)
               ON CONFLICT(news_id) DO UPDATE SET chat_id=excluded.chat_id, message_id=excluded.message_id,
                   kind=excluded.kind, media_message_ids=excluded.media_message_ids""",
            (int(post_id), int(chat_id), int(message_id), kind, json.dumps(media_message_ids or [])),
        )

    async def set_ref(self, post_id: int, ref: dict) -> None:
        await self.db.execute("UPDATE news SET source_ref=? WHERE id=?", (json.dumps(ref), int(post_id)))

    async def source_ref(self, post_id: int) -> dict:
        value = await self.db.fetchval("SELECT source_ref FROM news WHERE id=?", (int(post_id),))
        return json.loads(value) if value else {}

    async def card(self, post_id: int) -> dict | None:
        row = await self.db.fetchone("SELECT * FROM post_cards WHERE news_id=?", (int(post_id),))
        if row:
            row["media_message_ids"] = json.loads(row.get("media_message_ids") or "[]")
        return row

    # ---- analytics ------------------------------------------------------------------------------
    async def stats(self, user_id: int) -> dict[str, Any]:
        rows = await self.db.fetchall("SELECT status, COUNT(*) AS c FROM news WHERE user_id=? GROUP BY status", (int(user_id),))
        result: dict[str, Any] = {row["status"]: int(row["c"]) for row in rows}
        result["total"] = sum(v for v in result.values() if isinstance(v, int))
        result["today"] = int(
            await self.db.fetchval(
                "SELECT COUNT(*) FROM news WHERE user_id=? AND created_at>=datetime('now','start of day')", (int(user_id),), default=0
            )
        )
        avg = await self.db.fetchval("SELECT AVG(score) FROM news WHERE user_id=? AND score>0", (int(user_id),), default=0)
        result["avg_score"] = round(float(avg or 0), 1)
        return result

    async def analytics(self, user_id: int) -> dict[str, Any]:
        days = await self.db.fetchall(
            """WITH RECURSIVE dates(d) AS (
                   SELECT date('now','-6 day') UNION ALL SELECT date(d,'+1 day') FROM dates WHERE d < date('now'))
               SELECT d AS day,
                      COUNT(n.id) AS total,
                      SUM(CASE WHEN n.status='published' THEN 1 ELSE 0 END) AS published
               FROM dates LEFT JOIN news n ON date(n.created_at)=d AND n.user_id=?
               GROUP BY d ORDER BY d""",
            (int(user_id),),
        )
        sources = await self.db.fetchall(
            """SELECT source, COUNT(*) AS count, SUM(CASE WHEN status IN ('ready','scheduled','published') THEN 1 ELSE 0 END) AS accepted
               FROM news WHERE user_id=? AND created_at>=datetime('now','-7 day')
               GROUP BY source ORDER BY count DESC LIMIT 10""",
            (int(user_id),),
        )
        return {"days": days, "sources": sources}
