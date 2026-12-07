"""Reviewing posts one after another, and everything that can be done with a single post."""

from __future__ import annotations

from datetime import datetime, timedelta

from telegram.constants import ChatAction
from telegram.error import BadRequest

from app.bot import keyboards as kb
from app.bot import ui
from app.bot.turn import Screens, Turn
from app.core.text import headline, plain_multiline, supported_only
from app.core.timeutil import from_db, utc_now
from app.db.feedback import REJECTION_REASONS
from app.db.posts import FAILED, PUBLISHABLE_STATUSES, READY, SCHEDULED
from app.services.actions import ActionError
from app.services.ai.editor import normalize_post_html
from app.services.publishing.service import QueueIsFree

TIME_EXAMPLES = "<code>18:30</code>   <code>25.12 18:30</code>   <code>25.12.2026 18:30</code>"


def parse_local_datetime(raw: str, tz, now: datetime) -> datetime | None:
    raw = raw.strip()
    local_now = now.astimezone(tz)
    for fmt in ("%d.%m.%Y %H:%M", "%d.%m %H:%M", "%H:%M"):
        try:
            # A leap year, so that 29.02 without a year can be parsed at all.
            parsed = datetime.strptime(f"2024 {raw}", f"%Y {fmt}") if "%Y" not in fmt else datetime.strptime(raw, fmt)
        except ValueError:
            continue
        if fmt == "%H:%M":
            candidate = local_now.replace(hour=parsed.hour, minute=parsed.minute, second=0, microsecond=0)
            return candidate if candidate > local_now else candidate + timedelta(days=1)
        try:
            candidate = parsed.replace(year=parsed.year if "%Y" in fmt else local_now.year, tzinfo=tz)
            if "%Y" not in fmt and candidate < local_now - timedelta(days=1):
                candidate = candidate.replace(year=local_now.year + 1)
        except ValueError:  # 29.02 of a common year
            return None
        return candidate
    return None


