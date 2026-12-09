"""AI rewriting of source news into a ready Telegram post (one structured call per candidate)."""

from __future__ import annotations

import html
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from app.core.config import Settings
from app.core.text import custom_emoji_ids, plain, restrict_custom_emoji, safe_html
from app.db import FeedbackRepo, WorkspaceRepo
from app.services.ai.client import OpenAIRouter
from app.services.policy import sanitize_source, strip_timezone_labels

if TYPE_CHECKING:  # imported for hints only: the sender imports the editor
    from app.services.premium_emoji import PremiumEmoji

log = logging.getLogger(__name__)

# Static instructions first: identical across requests, so OpenAI prompt caching applies.
INSTRUCTIONS = """Ти редактор україномовного Telegram-каналу новин.
Пиши самостійний, живий Telegram-пост українською тільки з фактів джерела.

СТРУКТУРА:
1. Перший абзац — ОДИН тематичний emoji + одне коротке речення-хук (до ~100 символів, 1–2 рядки).
- Emoji на самому початку, перед першим словом: <b>🔥 Текст хука!</b>. Увесь хук разом з emoji в <b>…</b>.
- Ніколи не став крапку в кінці хука; дозволено «!» або без знака. Більше одного emoji в хуку не став.
2. Другий абзац НЕ повторює хук іншими словами: одразу нова інформація (деталі, умови, контекст, причина, наслідок, цифри, цитата).
- Тут можна ще ОДИН доречний emoji, лише в кінці повного речення, або жодного.
3. Далі 0–2 короткі абзаци залежно від обсягу джерела; кожен додає новий зміст. Можна стримано виділити 1–3 ключові слова <b> або <i>.
4. Реальну пряму мову з джерела оформлюй <blockquote>…</blockquote>. Не вигадуй цитат, не роби blockquote з переказу, не став emoji в кінці blockquote.
5. Підпис каналу не додавай — його додає система.
Якщо фактів мало — зроби коротший пост, а не повторюй заголовок.

СТИЛЬ: жива сучасна українська без канцеляризмів, води, декоративного сміття і штучного клікбейту.
Тире використовуй помірно (зазвичай 0–1 на пост): де природно, заміни на кому, двокрапку або крапку. Не змінюй рахунки й назви.

МОВА: увесь видимий текст, включно з цитатами і <blockquote>, українською. Іншомовними лишаються тільки власні назви та загальновідомі абревіатури.

ЧАС: усі години з чужих часових поясів (МСК, UTC/GMT, CET/CEST, EET, EST/EDT, PST/PDT тощо) переведи в час каналу з контексту запиту.
У пості не пиши назв часових поясів і фраз «за київським часом» — просто «початок о 22:00».

МОДЕРАЦІЯ: не вигадуй фактів, цифр, дат, сум, причин. Прибирай рекламу, CTA, промокоди, згадки джерела, букмекерів і казино. Без зовнішніх посилань.
Застереження про азартні ігри («Участь в азартних іграх може викликати ігрову залежність…», відповідальна гра, ТОВ, ліцензії, 18+)
і рекламу казино, букмекерів та чужих медіа (BETKING, Favbet, Parimatch, SPECTATOR, LATERAL тощо) не переписуй і не переказуй: просто видаляй повністю.
Рекламне, сумнівне або нецікаве — publish=false.
Будь-який матеріал, де Росія чи російські організації, клуби, спортсмени або турніри є суттєвою частиною новини, — publish=false без винятків.

PREMIUM EMOJI: у каналі кожен emoji — Premium. Звичайні Unicode emoji система сама замінює на Premium, тож став їх як завжди.
Якщо в запиті є список PREMIUM EMOJI КАНАЛУ — обирай emoji з нього. Emoji в пості обов’язковий щонайменше в хуку.
Теги <tg-emoji emoji-id="…">🔥</tg-emoji> — це один emoji. Використовуй лише emoji-id, які є в джерелі або прикладах редактора; ніколи не вигадуй id.
Premium emoji з джерела має перевагу для хука. Не екрануй і не ламай такі теги.

ОЦІНКА score (0–100): наскільки новина цінна й актуальна для аудиторії каналу.

ФОРМАТ поля text: лише Telegram HTML <b>, <i>, <blockquote>, <tg-emoji>. Без Markdown."""

