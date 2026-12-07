"""Which collected news is worth offering: free signals plus what the person chose before.

No AI is involved. A story told by several channels, fresh, with a photo, from a source the
person usually takes, and about topics they approved before, ranks first. Every point added
to the score has a reason the person can read.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

from app.core.text import plain
from app.core.timeutil import from_db

FRESH_HOURS = 8.0
MIN_DECISIONS_PER_SOURCE = 3
APPROVED = "approved"


def source_label(source: str) -> str:
    return source.removeprefix("web:") if source.startswith("web:") else f"@{source}"


@dataclass
class Preferences:
    """What the person's past decisions say, as smoothed approval rates and token weights."""

    decisions: int = 0
    sources: dict[str, tuple[int, int]] = field(default_factory=dict)  # source -> (approved, total)
    tokens: dict[str, float] = field(default_factory=dict)  # token -> log-odds of approval

    @classmethod
    def learn(cls, rows: list[dict]) -> Preferences:
        sources: dict[str, list[int]] = {}
        liked: Counter[str] = Counter()
        disliked: Counter[str] = Counter()
        approved_total = 0
        for row in rows:
            approved = row["decision"] == APPROVED
            approved_total += approved
            counts = sources.setdefault(row["source"], [0, 0])
            counts[0] += approved
            counts[1] += 1
            words = set((row.get("tokens") or "").split())
            (liked if approved else disliked).update(words)
        declined_total = len(rows) - approved_total
        tokens = {}
        for word in set(liked) | set(disliked):
            if liked[word] + disliked[word] < 2:
                continue  # one decision says nothing about a word
            # Laplace-smoothed log-odds, so a word seen in both kinds of news weighs little.
            tokens[word] = math.log((liked[word] + 1) / (approved_total + 2)) - math.log((disliked[word] + 1) / (declined_total + 2))
        return cls(len(rows), {k: (v[0], v[1]) for k, v in sources.items()}, tokens)

    def source_rate(self, source: str) -> float | None:
        approved, total = self.sources.get(source, (0, 0))
        if total < MIN_DECISIONS_PER_SOURCE:
            return None
        return (approved + 1) / (total + 2)

    def topic_weight(self, words: set[str]) -> float:
        return sum(self.tokens.get(word, 0.0) for word in words)


@dataclass(frozen=True)
class Ranked:
    post: dict
    score: float
    reasons: tuple[str, ...]


def rank(posts: list[dict], preferences: Preferences, now: datetime) -> list[Ranked]:
    """Best first. ``posts`` are candidate rows of one workspace."""
    ranked = [_score(post, preferences, now) for post in posts]
    return sorted(ranked, key=lambda item: (item.score, item.post["id"]), reverse=True)


def _score(post: dict, preferences: Preferences, now: datetime) -> Ranked:
    points: list[tuple[float, str]] = []
    mentions = int(post.get("mentions") or 1)
    if mentions > 1:
        points.append((min(36.0, (mentions - 1) * 12.0), f"про це написали {mentions} джерела"))
    created = from_db(post.get("created_at")) or now
    age_hours = max(0.0, (now - created).total_seconds() / 3600)
    freshness = 24.0 * max(0.0, 1.0 - age_hours / FRESH_HOURS)
    if freshness:
        points.append((freshness, f"свіжа ({_age(age_hours)})"))
    if post.get("has_media"):
        points.append((8.0, "є фото чи відео"))
    length = len(plain(post.get("original_text")))
    if length < 120:
        points.append((-12.0, "дуже коротка"))
    elif length <= 1600:
        points.append((5.0, ""))
    web_score = float((post.get("ref") or {}).get("web_score") or 0)
    if web_score:
        points.append(((web_score - 60.0) * 0.6, "важлива серед сайтів" if web_score >= 70 else ""))
    rate = preferences.source_rate(str(post.get("source") or ""))
    if rate is not None:
        label = source_label(str(post.get("source") or ""))
        points.append(((rate - 0.5) * 40.0, f"з {label} ти зазвичай береш" if rate >= 0.6 else f"з {label} ти рідко береш"))
    topic = max(-20.0, min(20.0, preferences.topic_weight(set((post.get("dedupe_key") or "").split())) * 4.0))
    if abs(topic) >= 2:
        points.append((topic, "схожа на те, що ти схвалював" if topic > 0 else "схожа на те, що ти відхиляв"))
    score = 20.0 + sum(value for value, _ in points)
    reasons = tuple(text for value, text in sorted(points, key=lambda p: abs(p[0]), reverse=True) if text and value)[:3]
    return Ranked(post, round(score, 1), reasons)


def _age(hours: float) -> str:
    minutes = int(hours * 60)
    return f"{minutes} хв" if minutes < 60 else f"{int(hours)} год"
