import os
import sys
from pathlib import Path

import pytest_asyncio

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:TEST-token")

from app.db import Database, FeedbackRepo, PostsRepo, WorkspaceRepo, migrate  # noqa: E402

OWNER = 1001


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(tmp_path / "test.db")
    await database.connect()
    await migrate(database)
    yield database
    await database.close()


@pytest_asyncio.fixture
async def repos(db):
    workspace = WorkspaceRepo(db, owner_id=OWNER, publish_default=False, web_score=62, web_daily=8)
    await workspace.ensure_owner()
    return workspace, PostsRepo(db), FeedbackRepo(db)
