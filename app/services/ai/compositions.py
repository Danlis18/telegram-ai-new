"""Composition hints for generated images, chosen from the story type (no text is ever rendered)."""

from __future__ import annotations

import re

from app.core.text import plain

COMPOSITIONS = {
    "quote": "realistic portrait of the speaker, subtle press or venue atmosphere, clean negative space",
    "transfer": "one dominant athlete or coach, cinematic club-color atmosphere, strong depth, restrained diagonal geometry",
    "rumour": "one dominant person, layered editorial depth, restrained intrigue, realistic photographic texture",
    "rivalry": "two opposing athletes facing into the frame, dramatic venue lighting, balanced center space",
    "result": "two opposing athletes or an authentic celebration scene, venue depth, energetic but uncluttered framing",
    "moment": "one athlete in an action-oriented crop, cinematic motion and depth",
}
_RULES = (
    ("quote", re.compile(r"сказав|заявив|повідомив|прокоментував|цитат|вважає|розповів")),
    ("transfer", re.compile(r"перех|трансфер|оренд|підписав|контракт|викуп")),
    ("rumour", re.compile(r"може змінити|цікавиться|інтерес|переговор|майбутн")),
    ("rivalry", re.compile(r"ель-класіко|дербі|протистоян|vs |суперник")),
    ("result", re.compile(r"\b\d+\s*[:–-]\s*\d+\b|переміг|обіграв|поразк|нічия|рахун")),
    ("moment", re.compile(r"гол|забив|дубль|хет-трик|асист|м'яч")),
)


def composition_for(context_html: str) -> str:
    text = plain(context_html).lower()
    return COMPOSITIONS[next((name for name, rule in _RULES if rule.search(text)), "rumour")]
