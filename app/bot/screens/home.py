"""Home screen: first-run checklist, then the state of the workspace. Also statistics, archive and help."""

from __future__ import annotations

from app.bot import keyboards as kb
from app.bot import ui
from app.bot.turn import Screens, Turn
from app.core.text import headline
from app.core.timeutil import utc_now
from app.db.posts import ARCHIVE_STATUSES
from app.services.overview import OFF, OFFLINE, Overview, Step

HELP = (
    f"{ui.title('❓ Як це працює')}\n\n"
    "<pre>джерела → фільтри → AI → картка → канал</pre>\n"
    "<b>1. Бот збирає новини</b> з Telegram-каналів і сайтів, відкидає рекламу й повтори.\n\n"
    "<b>2. AI пише пост</b>, і він приходить сюди карткою.\n\n"
    "<b>3. Ти вирішуєш:</b>\n"
    "🚀 <b>Опублікувати</b> — одразу, бот перепитає;\n"
    "⏳ <b>У чергу</b> — у найближчий вільний час;\n"
    "🗓 <b>Обрати час</b> — коли скажеш;\n"
    "🗑 <b>Відхилити</b> — із причиною, щоб AI вчився.\n\n"
    "<b>4. Автоматичний режим</b> (Налаштування → Публікація) ставить пости в чергу сам.\n\n"
    "Кнопки «Пости» й «Меню» завжди під полем вводу."
)


