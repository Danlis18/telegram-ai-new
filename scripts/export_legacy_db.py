"""Build a database the previous release can read (for a rollback). The source is never modified.

    python scripts/export_legacy_db.py /data/autoposting.db /data/rollback.db

OpenAI keys re-encrypted with APP_SECRET cannot be read by the previous release and must be
entered again after a rollback.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

RENAMED = {"brand_logo_b64": "sports_news_logo_b64"}


def export(source: Path, destination: Path) -> None:
    if not source.is_file():
        raise FileNotFoundError(source)
    if destination.exists():
        raise FileExistsError(f"{destination} already exists and will not be overwritten")
    src, dst = sqlite3.connect(source, timeout=30), sqlite3.connect(destination)
    try:
        src.backup(dst)
        for user_id, key, value in dst.execute("SELECT user_id, key, value FROM user_settings").fetchall():
            dst.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)", (f"u:{user_id}:{RENAMED.get(key, key)}", value))
        for user_id, key, value in dst.execute("SELECT user_id, key, value FROM usage_stats").fetchall():
            dst.execute("INSERT OR REPLACE INTO generation_stats(key, value) VALUES (?,?)", (f"u:{user_id}:{key}", value))
        dst.commit()
    finally:
        dst.close()
        src.close()


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    export(Path(sys.argv[1]), Path(sys.argv[2]))
    print(f"Saved {sys.argv[2]}")