_SCHEMA = {
    "type": "object",
    "properties": {
        "publish": {"type": "boolean"},
        "score": {"type": "integer"},
        "text": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["publish", "score", "text", "reason"],
    "additionalProperties": False,
}
_FORMAT = {"format": {"type": "json_schema", "name": "telegram_post", "schema": _SCHEMA, "strict": True}}
_LATIN_WORD_RE = re.compile(r"\b[A-Za-z]{4,}\b")


@dataclass
class RewriteResult:
    publish: bool
    score: int
    text: str
    reason: str


def normalize_post_html(text: str) -> str:
    """Idempotent normalisation of stored post HTML."""
    return safe_html(html.unescape(text or ""))


def headline_overlap(text: str) -> float:
    parts = [p for p in re.split(r"\n\s*\n", text or "") if p.strip()]
    if len(parts) < 2:
        return 0.0
    head = {w for w in plain(parts[0]).lower().split() if len(w) > 2}
    body = {w for w in plain(parts[1]).lower().split() if len(w) > 2}
    if not head or not body:
        return 0.0
    return len(head & body) / max(1, min(len(head), len(body)))


class AIEditor:
    def __init__(
        self,
        settings: Settings,
        router: OpenAIRouter,
        workspace: WorkspaceRepo,
        feedback: FeedbackRepo,
        premium_emoji: PremiumEmoji | None = None,
    ) -> None:
        self.settings = settings
        self.router = router
        self.workspace = workspace
        self.feedback = feedback
        self.premium_emoji = premium_emoji

    async def _context(self, user_id: int, *, with_preferences: bool) -> tuple[str, set[str]]:
        ws = await self.workspace.settings(user_id)
        corrections = await self.feedback.corrections(user_id, 6)
        parts: list[str] = []
        if ws.channel_topic.strip():
            parts.append(f"ТЕМАТИКА КАНАЛУ: {ws.channel_topic.strip()}")
        if ws.text_prompt.strip():
            parts.append("ДОДАТКОВІ ПРАВИЛА ВЛАСНИКА ДЛЯ ТЕКСТУ:\n" + ws.text_prompt.strip())
        if ws.emoji_prompt.strip():
            parts.append("ДОДАТКОВІ ПРАВИЛА ВЛАСНИКА ДЛЯ EMOJI:\n" + ws.emoji_prompt.strip())
        allowed: set[str] = set()
        if corrections:
            examples = []
            for index, row in enumerate(reversed(corrections), 1):
                corrected = (row.get("corrected_text") or "")[:900]
                allowed |= custom_emoji_ids(corrected)
                examples.append(f"Приклад {index}:\nAI:\n{(row.get('ai_text') or '')[:900]}\nРЕДАКТОР:\n{corrected}")
            parts.append(
                "ОСТАННІ РУЧНІ ПРАВКИ РЕДАКТОРА (текст РЕДАКТОР = еталон стилю; повторюй закономірності, не факти):\n\n"
                + "\n\n".join(examples)
            )
        if with_preferences:
            rejections = await self.feedback.rejections(user_id, 8)
            if rejections:
                history = "\n".join(
                    f"- {(r.get('rewritten_text') or r.get('original_text') or '')[:300]!r} — причина: {(r.get('reason') or '')[:200]}"
                    for r in reversed(rejections)
                )
                parts.append(
                    "РЕДАКТОР РАНІШЕ ВІДХИЛИВ ТАКІ НОВИНИ:\n"
                    + history
                    + "\nЯкщо нова новина явно того самого небажаного типу — publish=false і reason починай з «PREFERENCE:». "
                    "Не узагальнюй надто агресивно."
                )
        return "\n\n".join(parts), allowed

    async def _request(self, user_id: int, body: str) -> RewriteResult:
        async def run(client):
            async def create(**extra):
                return await client.responses.create(
                    model=self.settings.openai_model, instructions=INSTRUCTIONS, input=body, text=_FORMAT, **extra
                )

            return await self.router.with_optional(create, "text", prompt_cache_key="autoposting-editor-v4", **self.router.reasoning())

        response = await self.router.call(user_id, run)
        data = json.loads(response.output_text or "{}")
        return RewriteResult(
            publish=bool(data.get("publish")),
            score=max(0, min(100, int(data.get("score") or 0))),
            text=str(data.get("text") or "").strip(),
            reason=str(data.get("reason") or "").strip(),
        )

    async def rewrite(self, user_id: int, source_html: str, source: str, *, with_preferences: bool = True) -> RewriteResult:
        clean = sanitize_source(source_html)
        context, allowed = await self._context(user_id, with_preferences=with_preferences)
        allowed |= custom_emoji_ids(clean)
        now = datetime.now(self.settings.tz)
        offset = now.strftime("%z")
        if self.premium_emoji and (offer := await self.premium_emoji.offer()):
            context += ("\n\n" if context else "") + "PREMIUM EMOJI КАНАЛУ (обирай emoji з них): " + " ".join(offer)
        body = (
            (context + "\n\n" if context else "") + f"[СЛУЖБОВИЙ КОНТЕКСТ — НЕ ПУБЛІКУВАТИ] Час каналу ({self.settings.tz.key}): "
            f"{now:%Y-%m-%d %H:%M} (UTC{offset[:3]}:{offset[3:]}).\n\n"
            f"Джерело: {source}\n\nНовина:\n{clean[:6000]}"
        )
        try:
            result = await self._request(user_id, body)
            if result.publish and headline_overlap(result.text) >= 0.62:
                result = await self._request(
                    user_id,
                    body + "\n\nВАЖЛИВА ПОВТОРНА ПРАВКА: другий абзац не має повторювати хук — одразу дай нову деталь із джерела.",
                )
            if result.publish and source.startswith("web:") and len(_LATIN_WORD_RE.findall(plain(result.text))) >= 6:
                result.text = await self.translate(user_id, result.text)
        except Exception:
            await self.feedback.bump(user_id, "text_errors")
            raise
        await self.feedback.bump(user_id, "text_generations")
        text = normalize_post_html(strip_timezone_labels(restrict_custom_emoji(sanitize_source(result.text), allowed)))
        result.text = await self.premium_emoji.apply(text) if self.premium_emoji else text
        return result

    async def translate(self, user_id: int, text: str) -> str:
        async def run(client):
            async def create(**extra):
                return await client.responses.create(
                    model=self.settings.openai_model,
                    instructions=(
                        "Переклади готовий Telegram-пост повністю українською, включно з <blockquote>. Збережи факти, імена, цифри "
                        "і теги <b>, <i>, <blockquote>, <tg-emoji>. Власні назви можна лишити. Поверни лише текст поста."
                    ),
                    input=text[:6000],
                    **extra,
                )

            return await self.router.with_optional(create, "text", **self.router.reasoning())

        try:
            response = await self.router.call(user_id, run)
            return (response.output_text or "").strip() or text
        except Exception:
            log.exception("Ukrainian translation pass failed")
            return text