class HomeScreens(Screens):
    def __init__(self, services) -> None:
        super().__init__(services)
        self.routes = {
            "m": self.home,
            "mn": self.home_below,
            "x": self.cancelled,
            "noop": self.nothing,
            "del": self.dismiss,
            "help": self.help,
            "st": self.stats,
            "a": self.archive,
        }

    async def nothing(self, turn: Turn) -> None:
        return

    async def cancelled(self, turn: Turn) -> None:
        await turn.toast("Скасовано")

    async def dismiss(self, turn: Turn) -> None:
        await turn.dismiss()

    async def home_below(self, turn: Turn) -> None:
        await self.home(turn.fresh())

    async def home(self, turn: Turn) -> None:
        overview = await self.s.overview.get(turn.uid)
        step = overview.current_step
        if step is not None:
            await turn.show(self._checklist(overview, step), self._checklist_rows(overview, step))
        else:
            await turn.show(self._summary(overview), self._summary_rows(overview))

    # ---- first run ----------------------------------------------------------------------------
    def _checklist(self, overview: Overview, current: Step) -> str:
        lines = []
        for step in overview.steps:
            mark = "✅" if step.done else "👉" if step is current else "▫️"
            name = ui.esc(step.title)
            if step.key == "channel" and overview.target:
                name += f": {ui.esc(overview.target)}"
            lines.append(f"{mark} <b>{name}</b>" if step is current else f"{mark} {name}")
        hint = current.hint
        if current.key == "first_post" and not overview.ready:
            hint = (
                f"Усе налаштовано, зібрано новин: {overview.candidates}. Коли звільниться місце в розкладі, я запропоную "
                "найцікавішу. Ти вирішуєш, чи її брати, і лише тоді AI її перепише."
            )
        title = ui.title("🧭 Перший запуск", f"крок {overview.steps_done + 1} з {len(overview.steps)}")
        return f"{title}\n\n" + "\n".join(lines) + f"\n\n{ui.esc(hint)}"

    def _checklist_rows(self, overview: Overview, current: Step) -> kb.Rows:
        rows = {
            "channel": [[kb.main("📢 Вибрати канал", "chta")]],
            "ai": [[kb.main("🔑 Додати ключ OpenAI", "keya")]],
            "sources": [[kb.main("🌐 Увімкнути новини з сайтів", "webon")], [kb.button("📲 Telegram-канал як джерело", "chsa")]],
            "first_post": [[kb.main(f"📰 Переглянути пости ({overview.ready})", "q")]]
            if overview.ready
            else [[kb.main("🧪 Запропонувати новину зараз", "cnow")], [kb.button("🔄 Оновити", "m")]],
        }[current.key]
        rows.append([kb.button("📡 Канали", "ch"), kb.button("⚙️ Налаштування", "set")])
        rows.append([kb.button("❓ Як це працює", "help")])
        return rows

    # ---- everyday --------------------------------------------------------------------------------
    def _summary(self, o: Overview) -> str:
        lines = [f"📰 <b>{ui.posts(o.ready)}</b> чекає на тебе" if o.ready else "📭 Готових постів поки немає"]
        if o.proposed:
            lines.insert(0, "🧪 <b>Пропозиція чекає на твоє рішення</b>")
        lines.append(f"📥 Зібрано новин за 8 год: {o.candidates}")
        if o.scheduled:
            lines.append(f"🗓 У плані: {o.scheduled}" + (f", найближчий {ui.esc(self._when(o.next_at))}" if o.next_at else ""))
        if o.failed:
            lines.append(f"⚠️ Не вдалося опублікувати: {o.failed}")
        mode = "🤖 автопілот" if o.autopilot else ("автоматично, через чергу" if o.auto else "вручну")
        lines += ["", f"🚦 Публікація: {mode} → {ui.esc(o.target or '—')}", f"📡 Збір: {self._collection(o)}"]
        return f"{ui.brand(self.s.settings.brand_name)}\n\n" + "\n".join(lines)

    @staticmethod
    def _collection(o: Overview) -> str:
        if o.paused:
            return "на паузі"
        parts = []
        if o.web:
            parts.append("сайти")
        if o.sources:
            state = {OFF: " (чекають на сесію)", OFFLINE: " (немає зв’язку)"}.get(o.telegram, "")
            parts.append(f"{ui.plural(o.sources, 'Telegram-канал', 'Telegram-канали', 'Telegram-каналів')}{state}")
        if o.fixtures:
            parts.append("матчі дня")
        return ", ".join(parts) or "вимкнено"

    def _when(self, value) -> str:
        if value is None:
            return "—"
        tz = self.s.settings.tz
        local, today = value.astimezone(tz), utc_now().astimezone(tz).date()
        days = (local.date() - today).days
        prefix = {0: "сьогодні", 1: "завтра"}.get(days, local.strftime("%d.%m"))
        return f"{prefix} о {local:%H:%M}"

    def _summary_rows(self, o: Overview) -> kb.Rows:
        rows: kb.Rows = [[kb.main("🧪 Переглянути пропозицію", "q")]] if o.proposed else []
        rows += [[kb.main(f"📰 Переглянути пости ({o.ready})", "q")]] if o.ready else []
        if not o.proposed:
            rows.append([kb.button("🧪 Запропонувати новину зараз", "cnow")])
        if o.failed:
            rows.append([kb.danger(f"⚠️ Помилки публікації ({o.failed})", "q:f")])
        rows += [
            [kb.button(f"🗓 План ({o.scheduled})", "q:s"), kb.button("📡 Канали", "ch")],
            [kb.button("⚙️ Налаштування", "set"), kb.button("📈 Статистика", "st")],
        ]
        if self.s.settings.miniapp_url:
            rows.append([kb.webapp("📱 Відкрити застосунок", self.s.settings.miniapp_url)])
        return rows

    # ---- statistics, archive, help --------------------------------------------------------------------
    async def stats(self, turn: Turn) -> None:
        stats = await self.s.posts.stats(turn.uid)
        usage = await self.s.feedback.usage(turn.uid)
        learned = await self.s.feedback.corrections_count(turn.uid)
        text = f"{ui.title('📈 Статистика')}\n" + ui.kv(
            [
                ("Отримано сьогодні", stats.get("today", 0)),
                ("Опубліковано", stats.get("published", 0)),
                ("Відхилено", stats.get("rejected", 0)),
                ("Повтори", stats.get("duplicate", 0)),
                ("Реклама", stats.get("advertising", 0)),
                ("Середня оцінка AI", f"{stats.get('avg_score', 0)}%"),
                ("Правок для навчання", learned),
                ("Текстів від AI", usage.get("text_generations", 0)),
                ("Картинок від AI", usage.get("image_edits", 0) + usage.get("image_generations", 0)),
                ("Помилок AI", usage.get("text_errors", 0) + usage.get("image_errors", 0)),
            ]
        )
        await turn.show(text, [[kb.button("🗂 Архів постів", "a"), kb.button("🔄 Оновити", "st")], kb.back()])

    async def archive(self, turn: Turn) -> None:
        rows = await self.s.posts.list(turn.uid, ARCHIVE_STATUSES, limit=12)
        lines = []
        for row in rows:
            label = f"{kb.STATUS_ICONS.get(row['status'], '•')} {kb.STATUS_LABELS.get(row['status'], row['status'])}"
            text = ui.short(headline(row.get("rewritten_text") or row.get("original_text"))[0], 60)
            lines.append(f"<b>{ui.esc(label)}</b> · {ui.esc(text or '—')}")
        body = "\n\n".join(lines) or "Тут з’являться опубліковані й відхилені пости."
        await turn.show(f"{ui.title('🗂 Архів', 'останні 12')}\n\n{body}", [kb.back("st")])

    async def help(self, turn: Turn) -> None:
        await turn.show(HELP, [kb.back()])
