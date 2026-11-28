"""Single shared SQLite connection.

One aiosqlite connection (= one worker thread) serves the whole process. Writes and
transactions are serialised with an asyncio lock so statements from concurrent
coroutines never leak into another coroutine's transaction.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiosqlite

log = logging.getLogger(__name__)

Params = Sequence[Any] | dict[str, Any]


class _Executor:
    """Query helpers shared by :class:`Database` and :class:`Transaction`."""

    _conn: aiosqlite.Connection

    async def fetchall(self, sql: str, params: Params = ()) -> list[dict[str, Any]]:
        rows = await self._conn.execute_fetchall(sql, params)
        return [dict(row) for row in rows]

    async def fetchone(self, sql: str, params: Params = ()) -> dict[str, Any] | None:
        async with self._conn.execute(sql, params) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def fetchval(self, sql: str, params: Params = (), default: Any = None) -> Any:
        async with self._conn.execute(sql, params) as cursor:
            row = await cursor.fetchone()
        if row is None or row[0] is None:
            return default
        return row[0]


class Transaction(_Executor):
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def execute(self, sql: str, params: Params = ()) -> tuple[int, int]:
        async with self._conn.execute(sql, params) as cursor:
            return cursor.lastrowid or 0, cursor.rowcount

    async def executemany(self, sql: str, rows: Iterable[Params]) -> None:
        await self._conn.executemany(sql, rows)


class Database(_Executor):
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._conn: aiosqlite.Connection | None = None  # type: ignore[assignment]
        self._write_lock = asyncio.Lock()

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = aiosqlite.Row
        for pragma in (
            "PRAGMA journal_mode=WAL",
            # NORMAL is the recommended durability level for WAL: commits survive
            # application crashes and it avoids an fsync on every write.
            "PRAGMA synchronous=NORMAL",
            "PRAGMA busy_timeout=30000",
            "PRAGMA temp_store=MEMORY",
            "PRAGMA cache_size=-8000",
            "PRAGMA foreign_keys=OFF",
        ):
            await conn.execute(pragma)
        self._conn = conn
        log.info("SQLite connected path=%s", self.path)

    async def close(self) -> None:
        if self._conn is not None:
            try:
                await self._conn.execute("PRAGMA optimize")
            except sqlite3.Error:
                pass
            await self._conn.close()
            self._conn = None

    @property
    def connected(self) -> bool:
        return self._conn is not None

    async def execute(self, sql: str, params: Params = ()) -> tuple[int, int]:
        """Run one write statement in autocommit mode. Returns ``(lastrowid, rowcount)``."""
        async with self._write_lock, self._conn.execute(sql, params) as cursor:
            return cursor.lastrowid or 0, cursor.rowcount

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Transaction]:
        async with self._write_lock:
            await self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield Transaction(self._conn)
            except BaseException:
                await self._conn.execute("ROLLBACK")
                raise
            else:
                await self._conn.execute("COMMIT")

    async def backup_to(self, destination: Path) -> None:
        """Consistent online snapshot using SQLite's backup API (runs in a thread)."""

        def _run() -> None:
            destination.parent.mkdir(parents=True, exist_ok=True)
            temp = destination.with_suffix(".tmp")
            temp.unlink(missing_ok=True)
            src = sqlite3.connect(self.path, timeout=30)
            dst = sqlite3.connect(temp)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            temp.replace(destination)

        await asyncio.to_thread(_run)
