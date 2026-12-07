"""Editorial learning data, usage counters, templates, emoji aliases and misc service tables."""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime

from app.core.timeutil import db_now, to_db
from app.db.database import Database

REJECTION_REASONS = {
    "stale": "Неактуальна / запізніла новина",
    "weak": "Слабка / нецікава новина",
    "duplicate": "Повтор або вже було",
    "topic": "Не підходить тематика",
    "bad_source": "Не довіряю / слабке джерело",
}


def normalize_alias(value: str) -> str:
    value = unicodedata.normalize("NFKD", value or "")
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.casefold().replace("’", "'")
    value = re.sub(r"[^a-zа-яіїєґ0-9' ]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


class FeedbackRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ---- editorial corrections ---------------------------------------------------------
    async def add_correction(self, user_id: int, post_id: int, original: str, ai_text: str, corrected: str) -> None:
        await self.db.execute(
            "INSERT INTO editorial_feedback(user_id, news_id, original_text, ai_text, corrected_text) VALUES (?,?,?,?,?)",
            (int(user_id), int(post_id), original or "", ai_text or "", corrected),
        )

    async def corrections(self, user_id: int, limit: int = 6) -> list[dict]:
        return await self.db.fetchall(
            "SELECT ai_text, corrected_text FROM editorial_feedback WHERE user_id=? ORDER BY id DESC LIMIT ?",
            (int(user_id), int(limit)),
        )

    async def corrections_count(self, user_id: int) -> int:
        return int(await self.db.fetchval("SELECT COUNT(*) FROM editorial_feedback WHERE user_id=?", (int(user_id),), default=0))

    # ---- choices among raw news (they teach the ranking, no AI involved) --------------------------
    async def add_selection(self, user_id: int, post: dict, decision: str, reason: str = "", *, first_offer: bool) -> None:
        await self.db.execute(
            """INSERT INTO selection_feedback(user_id, news_id, source, tokens, decision, reason, first_offer)
               VALUES (?,?,?,?,?,?,?)""",
            (
                int(user_id),
                post.get("id"),
                str(post.get("source") or ""),
                post.get("dedupe_key") or "",
                decision,
                reason.strip()[:300],
                int(first_offer),
            ),
        )

    async def selections(self, user_id: int, limit: int = 400) -> list[dict]:
        return await self.db.fetchall(
            "SELECT source, tokens, decision, reason, first_offer FROM selection_feedback WHERE user_id=? ORDER BY id DESC LIMIT ?",
            (int(user_id), int(limit)),
        )

    # ---- rejections ------------------------------------------------------------------------------
    async def add_rejection(self, user_id: int, post: dict, reason: str) -> None:
        await self.db.execute(
            """INSERT INTO rejection_feedback(user_id, news_id, source, original_text, rewritten_text, reason)
               VALUES (?,?,?,?,?,?)""",
            (
                int(user_id),
                post.get("id"),
                post.get("source"),
                post.get("original_text") or "",
                post.get("rewritten_text") or "",
                reason.strip()[:1200],
            ),
        )

    async def rejections(self, user_id: int, limit: int = 8) -> list[dict]:
        return await self.db.fetchall(
            "SELECT source, original_text, rewritten_text, reason FROM rejection_feedback WHERE user_id=? ORDER BY id DESC LIMIT ?",
            (int(user_id), int(limit)),
        )

    # ---- usage counters -------------------------------------------------------------------------
    async def bump(self, user_id: int, key: str, amount: int = 1) -> None:
        await self.db.execute(
            """INSERT INTO usage_stats(user_id, key, value, updated_at) VALUES (?,?,?,?)
               ON CONFLICT(user_id, key) DO UPDATE SET value=value+excluded.value, updated_at=excluded.updated_at""",
            (int(user_id), key, int(amount), db_now()),
        )

    async def usage(self, user_id: int) -> dict[str, int]:
        rows = await self.db.fetchall("SELECT key, value FROM usage_stats WHERE user_id=?", (int(user_id),))
        return {row["key"]: int(row["value"]) for row in rows}

    # ---- image templates ----------------------------------------------------------------------------
    async def add_template(self, user_id: int, name: str, data: bytes) -> int:
        rowid, _ = await self.db.execute(
            "INSERT INTO custom_image_templates(user_id, name, image_blob) VALUES (?,?,?)",
            (int(user_id), name.strip()[:120] or "Template", data),
        )
        return int(rowid)

    async def templates(self, user_id: int) -> list[dict]:
        return await self.db.fetchall(
            "SELECT id, name, created_at FROM custom_image_templates WHERE user_id=? ORDER BY id DESC LIMIT 30",
            (int(user_id),),
        )

    async def template_blob(self, user_id: int, template_id: int) -> bytes | None:
        value = await self.db.fetchval(
            "SELECT image_blob FROM custom_image_templates WHERE id=? AND user_id=?", (int(template_id), int(user_id))
        )
        return bytes(value) if value else None

    async def delete_template(self, user_id: int, template_id: int) -> None:
        await self.db.execute("DELETE FROM custom_image_templates WHERE id=? AND user_id=?", (int(template_id), int(user_id)))

    # ---- premium emoji aliases (shared knowledge) ------------------------------------------------------
    async def remember_alias(self, alias: str, emoji_id: str, fallback: str, *, source: str, confidence: int) -> None:
        alias = (alias or "").strip(" \t\n:—–-|•·")
        norm = normalize_alias(alias)
        if len(norm) < 2 or not str(emoji_id).isdigit():
            return
        await self.db.execute(
            """INSERT INTO premium_emoji_aliases(alias, alias_norm, emoji_id, fallback, source, confidence, seen_count, updated_at)
               VALUES (?,?,?,?,?,?,1,?)
               ON CONFLICT(alias_norm) DO UPDATE SET emoji_id=excluded.emoji_id, fallback=excluded.fallback,
                   source=excluded.source, confidence=MAX(confidence, excluded.confidence),
                   seen_count=seen_count+1, updated_at=excluded.updated_at""",
            (alias[:96], norm[:96], str(emoji_id), (fallback or "⚽")[:8], source[:64], max(1, min(100, confidence)), db_now()),
        )

    async def resolve_alias(self, aliases: list[str]) -> dict | None:
        for norm in (normalize_alias(a) for a in aliases):
            if not norm:
                continue
            row = await self.db.fetchone(
                "SELECT emoji_id, fallback FROM premium_emoji_aliases WHERE alias_norm=? ORDER BY confidence DESC LIMIT 1",
                (norm,),
            )
            if row:
                return row
        return None

    async def emoji_palette(self, user_id: int, limit: int = 24) -> list[str]:
        """Recent custom-emoji HTML snippets used in this workspace's posts and corrections."""
        rows = await self.db.fetchall(
            """SELECT rewritten_text AS t FROM news WHERE user_id=? AND rewritten_text LIKE '%tg-emoji%'
               ORDER BY id DESC LIMIT 60""",
            (int(user_id),),
        )
        rows += await self.db.fetchall(
            "SELECT corrected_text AS t FROM editorial_feedback WHERE user_id=? AND corrected_text LIKE '%tg-emoji%' ORDER BY id DESC LIMIT 30",
            (int(user_id),),
        )
        return [row["t"] or "" for row in rows][: limit * 4]

    # ---- daily fixtures ledger ------------------------------------------------------------------------
    async def fixtures_status(self, day: str, user_id: int) -> dict | None:
        return await self.db.fetchone("SELECT * FROM daily_match_posts WHERE day=? AND user_id=?", (day, int(user_id)))

    async def record_fixtures(self, day: str, user_id: int, status: str, fixture_ids: list[str], text: str = "", error: str = "") -> None:
        await self.db.execute(
            """INSERT INTO daily_match_posts(day, user_id, status, fixture_ids, post_text, published_at, error)
               VALUES (?,?,?,?,?,CASE WHEN ?='published' THEN ? END,?)
               ON CONFLICT(day, user_id) DO UPDATE SET status=excluded.status, fixture_ids=excluded.fixture_ids,
                   post_text=excluded.post_text, published_at=COALESCE(excluded.published_at, published_at),
                   error=excluded.error""",
            (day, int(user_id), status, json.dumps(fixture_ids), text, status, db_now(), error[:1000]),
        )

    # ---- bot chat cleanup ---------------------------------------------------------------------------------
    async def track_message(self, chat_id: int, message_id: int) -> None:
        if int(chat_id) <= 0:  # never touch channels/groups
            return
        await self.db.execute(
            "INSERT OR IGNORE INTO bot_message_cleanup(chat_id, message_id, created_at) VALUES (?,?,?)",
            (int(chat_id), int(message_id), db_now()),
        )

    async def expired_messages(self, before: datetime, limit: int = 300) -> list[tuple[int, int]]:
        """Tracked private-chat messages older than ``before``, except cards of posts still awaiting action."""
        rows = await self.db.fetchall(
            "SELECT chat_id, message_id FROM bot_message_cleanup WHERE created_at<=? ORDER BY created_at LIMIT ?",
            (to_db(before), int(limit)),
        )
        cards = await self.db.fetchall(
            """SELECT p.chat_id, p.message_id, p.media_message_ids FROM post_cards p JOIN news n ON n.id=p.news_id
               WHERE n.status IN ('ready','scheduled','failed','proposed')"""
        )
        keep: set[tuple[int, int]] = set()
        for card in cards:
            keep.add((int(card["chat_id"]), int(card["message_id"])))
            keep.update((int(card["chat_id"]), int(mid)) for mid in json.loads(card["media_message_ids"] or "[]"))
        expired = [(int(r["chat_id"]), int(r["message_id"])) for r in rows]
        return [item for item in expired if item not in keep]

    async def forget_messages(self, items: list[tuple[int, int]]) -> None:
        if not items:
            return
        async with self.db.transaction() as tx:
            await tx.executemany("DELETE FROM bot_message_cleanup WHERE chat_id=? AND message_id=?", items)
