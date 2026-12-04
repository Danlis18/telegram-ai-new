"""Where posts are published and where news come from."""

from __future__ import annotations

import re

from app.bot import keyboards as kb
from app.bot import ui
from app.bot.turn import Handler, Screens, Turn
from app.core.text import count_custom_emoji
from app.services.actions import ActionError
from app.services.overview import OFF, OFFLINE, ONLINE
from app.services.publishing.formatter import render_post

PAGE = 8
IMPORTANCE = ((80, "Лише головне"), (70, "Важливе"), (62, "Більше новин"))
PICK_HINT = "Обери кнопкою під полем вводу ↓"


def _title(target: dict) -> str:
    return target.get("title") or target["channel_ref"]


def forwarded_channel(message):
    """The channel a forwarded post came from, if Telegram tells it."""
    origin = getattr(message, "forward_origin", None)
    return getattr(origin, "chat", None)


class ChannelScreens(Screens):
    def __init__(self, services, home: Handler) -> None:
        super().__init__(services)
        self.home = home
        self.routes = {
            "ch": self.channels,
            "cht": self.target,
            "chta": self.target_ask,
            "chtd": self.target_default,
            "chsg": self.signature_ask,
            "chsg0": self.signature_clear,
            "chsgp": self.signature_preview,
            "chtx": self.target_delete_ask,
            "chtxok": self.target_delete,
            "src": self.sources,
            "srcv": self.source,
            "chsa": self.source_ask,
            "chsrs": self.source_route,
            "chsx": self.source_delete_ask,
            "chsxok": self.source_delete,
            "web": self.web,
            "webon": self.web_on,
        }
        self.answers = {"target_add": self.target_add, "signature": self.signature, "source_add": self.source_add}
        self.picked = {kb.PICK_CHANNEL: self.target_picked, kb.PICK_GROUP: self.target_picked, kb.PICK_SOURCE: self.source_picked}

    async def _missing(self) -> set[str]:
        return set(filter(None, (await self.s.workspace.get_global("missing_sources")).split(",")))

    async def _target(self, turn: Turn, target_id: int) -> dict:
        target = await self.s.workspace.get_target(turn.uid, target_id)
        if not target:
            raise ActionError("Канал не знайдено")
        return target

    # ---- overview -------------------------------------------------------------------------------
    async def channels(self, turn: Turn) -> None:
        o = await self.s.overview.get(turn.uid)
        targets = await self.s.workspace.list_targets(turn.uid)
        where = "\n".join(f"{'⭐' if t['is_default'] else '📢'} {ui.esc(_title(t))}" for t in targets) or "ще не вибрано"
        state = {ONLINE: "працює", OFFLINE: "немає зв’язку", OFF: "чекає на сесію Telegram"}[o.telegram]
        telegram = f"{ui.plural(o.sources, 'канал', 'канали', 'каналів')}, {state}" if o.sources else "не додано"
        text = (
            f"{ui.title('📡 Канали')}\n\n<b>Куди публікувати</b>\n{where}\n\n<b>Звідки брати новини</b>\n"
            f"📲 Telegram: {telegram}\n🌐 Сайти: {'увімкнено' if o.web else 'вимкнено'}\n"
            f"⚽ Матчі дня: {'увімкнено' if o.fixtures else 'вимкнено'}"
        )
        rows: kb.Rows = [[kb.button(f"📢 {ui.short(_title(t), 36)}", f"cht:{t['id']}")] for t in targets]
        add = kb.button("➕ Ще один канал", "chta") if targets else kb.main("📢 Вибрати канал", "chta")
        rows += [[add], [kb.button(f"📲 Telegram-джерела ({o.sources})", "src"), kb.button("🌐 Сайти й матчі", "web")], kb.back()]
        await turn.show(text, rows)

    # ---- publication channels ----------------------------------------------------------------------
    async def target(self, turn: Turn) -> None:
        await self._show_target(turn, turn.number())

    async def _show_target(self, turn: Turn, target_id: int) -> None:
        target = await self._target(turn, target_id)
        sources = [s for s in await self.s.workspace.list_sources(turn.uid) if s.get("target_id") == target["id"]]
        signature = target.get("signature_html") or ui.hint("без підпису")
        text = (
            f"{ui.title('📢 ' + _title(target))}\n\n{ui.esc(target['channel_ref'])}"
            f"{' · основний' if target['is_default'] else ''}\n"
            f"Джерел: {len(sources)}\n\n<b>Підпис під постами</b>\n{signature}"
        )
        if premium := self._premium_note(target.get("signature_html")):
            text += f"\n\n{premium}"
        rows = [
            [kb.button("✍️ Підпис", f"chsg:{target['id']}"), kb.button("➕ Джерело сюди", f"chsa:{target['id']}")],
            [kb.button("👁 Як виглядатиме кінець поста", f"chsgp:{target['id']}")] if target.get("signature_html") else [],
            [] if target["is_default"] else [kb.button("⭐ Зробити основним", f"chtd:{target['id']}")],
            [kb.danger("🗑 Прибрати канал", f"chtx:{target['id']}")],
            kb.back("ch"),
        ]
        await turn.show(text, rows)

    def _premium_note(self, signature: str | None) -> str:
        """Where the Premium emoji of a signature will really be visible."""
        count = count_custom_emoji(signature)
        if not count:
            return ""
        premium = self.s.premium
        if premium.online:
            where = f"У канал вони підуть через Premium-акаунт @{ui.esc(getattr(premium, 'username', ''))}."
        elif premium.configured:
            where = "Premium-акаунт зараз не на зв’язку: пости чекатимуть на нього, щоб емодзі не загубилися."
        else:
            where = (
                "Бот не може ставити їх у канал: Telegram дозволяє преміум-емодзі в каналах лише акаунтам із Premium. "
                "Поки не підключено Premium-акаунт, у каналі буде звичайний емодзі."
            )
        return f"✨ Преміум-емодзі в підписі: {count}. {where}\n" + ui.hint(
            "Тут, у чаті, бот показує їх, лише якщо акаунт, що створив бота, має Telegram Premium."
        )

    async def signature_preview(self, turn: Turn) -> None:
        """A new message, not an edit: shows exactly what this chat can display of the post ending."""
        target = await self._target(turn, turn.number())
        ending = render_post("<i>…текст новини…</i>", target.get("signature_html"))
        await turn.send(f"👁 <b>Кінець поста в «{ui.esc(_title(target))}»:</b>\n\n{ending}", kb.markup([[kb.button("✖️ Закрити", "del")]]))
        await turn.toast()

    async def target_ask(self, turn: Turn) -> None:
        text = (
            f"{ui.title('📢 Куди публікувати?')}\n\n"
            "Обери канал кнопкою під полем вводу: Telegram покаже твої канали й сам запропонує зробити бота адміністратором.\n\n"
            "Або перешли сюди будь-який пост із каналу чи надішли його <code>@назву</code>."
        )
        await turn.ask_with_picker("target_add", text, kb.pick_target(), PICK_HINT, back="ch")

    async def _connect(self, turn: Turn, ref: str, title: str = "") -> None:
        channel = await self.s.channel_access.verify(turn.uid, ref, title)
        target_id = await self.s.workspace.add_target(turn.uid, channel.ref, channel.title)
        await turn.accept(f"Канал «{channel.title}» додано")
        if (await self.s.overview.get(turn.uid)).current_step:
            await self.home(turn)  # first run: go on to the next step
        else:
            await self._show_target(turn, target_id)

    async def target_add(self, turn: Turn) -> None:
        chat = forwarded_channel(turn.message)
        if chat is not None:
            await self._connect(turn, str(chat.id))
        else:
            ref, _, title = turn.text.partition(" ")
            await self._connect(turn, ref, title)

    async def target_picked(self, turn: Turn) -> None:
        await self._connect(turn, str(turn.message.chat_shared.chat_id))

    async def target_default(self, turn: Turn) -> None:
        await self.s.workspace.set_default_target(turn.uid, turn.number())
        await turn.toast("Тепер це основний канал")
        await self._show_target(turn, turn.number())

    async def signature_ask(self, turn: Turn) -> None:
        target = await self._target(turn, turn.number())
        text = (
            f"{ui.title('✍️ Підпис', _title(target))}\n\nНадішли текст, який буде в кінці кожного поста цього каналу. "
            "Можна з посиланнями, жирним і преміум-емодзі: вони збережуться."
        )
        rows = [[kb.button("🚫 Без підпису", f"chsg0:{target['id']}")]] if target.get("signature_html") else []
        await turn.ask("signature", text, back=f"cht:{target['id']}", rows=rows, target_id=target["id"])

    async def signature(self, turn: Turn) -> None:
        target_id = turn.data["target_id"]
        if not turn.text:
            raise ActionError("Надішли підпис текстом")
        await self.s.workspace.update_target(turn.uid, target_id, signature_html=turn.message.text_html)
        await turn.accept("Підпис збережено")
        await self._show_target(turn, target_id)

    async def signature_clear(self, turn: Turn) -> None:
        await self.s.workspace.update_target(turn.uid, turn.number(), signature_html="")
        await self._show_target(turn, turn.number())

    async def target_delete_ask(self, turn: Turn) -> None:
        target = await self._target(turn, turn.number())
        text = (
            f"{ui.title('🗑 Прибрати канал?')}\n\n<b>{ui.esc(_title(target))}</b> зникне з бота, сам канал не зміниться. "
            "Його джерела перейдуть на основний канал."
        )
        await turn.show(text, [[kb.danger("🗑 Так, прибрати", f"chtxok:{target['id']}")], kb.back(f"cht:{target['id']}")])

    async def target_delete(self, turn: Turn) -> None:
        await self.s.workspace.delete_target(turn.uid, turn.number())
        await turn.toast("Канал прибрано")
        await self.channels(turn)

    # ---- Telegram sources ---------------------------------------------------------------------------
    async def sources(self, turn: Turn) -> None:
        await self._show_sources(turn, int(turn.args[0]) if turn.args and turn.args[0].isdigit() else 0)

    async def _show_sources(self, turn: Turn, page: int = 0) -> None:
        sources = await self.s.workspace.list_sources(turn.uid)
        missing = await self._missing()
        pages = max(1, -(-len(sources) // PAGE))
        page = min(page, pages - 1)
        rows: kb.Rows = [
            [kb.button(f"{'⚠️' if s['username'] in missing else '📲'} @{s['username']}", f"srcv:{s['id']}")]
            for s in sources[page * PAGE : (page + 1) * PAGE]
        ]
        if pages > 1:
            previous, following = (page - 1) % pages, (page + 1) % pages
            rows.append([kb.button("◀️", f"src:{previous}"), kb.button(f"{page + 1} / {pages}", "noop"), kb.button("▶️", f"src:{following}")])
        rows += [[kb.main("➕ Додати джерело", "chsa")], kb.back("ch")]
        lines = ["Бот читає ці канали й готує з них пости." if sources else "Додай публічні канали, з яких брати новини."]
        if not self.s.reader.configured:
            lines.append("Збір із Telegram почнеться, коли власник додасть сесію Telegram на сервері. Новини з сайтів працюють без неї.")
        elif any(s["username"] in missing for s in sources):
            lines.append("⚠️ — канал закритий, видалений або недоступний.")
        await turn.show(f"{ui.title('📲 Telegram-джерела', str(len(sources)))}\n\n" + "\n\n".join(lines), rows)

    async def _source(self, turn: Turn) -> dict:
        source = next((s for s in await self.s.workspace.list_sources(turn.uid) if s["id"] == turn.number()), None)
        if not source:
            raise ActionError("Джерело не знайдено")
        return source

    async def source(self, turn: Turn) -> None:
        source = await self._source(turn)
        targets = await self.s.workspace.list_targets(turn.uid)
        text = f"{ui.title('📲 @' + source['username'])}\n\nКуди публікувати новини з цього каналу?"
        rows: kb.Rows = [
            [kb.button(kb.choice(t["id"] == source.get("target_id"), ui.short(_title(t), 36)), f"chsrs:{source['id']}:{t['id']}")]
            for t in targets
        ]
        if not targets:
            text = f"{ui.title('📲 @' + source['username'])}\n\nКанал для публікації ще не вибрано."
        rows += [[kb.danger("🗑 Прибрати джерело", f"chsx:{source['id']}")], kb.back("src")]
        await turn.show(text, rows)

    async def source_route(self, turn: Turn) -> None:
        await self.s.workspace.route_source(turn.uid, turn.number(), turn.number(1))
        await turn.toast("Збережено")
        await self.source(turn)

    async def source_ask(self, turn: Turn) -> None:
        target_id = turn.number() if turn.args else None
        text = (
            f"{ui.title('➕ Нове джерело')}\n\nОбери канал кнопкою під полем вводу, перешли пост із нього "
            "або надішли один чи кілька:\n<code>@channel1 @channel2 t.me/channel3</code>\n\n" + ui.hint("Підходять лише публічні канали.")
        )
        back = f"cht:{target_id}" if target_id else "src"
        await turn.ask_with_picker("source_add", text, kb.pick_source(), PICK_HINT, back=back, target_id=target_id)

    async def source_add(self, turn: Turn) -> None:
        chat = forwarded_channel(turn.message)
        if chat is not None:
            if not chat.username:
                raise ActionError("Це закритий канал. Джерелом може бути лише публічний")
            await self._save_sources(turn, [chat.username])
        else:
            await self._save_sources(turn, [item for item in re.split(r"[\s,]+", turn.text) if item])

    async def source_picked(self, turn: Turn) -> None:
        username = turn.message.chat_shared.username
        if not username:
            raise ActionError("Це закритий канал. Джерелом може бути лише публічний")
        await self._save_sources(turn, [username])

    async def _save_sources(self, turn: Turn, names: list[str]) -> None:
        target_id = turn.data.get("target_id")
        added, errors = [], []
        for name in names:
            try:
                added.append(await self.s.workspace.add_source(turn.uid, name, target_id))
            except ValueError as exc:
                errors.append(f"{name[:40]}: {exc}")
        if not added:
            raise ActionError("\n".join(errors[:5]) or "Надішли @назву каналу")
        self.s.sources_changed()
        note = "Додано " + ", ".join("@" + name for name in added[:10])
        if errors:
            note += "\nНе додано: " + "; ".join(errors[:5])
        await turn.accept(note)
        await self._show_sources(turn)

    async def source_delete_ask(self, turn: Turn) -> None:
        source = await self._source(turn)
        text = f"{ui.title('🗑 Прибрати джерело?')}\n\nБот перестане читати @{ui.esc(source['username'])}."
        await turn.show(text, [[kb.danger("🗑 Так, прибрати", f"chsxok:{source['id']}")], kb.back(f"srcv:{source['id']}")])

    async def source_delete(self, turn: Turn) -> None:
        await self.s.workspace.delete_source(turn.uid, turn.number())
        self.s.sources_changed()
        await turn.toast("Джерело прибрано")
        await self._show_sources(turn)

    # ---- sites and fixtures ----------------------------------------------------------------------------
    async def web_on(self, turn: Turn) -> None:
        await self.s.workspace.set_setting(turn.uid, "web_sources_enabled", True)
        await turn.toast("Новини з сайтів увімкнено")
        await self.home(turn)

    async def web(self, turn: Turn) -> None:
        ws = await self.s.workspace.settings(turn.uid)
        if turn.args:
            action = turn.arg()
            if action == "on":
                await self.s.workspace.set_setting(turn.uid, "web_sources_enabled", not ws.web_enabled)
            elif action == "fx":
                await self.s.workspace.set_setting(turn.uid, "daily_fixtures_enabled", not ws.fixtures_enabled)
            elif action == "sc":
                await self.s.workspace.set_setting(turn.uid, "web_min_score", turn.number(1))
            elif action == "dl":
                await self.s.workspace.set_setting(turn.uid, "web_max_per_day", ws.web_max_per_day + turn.number(1))
            ws = await self.s.workspace.settings(turn.uid)
        at = "{:02d}:{:02d}".format(*self.s.settings.daily_fixtures_hm)
        text = (
            f"{ui.title('🌐 Сайти й матчі')}\n\n"
            "🌐 <b>Новини з сайтів.</b> Бот читає стрічки спортивних медіа, вибирає найважливіше й готує пост із картинкою. "
            "Сесія Telegram для цього не потрібна.\n\n"
            f"⚽ <b>Матчі дня.</b> Щодня о {at} у канал виходить розклад головних матчів."
        )
        rows: kb.Rows = [[kb.button(kb.toggle(ws.web_enabled, "Новини з сайтів"), "web:on")]]
        if ws.web_enabled:
            rows.append([kb.button(kb.choice(ws.web_min_score == score, label), f"web:sc:{score}") for score, label in IMPORTANCE])
            rows.append(kb.stepper(f"📰 до {ws.web_max_per_day} на день", "web:dl:-1", "web:dl:1"))
        rows += [[kb.button(kb.toggle(ws.fixtures_enabled, "Матчі дня"), "web:fx")], kb.back("ch")]
        await turn.show(text, rows)