class PostScreens(Screens):
    def __init__(self, services) -> None:
        super().__init__(services)
        self.routes = {
            "q": self.queue,
            "p": self.open,
            "nx": self.next,
            "card": self.card,
            "mo": self.more,
            "pub": self.publish_ask,
            "pubok": self.publish,
            "pvx": self.close_preview,
            "qn": self.enqueue,
            "sch": self.schedule_menu,
            "sp": self.schedule_in,
            "spt": self.schedule_tomorrow,
            "spd": self.schedule_today,
            "sm": self.schedule_ask,
            "uns": self.unschedule,
            "ed": self.edit_ask,
            "rg": self.regenerate,
            "or": self.original,
            "ph": self.clean_photos,
            "pr": self.restore_photos,
            "tg": self.target_menu,
            "tgs": self.target_set,
            "rj": self.reject_menu,
            "rjr": self.reject,
            "rjc": self.reject_ask,
            "cnow": self.offer_now,
            "cpa": self.offer_approve,
            "cpn": self.offer_next,
            "cpr": self.offer_reasons,
            "cprr": self.offer_decline,
            "cprc": self.offer_reason_ask,
        }
        self.answers = {
            "edit_text": self.edit,
            "schedule": self.schedule,
            "reject": self.reject_with_reason,
            "offer_reason": self.offer_decline_with_reason,
        }

    async def _post(self, turn: Turn) -> dict:
        post = await self.s.posts.get(turn.uid, turn.number())
        if not post:
            raise ActionError("Пост не знайдено")
        return post

    def _local(self, value: datetime) -> str:
        return f"{value.astimezone(self.s.settings.tz):%d.%m о %H:%M}"

    # ---- lists and the review flow ---------------------------------------------------------------
    async def queue(self, turn: Turn) -> None:
        tab = turn.args[0] if turn.args else ""
        if tab == "s":
            await self._list(turn, (SCHEDULED,), "🗓 План", "scheduled_at ASC", "Запланованих постів немає.")
        elif tab == "f":
            await self._list(turn, (FAILED,), "⚠️ Помилки публікації", "id DESC", "Помилок немає.")
        else:
            await self._review(turn, after=None)

    async def _list(self, turn: Turn, statuses: tuple[str, ...], title: str, order: str, empty: str) -> None:
        rows = await self.s.posts.list(turn.uid, statuses, limit=20, order=order)
        if not rows:
            await turn.show(f"{ui.title(title)}\n\n{empty}", [kb.back()])
            return
        buttons: kb.Rows = []
        for row in rows:
            due = from_db(row.get("scheduled_at"))
            when = f"🗓 {due.astimezone(self.s.settings.tz):%d.%m %H:%M} · " if row["status"] == SCHEDULED and due else "⚠️ "
            buttons.append([kb.button(when + ui.short(headline(row.get("rewritten_text"))[0], 44), f"p:{row['id']}")])
        await turn.show(f"{ui.title(title, ui.posts(len(rows)))}\n\nНатисни на пост, щоб відкрити його.", [*buttons, kb.back()])

    async def _review(self, turn: Turn, after: int | None) -> None:
        """Open the waiting offer, then the next ready post; from the last one start over with the skipped ones."""
        offer = await self.s.posts.proposal(turn.uid)
        if offer and after is None:
            await self.s.cards.send(turn.uid, offer)
            return
        ids = [int(row["id"]) for row in await self.s.posts.list(turn.uid, (READY,), limit=200, order="score DESC, id DESC")]
        if not ids or ids == [after]:
            if ids:
                await turn.toast("Це єдиний готовий пост")
                return
            text = "Готових постів немає. Коли звільниться місце в розкладі, я запропоную найцікавішу новину."
            rows = [[kb.main("🧪 Запропонувати новину зараз", "cnow")], [kb.button("🗓 План", "q:s"), kb.button(kb.NAV_MENU, "m")]]
            await turn.show(f"{ui.title('📰 Пости')}\n\n{text}", rows)
            return
        index = ids.index(after) + 1 if after in ids else 0
        index %= len(ids)
        await turn.toast(f"{index + 1} з {len(ids)}")
        await self.s.cards.send(turn.uid, await self.s.posts.get(turn.uid, ids[index]))

    async def next(self, turn: Turn) -> None:
        await self._review(turn.fresh(), after=turn.number())

    async def open(self, turn: Turn) -> None:
        await self.s.cards.send(turn.uid, await self._post(turn))

    async def card(self, turn: Turn) -> None:
        await self.s.cards.refresh(turn.uid, turn.number())

    async def more(self, turn: Turn) -> None:
        post = await self._post(turn)
        media = await self.s.posts.media(post["id"])
        keyboard = kb.post_more(
            post,
            has_photo=any(m["media_type"] == "photo" for m in media),
            has_edited=any(m.get("edited_file_id") for m in media),
            multi_target=len(await self.s.workspace.list_targets(turn.uid)) > 1,
        )
        await self.s.cards.show_markup(turn.uid, post["id"], keyboard)

    # ---- publishing -----------------------------------------------------------------------------
    async def publish_ask(self, turn: Turn) -> None:
        post = await self._post(turn)
        target = await self.s.workspace.resolve_target(turn.uid, source=post.get("source"), target_id=post.get("target_id"))
        if not target:
            raise ActionError("Спершу додай канал для публікації: Меню → Канали")
        # The person sees the very post that goes out: media with the logo, text, the channel signature.
        await self.s.cards.preview(turn.uid, post, target, kb.confirm_publish(post["id"], target.get("title") or target["channel_ref"]))
        await turn.toast("Ось так пост виглядатиме в каналі")

    async def close_preview(self, turn: Turn) -> None:
        post = await self._post(turn)
        await self.s.cards.close_preview(post["id"])
        await turn.dismiss()
        await turn.toast("Не публікую")

    async def publish(self, turn: Turn) -> None:
        post = await self._post(turn)
        if post["status"] not in PUBLISHABLE_STATUSES:
            await self.s.cards.refresh(turn.uid, post["id"])
            raise ActionError("Цей пост уже опубліковано або він саме публікується")
        await turn.toast("Публікую…")
        await self.s.cards.close_preview(post["id"])
        outcome = await self.s.actions.publish(turn.uid, post["id"])
        # Success is visible on the card, and a final failure is explained in a message of its own.
        if outcome.retry_at:
            await self.s.cards.refresh(turn.uid, post["id"])
            await turn.send(ui.err("Telegram зараз недоступний. Опублікую автоматично, щойно з’явиться зв’язок."))

    async def enqueue(self, turn: Turn) -> None:
        try:
            slot = await self.s.actions.enqueue(turn.uid, turn.number(), allow_now=False)
        except QueueIsFree as exc:
            await turn.toast(str(exc), alert=True)
            await self.publish_ask(turn)
        else:
            await turn.toast(f"У черзі на {self._local(slot)}")

    async def unschedule(self, turn: Turn) -> None:
        await self.s.actions.unschedule(turn.uid, turn.number())
        await turn.toast("Знято з плану")

    # ---- time -------------------------------------------------------------------------------------
    async def schedule_menu(self, turn: Turn) -> None:
        post = await self._post(turn)
        keyboard = kb.schedule_menu(post["id"], utc_now().astimezone(self.s.settings.tz))
        await self.s.cards.show_markup(turn.uid, post["id"], keyboard)

    async def _plan(self, turn: Turn, when: datetime) -> None:
        result = await self.s.actions.schedule(turn.uid, turn.number(), when)
        await turn.toast(f"Заплановано на {self._local(result)}")

    async def schedule_in(self, turn: Turn) -> None:
        await self._plan(turn, utc_now() + timedelta(minutes=turn.number(1)))

    async def schedule_today(self, turn: Turn) -> None:
        local = utc_now().astimezone(self.s.settings.tz)
        await self._plan(turn, local.replace(hour=turn.number(1), minute=0, second=0, microsecond=0))

    async def schedule_tomorrow(self, turn: Turn) -> None:
        local = utc_now().astimezone(self.s.settings.tz) + timedelta(days=1)
        await self._plan(turn, local.replace(hour=turn.number(1), minute=0, second=0, microsecond=0))

    async def schedule_ask(self, turn: Turn) -> None:
        post = await self._post(turn)
        text = f"{ui.title('🗓 Коли опублікувати?')}\n\nНапиши час, наприклад:\n{TIME_EXAMPLES}\n\n"
        await turn.ask_below("schedule", text + ui.hint(f"Часовий пояс: {self.s.settings.tz.key}"), post_id=post["id"])

    async def schedule(self, turn: Turn) -> None:
        when = parse_local_datetime(turn.text, self.s.settings.tz, utc_now())
        if when is None:
            raise ActionError("Не розпізнав час. Напиши, наприклад, 18:30 або 25.12 18:30")
        await self.s.actions.schedule(turn.uid, turn.data["post_id"], when)
        await turn.accept("Заплановано")

    # ---- text -----------------------------------------------------------------------------------
    async def edit_ask(self, turn: Turn) -> None:
        post = await self._post(turn)
        rows: kb.Rows = []
        if self.s.settings.miniapp_url:
            rows.append([kb.webapp("📱 Відкрити редактор", f"{self.s.settings.miniapp_url}?post={post['id']}&edit=1")])
        how = "Надішли новий текст повідомленням" + (" або відкрий редактор." if rows else ".")
        explain = (
            f"{ui.title('✏️ Зміна тексту')}\n\n{how} Форматування і Premium emoji збережуться. Поточний текст вище, його можна скопіювати."
        )
        current = post.get("rewritten_text") or ""
        await turn.ask_below("edit_text", normalize_post_html(current or "—"), explain, rows=rows, post_id=post["id"], before=current)

    async def edit(self, turn: Turn) -> None:
        post_id, before = turn.data["post_id"], turn.data["before"]
        post = await self.s.posts.get(turn.uid, post_id)
        if post and (post.get("rewritten_text") or "") != before:
            # Saved in the Mini App meanwhile: this message is not a new version of the post.
            await turn.end_question()
            await turn.send(ui.hint("Текст цього поста вже змінено в застосунку, тому повідомлення не збережено."))
            return
        if not turn.text:
            raise ActionError("Надішли новий текст повідомленням")
        await self.s.actions.edit_text(turn.uid, post_id, supported_only(turn.message.text_html))
        await turn.accept("Текст оновлено")

    async def regenerate(self, turn: Turn) -> None:
        await turn.toast("AI пише новий варіант…")
        await self.s.bot.send_chat_action(turn.uid, ChatAction.TYPING)
        await self.s.actions.regenerate(turn.uid, turn.number())

    async def original(self, turn: Turn) -> None:
        post = await self._post(turn)
        text = ui.esc(plain_multiline(post.get("original_text") or "—")[:3500])
        await turn.send(
            f"{ui.title('📄 Текст джерела', ui.source(str(post.get('source') or '')))}\n\n{text}",
            kb.markup([[kb.button("✖️ Закрити", "del")]]),
        )

    # ---- photos ------------------------------------------------------------------------------------
    async def clean_photos(self, turn: Turn) -> None:
        post_id = turn.number()
        await turn.toast("Обробляю фото, це займе до хвилини…")
        title = ui.title("🪄 Обробка фото")
        progress = await turn.send(f"{title}\n\n<code>{ui.bar(0, 1)}</code>")

        async def update(text: str) -> None:
            try:
                await progress.edit_text(text, parse_mode="HTML")
            except BadRequest:
                pass

        async def report(index: int, total: int) -> None:
            await self.s.bot.send_chat_action(turn.uid, ChatAction.UPLOAD_PHOTO)
            await update(f"{title}\n\n<code>{ui.bar(index - 1, total)}</code> {index} з {total}")

        try:
            result = await self.s.actions.clean_photos(turn.uid, post_id, report)
        except ActionError as exc:
            await update(f"{title}\n\n{ui.err(str(exc))}")
            return
        summary = f"{title}\n\n<code>{ui.bar(result.edited, result.total)}</code> готово {result.edited} з {result.total}"
        if result.failures:
            summary += "\n\n" + ui.esc("\n".join(result.failures[:4])) + "\n\n" + ui.hint("Для них залишено оригінал.")
        await update(summary)

    async def restore_photos(self, turn: Turn) -> None:
        await self.s.actions.restore_photos(turn.uid, turn.number())
        await turn.toast("Оригінали повернуто")

    # ---- channel of one post ---------------------------------------------------------------------------
    async def target_menu(self, turn: Turn) -> None:
        post = await self._post(turn)
        targets = await self.s.workspace.list_targets(turn.uid)
        current = await self.s.workspace.resolve_target(turn.uid, source=post.get("source"), target_id=post.get("target_id"))
        await self.s.cards.show_markup(turn.uid, post["id"], kb.target_picker(post["id"], targets, (current or {}).get("id")))

    async def target_set(self, turn: Turn) -> None:
        await self.s.actions.set_target(turn.uid, turn.number(), turn.number(1))
        await turn.toast("Канал змінено")

    # ---- offers: a raw news before any AI --------------------------------------------------------------------
    async def offer_now(self, turn: Turn) -> None:
        result = await self.s.curator.tick(turn.uid, force=True)
        messages = {
            "offered": "Ось найцікавіша новина з тих, що є",
            "waiting": "Пропозиція вже чекає на тебе, ось вона",
            "published": "Автопілот узяв найкращу новину",
            "empty": "Поки нічого не зібрано. Щойно прийде новина, я її запропоную",
            "no_channel": "Спершу додай канал: Меню → Канали",
        }
        await turn.toast(messages.get(result, "Зараз нічого запропонувати"), alert=result in {"empty", "no_channel"})

    async def offer_approve(self, turn: Turn) -> None:
        await turn.toast("Переписую, це до хвилини…")
        await self.s.bot.send_chat_action(turn.uid, ChatAction.TYPING)
        await self.s.curator.approve(turn.uid, turn.number())

    async def _decline(self, turn: Turn, reason: str) -> None:
        result = await self.s.curator.decline(turn.uid, turn.number() if turn.args else turn.data["post_id"], reason)
        if result == "empty":
            await turn.send(ui.hint("Інших цікавих новин поки немає. Щойно з’являться, запропоную."))

    async def offer_next(self, turn: Turn) -> None:
        await turn.toast("Шукаю іншу…")
        await self._decline(turn, "")

    async def offer_reasons(self, turn: Turn) -> None:
        post_id = turn.number()
        await self.s.cards.show_markup(turn.uid, post_id, kb.offer_reasons(post_id))

    async def offer_decline(self, turn: Turn) -> None:
        code = turn.arg(1)
        await turn.toast("Запам’ятав. Шукаю іншу…")
        await self._decline(turn, REJECTION_REASONS.get(code, code))

    async def offer_reason_ask(self, turn: Turn) -> None:
        post_id = turn.number()
        text = f"{ui.title('🗑 Чому не ця?')}\n\nНапиши коротко. Я врахую це, коли вибиратиму наступні новини."
        await turn.ask_below("offer_reason", text, post_id=post_id)

    async def offer_decline_with_reason(self, turn: Turn) -> None:
        if not turn.text:
            raise ActionError("Напиши причину текстом")
        post_id = turn.data["post_id"]
        await turn.accept("Запам’ятав")
        turn.args = [str(post_id)]
        await self._decline(turn, turn.text)

    # ---- rejection ---------------------------------------------------------------------------------------
    async def reject_menu(self, turn: Turn) -> None:
        post_id = turn.number()
        await self.s.cards.show_markup(turn.uid, post_id, kb.reject_menu(post_id))

    async def reject(self, turn: Turn) -> None:
        post_id, code = turn.number(), turn.arg(1)
        await self.s.actions.reject(turn.uid, post_id, code)
        await turn.toast("Пропущено" if code == "skip" else "Відхилено, AI це врахує")

    async def reject_ask(self, turn: Turn) -> None:
        post = await self._post(turn)
        text = f"{ui.title('🗑 Чому відхиляємо?')}\n\nНапиши причину одним повідомленням. AI врахує її в наступних новинах."
        await turn.ask_below("reject", text, post_id=post["id"])

    async def reject_with_reason(self, turn: Turn) -> None:
        if not turn.text:
            raise ActionError("Напиши причину текстом")
        await self.s.actions.reject(turn.uid, turn.data["post_id"], "custom", turn.text)
        await turn.accept("Відхилено, AI врахує причину")
