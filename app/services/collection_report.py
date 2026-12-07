"""What the collectors did recently: one log line per period, and a notice when AI cannot work.

Most outcomes of the pipeline (over the limit, already seen, no photo) are silent on purpose,
so without this summary a quiet channel could not be told apart from a broken one.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from app.core.health import ONLINE, HealthRegistry
from app.core.timeutil import utc_now
from app.services.ai.client import is_quota_message

log = logging.getLogger(__name__)

PERIOD_SECONDS = 900
NOTICE_EVERY = timedelta(hours=6)
NO_CREDITS, RATE_LIMIT, OTHER = "no OpenAI credits", "OpenAI rate limit", "other"
# Order of the summary: what reached the person first, then why the rest did not.
ORDER = ("candidate", "rewritten", "ai_error", "rejected", "duplicate", "advertising", "raw", "no_media", "seen", "paused", "error")
NO_CREDITS_NOTICE = (
    "⚠️ <b>OpenAI не приймає запити: на рахунку закінчилися кошти</b>\n\n"
    "Новини надходять, але AI не може їх переписати, тому вони пропускаються.\n\n"
    "Поповни рахунок на <code>platform.openai.com</code> → Billing або додай свій ключ: ⚙️ Налаштування → 🔑 Ключ OpenAI."
)


def ai_problem(reason: str) -> str:
    if is_quota_message(reason):
        return NO_CREDITS
    lowered = reason.casefold()
    if "rate limit" in lowered or "rate_limit" in lowered:
        return RATE_LIMIT
    return OTHER


class CollectionReport:
    def __init__(
        self, health: HealthRegistry, notify_owner: Callable[[str], Awaitable[None]], period_seconds: int = PERIOD_SECONDS
    ) -> None:
        self.health = health
        self.notify_owner = notify_owner
        self.period_seconds = period_seconds
        self._outcomes: Counter[tuple[str, str]] = Counter()
        self._ai_problems: Counter[str] = Counter()
        self._last_notice: datetime | None = None

    def record(self, source: str, status: str, reason: str = "") -> None:
        origin = "web" if source.startswith("web:") else "telegram"
        self._outcomes[(origin, status)] += 1
        if status == "ai_error":
            self._ai_problems[ai_problem(reason)] += 1

    def summary(self) -> str:
        parts = []
        for origin in ("telegram", "web"):
            counts = {status: n for (kind, status), n in self._outcomes.items() if kind == origin}
            if not counts:
                continue
            known = [status for status in ORDER if status in counts]
            details = ", ".join(f"{status} {counts[status]}" for status in [*known, *sorted(set(counts) - set(known))])
            parts.append(f"{origin} {sum(counts.values())} ({details})")
        if self._ai_problems:
            parts.append("AI errors: " + ", ".join(f"{problem} {n}" for problem, n in self._ai_problems.most_common()))
        return "; ".join(parts)

    async def flush(self, now: datetime | None = None) -> str | None:
        """Log and forget the period. Returns the logged line, or ``None`` when nothing came in."""
        now = now or utc_now()
        if not self._outcomes:
            return None
        line = self.summary()
        minutes = self.period_seconds // 60
        log.info("Collection in the last %d min: %s", minutes, line)
        self.health.mark("collection", ONLINE, line, at=now.isoformat(timespec="seconds"))
        out_of_credits = self._ai_problems.get(NO_CREDITS, 0) > 0
        self._outcomes.clear()
        self._ai_problems.clear()
        if out_of_credits and (self._last_notice is None or now - self._last_notice >= NOTICE_EVERY):
            self._last_notice = now
            await self.notify_owner(NO_CREDITS_NOTICE)
        return line

    async def run(self) -> None:
        while True:
            await asyncio.sleep(self.period_seconds)
            await self.flush()
