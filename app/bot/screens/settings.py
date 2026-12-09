"""Everything that is set up once: publishing mode, amount of posts, AI, photos and the OpenAI key."""

from __future__ import annotations

import base64

from app.bot import keyboards as kb
from app.bot import ui
from app.bot.turn import Handler, Screens, Turn
from app.db.workspace import PERIODS, PRESETS, matching_preset
from app.services import imaging
from app.services.actions import ActionError
from app.services.premium_emoji import pack_name

MAX_IMAGE = 8 * 1024 * 1024
PROMPTS = {
    # key: (setting, title, question, screen to return to)
    "topic": (
        "channel_topic",
        "🎯 Про що канал",
        "Опиши одним реченням, про що канал і для кого. Наприклад: <i>футбол, теніс і бокс для українських уболівальників</i>.",
        "ai",
    ),
    "text": (
        "text_prompt_custom",
        "✍️ Як писати",
        "Опиши стиль: довжину, тон, чого уникати. AI дотримуватиметься цього в кожному пості.",
        "ai",
    ),
    "emoji": (
        "emoji_prompt_custom",
        "😀 Emoji",
        "Опиши, які emoji ставити і скільки. Наприклад: <i>один на початку, прапор країни</i>.",
        "ai",
    ),
    "image": ("image_prompt_custom", "🖼 Правила для фото", "Опиши, як обробляти фото: що прибирати, а що залишати.", "pho"),
}


class SettingsScreens(Screens):
    def __init__(self, services, home: Handler) -> None:
        super().__init__(services)
        self.home = home
        self.routes = {
            "set": self.settings,
            "mode": self.mode,
            "tgl": self.toggle,
            "auto": self.autopilot,
            "qt": self.quotas,
            "qtp": self.quota_preset,
            "qte": self.quota,
            "qtd": self.quota_count,
            "qdd": self.quota_delay,
            "ai": self.ai,
            "pmt": self.prompt_ask,
            "pmt0": self.prompt_clear,
            "pe": self.premium_emoji,
            "peb": self.premium_emoji_block_used,
            "pex": self.premium_emoji_remove,
            "peu": self.premium_emoji_unblock,
            "pea": self.premium_emoji_add_ask,
            "pebl": self.premium_emoji_block_ask,
            "pho": self.photos,
            "logo": self.logo_ask,
            "logox": self.logo_delete_ask,
            "logoxok": self.logo_delete,
            "tpl": self.templates,
            "tplu": self.template_ask,
            "tplm": self.template_mode,
            "tplv": self.template,
            "tpls": self.template_select,
            "tpld": self.template_delete,
            "key": self.key,
            "keya": self.key_ask,
            "keyx": self.key_delete_ask,
            "keyxok": self.key_delete,
        }
        self.answers = {
            "prompt": self.prompt,
            "api_key": self.key_save,
            "logo": self.image_expected,
            "template": self.image_expected,
            "emoji_pack": self.premium_emoji_add,
            "emoji_block": self.premium_emoji_block,
        }
        self.images = {"logo": self.logo_save, "template": self.template_save}

    # ---- hub -----------------------------------------------------------------------------------
    async def settings(self, turn: Turn) -> None:
        ws = await self.s.workspace.settings(turn.uid)
        key = await self.s.ai.key_status(turn.uid)
        openai = "власний" if key["custom"] else "спільний" if key["shared_available"] else "немає"
        rows: kb.Rows = [
            [kb.button(f"🚦 Публікація · {'автопілот' if ws.autopilot else 'навчання'}", "mode")],
            [kb.button(f"📊 Кількість · {ui.up_to(sum(ws.quotas.values()))} на день", "qt")],
            [kb.button("✍️ Тексти й тематика", "ai"), kb.button("🖼 Фото", "pho")],
            [kb.button(f"🔑 Ключ OpenAI · {openai}", "key")],
            [kb.button(kb.toggle(not ws.paused, "Збір новин"), "tgl:paused")],
        ]
        if self.s.settings.is_owner(turn.uid):
            rows.append([kb.button("👥 Користувачі", "us")])
        rows += [[kb.button("📈 Статистика", "st"), kb.button("❓ Довідка", "help")], kb.back()]
        await turn.show(f"{ui.title('⚙️ Налаштування')}\n\nЗміни зберігаються одразу.", rows)

    async def mode(self, turn: Turn) -> None:
        ws = await self.s.workspace.settings(turn.uid)
        accuracy = await self.s.curator.accuracy(turn.uid)
        learned = (
            f"Вгадую твій вибір: {accuracy.approved} з {accuracy.total} останніх перших пропозицій, рішень усього: {accuracy.decisions}."
            if accuracy.total
            else "Рішень ще немає: схвалюй або відхиляй пропозиції, і я вчитимусь."
        )
        text = (
            f"{ui.title('🚦 Публікація')}\n\n"
            "<b>🎓 Навчання</b>: коли звільняється місце в розкладі, я пропоную найцікавішу новину без AI. "
            "Переписую лише ту, яку ти схвалиш.\n\n"
            "<b>🤖 Автопілот</b>: вибираю, переписую й ставлю в чергу сам.\n\n"
            f"{learned}" + ("" if ws.autopilot else "\n\n<b>Схвалений і переписаний пост</b>: чекає на тебе або сам стає в чергу.")
        )
        rows = [
            [
                kb.button(kb.choice(not ws.autopilot, "🎓 Навчання"), "auto:off"),
                kb.button(kb.choice(ws.autopilot, "🤖 Автопілот"), "auto:on"),
            ],
            []
            if ws.autopilot
            else [
                kb.button(kb.choice(not ws.publish_auto, "✋ Пост чекає"), "tgl:manual"),
                kb.button(kb.choice(ws.publish_auto, "⏳ Сам у чергу"), "tgl:auto"),
            ],
            [kb.button(kb.toggle(not ws.require_media, "Брати новини без фото"), "tgl:media")],
            kb.back("set"),
        ]
        await turn.show(text, rows)

    async def autopilot(self, turn: Turn) -> None:
        enable = turn.arg() == "on"
        await self.s.workspace.set_setting(turn.uid, "selection_mode", "autopilot" if enable else "approve")
        await self.s.workspace.set_setting(turn.uid, "autopilot_offered", True)
        await turn.toast("Автопілот увімкнено: публікую сам" if enable else "Навчання: пропоную, ти вирішуєш")
        self.s.curator.wake()
        await self.mode(turn)

    async def toggle(self, turn: Turn) -> None:
        ws = await self.s.workspace.settings(turn.uid)
        save = self.s.workspace.set_setting
        match turn.arg():
            case "manual" | "auto" as mode:
                await save(turn.uid, "publish_mode", mode)
                await self.mode(turn)
            case "media":
                await save(turn.uid, "require_media", not ws.require_media)
                await self.mode(turn)
            case "paused":
                await save(turn.uid, "processing_paused", not ws.paused)
                await turn.toast("Збір новин увімкнено" if ws.paused else "Збір новин на паузі")
                await self.settings(turn)
            case "photo":
                await save(turn.uid, "photo_edit_mode", "manual" if ws.photo_auto else "auto")
                await self.photos(turn)

    # ---- how many posts ---------------------------------------------------------------------------
    async def quotas(self, turn: Turn) -> None:
        ws = await self.s.workspace.settings(turn.uid)
        overview = await self.s.quotas.overview(turn.uid, ws)
        current = matching_preset(ws.quotas, ws.delays)
        lines = [
            f"<b>{ui.esc(item['label'])}</b>\n{ui.up_to(item['quota'])}, не частіше ніж раз на {item['delay_minutes']} хв. "
            f"Сьогодні: {item['count']}"
            for item in overview.values()
        ]
        text = f"{ui.title('📊 Кількість постів')}\n\n" + "\n\n".join(lines) + "\n\n" + ui.hint("Вночі, з 00:00 до 06:00, бот відпочиває.")
        rows: kb.Rows = [[kb.button(kb.choice(current == key, preset.label), f"qtp:{key}") for key, preset in PRESETS.items()]]
        rows.append([kb.button(f"✏️ {PERIODS[key][2].split()[1]}", f"qte:{key}") for key in PERIODS])
        await turn.show(text, [*rows, kb.back("set")])

    async def quota_preset(self, turn: Turn) -> None:
        preset = PRESETS.get(turn.arg())
        if preset is None:
            raise ActionError("Кнопка застаріла")
        for key in PERIODS:
            await self.s.workspace.set_setting(turn.uid, f"quota_{key}", preset.quotas[key])
            await self.s.workspace.set_setting(turn.uid, f"quota_delay_{key}", preset.delay)
        await turn.toast("Збережено")
        await self.quotas(turn)

    def _period(self, turn: Turn) -> str:
        if turn.arg() not in PERIODS:
            raise ActionError("Кнопка застаріла")
        return turn.arg()

    async def quota(self, turn: Turn) -> None:
        period = self._period(turn)
        ws = await self.s.workspace.settings(turn.uid)
        text = f"{ui.title('📊 Кількість постів')}\n\n<b>{ui.esc(PERIODS[period][2])}</b>\n\nСкільки постів і з якою паузою між ними."
        rows = [
            kb.stepper(ui.posts(ws.quotas[period]), f"qtd:{period}:-1", f"qtd:{period}:1"),
            kb.stepper(f"пауза {ws.delays[period]} хв", f"qdd:{period}:-15", f"qdd:{period}:15"),
            kb.back("qt"),
        ]
        await turn.show(text, rows)

    async def quota_count(self, turn: Turn) -> None:
        period = self._period(turn)
        ws = await self.s.workspace.settings(turn.uid)
        await self.s.workspace.set_setting(turn.uid, f"quota_{period}", ws.quotas[period] + turn.number(1))
        await self.quota(turn)

    async def quota_delay(self, turn: Turn) -> None:
        period = self._period(turn)
        ws = await self.s.workspace.settings(turn.uid)
        await self.s.workspace.set_setting(turn.uid, f"quota_delay_{period}", ws.delays[period] + turn.number(1))
        await self.quota(turn)

    # ---- AI ----------------------------------------------------------------------------------------
    async def ai(self, turn: Turn) -> None:
        ws = await self.s.workspace.settings(turn.uid)

        def value(text: str) -> str:
            return ui.esc(ui.short(text, 120)) if text else ui.hint("стандартно")

        text = (
            f"{ui.title('✍️ Тексти й тематика')}\n\n<b>Про що канал</b>\n{value(ws.channel_topic)}\n\n"
            f"<b>Як писати</b>\n{value(ws.text_prompt)}\n\n<b>Emoji</b>\n{value(ws.emoji_prompt)}\n\n{self._premium_emoji_note()}"
        )
        rows = [
            [kb.button("✏️ Про що канал", "pmt:topic")],
            [kb.button("✏️ Як писати", "pmt:text"), kb.button("✏️ Emoji", "pmt:emoji")],
            [kb.button("✨ Набори преміум-емодзі", "pe")] if self.s.settings.is_owner(turn.uid) else [],
            kb.back("set"),
        ]
        await turn.show(text, rows)

    def _premium_emoji_note(self) -> str:
        premium = self.s.premium
        if not premium.configured:
            return "<b>✨ Premium emoji:</b> підключи Premium-акаунт, і кожен emoji в пості стане Premium."
        account = f"@{ui.esc(getattr(premium, 'username', '') or '')}" if premium.online else "Premium-акаунт"
        return f"<b>✨ Premium emoji:</b> кожен emoji в пості стає Premium через {account}."

    # ---- Premium emoji packs ---------------------------------------------------------------------------
    def _owner(self, turn: Turn) -> None:
        if not self.s.settings.is_owner(turn.uid):
            raise ActionError("Набори emoji змінює лише власник бота")

    async def premium_emoji(self, turn: Turn) -> None:
        self._owner(turn)
        catalog = self.s.premium_emoji
        own, blocked, used = await catalog.owner_packs(), await catalog.blocked_packs(), await catalog.used_packs()
        closed = {name.casefold() for name in blocked}

        def pack(short: str, title: str = "") -> str:
            name = ui.esc(title or short)
            return f'<a href="https://t.me/addemoji/{ui.esc(short)}">{name}</a>' if short else name

        lines = [
            ui.title("✨ Premium emoji"),
            "",
            self._premium_emoji_note(),
            "Звідки беру: твої набори, потім офіційні набори Telegram, потім підказки Telegram. "
            "Рекламні набори (ставки, казино, бонуси) не беру ніколи.",
            "",
            "<b>Твої набори</b>",
            *([f"• {pack(name)}" for name in own] or [ui.hint("немає")]),
            "",
            "<b>Заблоковані</b>",
            *([f"• {pack(name)}" for name in blocked] or [ui.hint("немає")]),
        ]
        recent = [row for row in used if row.get("short", "").casefold() not in closed][:4]
        if recent:
            lines += ["", "<b>Звідки emoji в останніх постах</b>"]
            lines += [f"• {pack(row.get('short', ''), row.get('title', ''))} · {int(row.get('count') or 0)}" for row in recent]
        rows: kb.Rows = [
            [kb.danger(f"🚫 {ui.short(row.get('title') or row['short'], 28)}", f"peb:{row['id']}")] for row in recent if row.get("short")
        ]
        rows += [[kb.button(f"✖ Прибрати {ui.short(name, 24)}", f"pex:{index}")] for index, name in enumerate(own[:3])]
        rows += [[kb.button(f"↩️ Дозволити {ui.short(name, 24)}", f"peu:{index}")] for index, name in enumerate(blocked[:3])]
        rows += [[kb.button("➕ Додати набір", "pea"), kb.button("🚫 Заблокувати набір", "pebl")], kb.back("ai")]
        await turn.show("\n".join(lines), rows)

    async def premium_emoji_block_used(self, turn: Turn) -> None:
        self._owner(turn)
        wanted = turn.arg()
        row = next((row for row in await self.s.premium_emoji.used_packs() if str(row["id"]) == wanted and row.get("short")), None)
        if row is None:
            raise ActionError("Кнопка застаріла")
        await self.s.premium_emoji.block(row["short"])
        await turn.toast(f"Більше не беру emoji з «{ui.short(row.get('title') or row['short'], 40)}»")
        await self.premium_emoji(turn)

    async def _pick(self, turn: Turn, items: list[str]) -> str:
        index = turn.number()
        if not 0 <= index < len(items):
            raise ActionError("Кнопка застаріла")
        return items[index]

    async def premium_emoji_remove(self, turn: Turn) -> None:
        self._owner(turn)
        await self.s.premium_emoji.remove_pack(await self._pick(turn, await self.s.premium_emoji.owner_packs()))
        await turn.toast("Набір прибрано")
        await self.premium_emoji(turn)

    async def premium_emoji_unblock(self, turn: Turn) -> None:
        self._owner(turn)
        await self.s.premium_emoji.unblock(await self._pick(turn, await self.s.premium_emoji.blocked_packs()))
        await turn.toast("Набір знову дозволено")
        await self.premium_emoji(turn)

    async def premium_emoji_add_ask(self, turn: Turn) -> None:
        self._owner(turn)
        text = (
            f"{ui.title('➕ Набір emoji')}\n\nНадішли посилання на набір: <code>t.me/addemoji/…</code>\n"
            "Його emoji я ставитиму першими. Перевірити набір можна, відкривши посилання в Telegram."
        )
        await turn.ask("emoji_pack", text, back="pe")

    async def premium_emoji_block_ask(self, turn: Turn) -> None:
        self._owner(turn)
        text = f"{ui.title('🚫 Заблокувати набір')}\n\nНадішли посилання на набір: <code>t.me/addemoji/…</code>"
        await turn.ask("emoji_block", text, back="pe")

    async def premium_emoji_add(self, turn: Turn) -> None:
        self._owner(turn)
        pack, usable = await self.s.premium_emoji.add_pack(turn.text)
        await turn.accept(f"Додано «{ui.short(pack.title or pack.short_name, 40)}»: {usable} emoji")
        await self.premium_emoji(turn)

    async def premium_emoji_block(self, turn: Turn) -> None:
        self._owner(turn)
        name = pack_name(turn.text)
        await self.s.premium_emoji.block(name)
        await turn.accept(f"Заблоковано {name}")
        await self.premium_emoji(turn)

    def _prompt(self, turn: Turn) -> tuple[str, str, str, str, str]:
        kind = turn.arg()
        if kind not in PROMPTS:
            raise ActionError("Кнопка застаріла")
        return (kind, *PROMPTS[kind])

    async def prompt_ask(self, turn: Turn) -> None:
        kind, setting, title, question, back = self._prompt(turn)
        ws = await self.s.workspace.settings(turn.uid)
        current = {"topic": ws.channel_topic, "text": ws.text_prompt, "emoji": ws.emoji_prompt, "image": ws.image_prompt}[kind]
        text = f"{ui.title(title)}\n\n{question}"
        if current:
            text += f"\n\n<b>Зараз:</b>\n{ui.esc(ui.short(current, 600))}"
        rows = [[kb.button("↩️ Повернути стандартне", f"pmt0:{kind}")]] if current else []
        await turn.ask("prompt", text, back=back, rows=rows, setting=setting, back_to=back)

    async def prompt(self, turn: Turn) -> None:
        if not turn.text:
            raise ActionError("Надішли текст")
        setting, back = turn.data["setting"], turn.data["back_to"]
        await self.s.workspace.set_setting(turn.uid, setting, turn.text)
        await turn.accept("Збережено")
        await self.routes[back](turn)

    async def prompt_clear(self, turn: Turn) -> None:
        _, setting, _, _, back = self._prompt(turn)
        await self.s.workspace.set_setting(turn.uid, setting, "")
        await turn.toast("Повернуто стандартне")
        await self.routes[back](turn)

    # ---- photos --------------------------------------------------------------------------------------
    async def photos(self, turn: Turn) -> None:
        ws = await self.s.workspace.settings(turn.uid)
        rules = ui.esc(ui.short(ws.image_prompt, 120)) if ws.image_prompt else ui.hint("стандартно")
        ai = (
            "✅ увімкнено: AI прибирає чужі логотипи й водяні знаки на самому фото, за твоїми правилами"
            if ws.photo_auto
            else "вимкнено: логотипи, накладені на саме фото, залишаться. Увімкни, щоб AI їх прибирав (платно, лише для схвалених постів)"
        )
        text = (
            f"{ui.title('🖼 Фото')}\n\n"
            "Завжди й безкоштовно: якщо фото з джерела вставлене в їхню картку (фон, лого, банер букмекера), "
            "бот вирізає саме фото, а потім ставить твій логотип.\n\n"
            f"<b>AI-чищення:</b> {ai}\n\n"
            "<b>Меми:</b> на картці поста 🛠 Ще → 🔄 Переписати + мем або 🎭 Новий мем. "
            "Бот бере відомий мем з інтернету, пише до нього підпис про новину і ставить замість фото.\n\n"
            f"<b>Правила</b>\n{rules}\n\n"
            f"<b>Логотип:</b> {'додано' if ws.brand_logo_b64 else 'немає'}\n"
            f"<b>Рамка поверх фото:</b> {'увімкнено' if ws.template_enabled else 'вимкнено'}"
        )
        logo = [kb.button("✏️ Замінити логотип", "logo"), kb.danger("🗑 Прибрати", "logox")] if ws.brand_logo_b64 else [
            kb.button("➕ Логотип", "logo")
        ]  # fmt: skip
        rows = [
            [kb.button(kb.toggle(ws.photo_auto, "Обробляти фото автоматично"), "tgl:photo")],
            [kb.button("✏️ Правила", "pmt:image"), kb.button("🖼 Рамки", "tpl")],
            logo,
            kb.back("set"),
        ]
        await turn.show(text, rows)

    async def image_expected(self, turn: Turn) -> None:
        raise ActionError("Надішли картинку файлом PNG")

    async def logo_ask(self, turn: Turn) -> None:
        text = f"{ui.title('🏷 Логотип')}\n\nНадішли логотип файлом PNG із прозорим тлом, щонайменше 64×64."
        await turn.ask("logo", text, back="pho")

    async def _image(self, turn: Turn) -> tuple[bytes, int, int]:
        message = turn.message
        file = message.document or (message.photo[-1] if message.photo else None)
        if file is None:
            raise ActionError("Надішли картинку файлом PNG")
        if file.file_size and file.file_size > MAX_IMAGE:
            raise ActionError("Файл завеликий, потрібно до 8 МБ")
        data = bytes(await (await file.get_file()).download_as_bytearray())
        try:
            width, height = await imaging.validate(data)
        except imaging.ImageError as exc:
            raise ActionError(str(exc)) from exc
        return data, width, height

    async def logo_save(self, turn: Turn) -> None:
        data, width, height = await self._image(turn)
        if min(width, height) < 64:
            raise ActionError("Логотип замалий, потрібно щонайменше 64×64")
        await self.s.workspace.set_setting(turn.uid, "brand_logo_b64", base64.b64encode(data).decode("ascii"))
        await turn.accept("Логотип збережено")
        await self.photos(turn)

    async def logo_delete_ask(self, turn: Turn) -> None:
        await turn.show(f"{ui.title('🗑 Прибрати логотип?')}", [[kb.danger("🗑 Так, прибрати", "logoxok")], kb.back("pho")])

    async def logo_delete(self, turn: Turn) -> None:
        await self.s.workspace.set_setting(turn.uid, "brand_logo_b64", "")
        await turn.toast("Логотип прибрано")
        await self.photos(turn)

    async def templates(self, turn: Turn) -> None:
        ws = await self.s.workspace.settings(turn.uid)
        items = await self.s.feedback.templates(turn.uid)
        text = f"{ui.title('🖼 Рамки')}\n\nPNG із прозорістю, який накладається на оброблене фото."
        rows: kb.Rows = [[kb.button(kb.toggle(ws.template_enabled, "Накладати рамку"), "tplm")]] if items else []
        for item in items:
            selected = item["id"] == ws.selected_template_id
            rows.append([kb.button(kb.choice(selected, ui.short(item["name"], 36)), f"tplv:{item['id']}")])
        await turn.show(text, [*rows, [kb.main("➕ Додати рамку", "tplu")], kb.back("pho")])

    async def template_ask(self, turn: Turn) -> None:
        text = f"{ui.title('🖼 Нова рамка')}\n\nНадішли PNG файлом, без стиснення. Підпис до файла стане назвою."
        await turn.ask("template", text, back="tpl")

    async def template_save(self, turn: Turn) -> None:
        data, _, _ = await self._image(turn)
        if not await imaging.has_transparency(data):
            raise ActionError("У рамці немає прозорої області: вона повністю закрила б фото")
        name = turn.message.caption or getattr(turn.message.document, "file_name", None) or "Рамка"
        template_id = await self.s.feedback.add_template(turn.uid, name, data)
        await self.s.workspace.set_setting(turn.uid, "selected_template_id", str(template_id))
        await self.s.workspace.set_setting(turn.uid, "template_mode", "on")
        await turn.accept("Рамку додано й увімкнено")
        await self.templates(turn)

    async def template_mode(self, turn: Turn) -> None:
        ws = await self.s.workspace.settings(turn.uid)
        await self.s.workspace.set_setting(turn.uid, "template_mode", "off" if ws.template_enabled else "on")
        await self.templates(turn)

    async def template(self, turn: Turn) -> None:
        item = next((t for t in await self.s.feedback.templates(turn.uid) if t["id"] == turn.number()), None)
        if item is None:
            raise ActionError("Рамку не знайдено")
        rows = [
            [kb.main("⭐ Використовувати цю", f"tpls:{item['id']}")],
            [kb.danger("🗑 Видалити рамку", f"tpld:{item['id']}")],
            kb.back("tpl"),
        ]
        await turn.show(f"{ui.title('🖼 Рамка')}\n\n{ui.esc(ui.short(item['name'], 100))}", rows)

    async def template_select(self, turn: Turn) -> None:
        await self.s.workspace.set_setting(turn.uid, "selected_template_id", str(turn.number()))
        await self.templates(turn)

    async def template_delete(self, turn: Turn) -> None:
        template_id = turn.number()
        await self.s.feedback.delete_template(turn.uid, template_id)
        if (await self.s.workspace.settings(turn.uid)).selected_template_id == template_id:
            await self.s.workspace.set_setting(turn.uid, "selected_template_id", "")
        await turn.toast("Рамку видалено")
        await self.templates(turn)

    # ---- OpenAI key -----------------------------------------------------------------------------------
    async def key(self, turn: Turn) -> None:
        status = await self.s.ai.key_status(turn.uid)
        if status["custom"]:
            state = f"Використовується твій ключ {ui.esc(status['masked'])}"
        elif status["shared_available"]:
            state = "Використовується спільний ключ власника бота"
        else:
            state = "Ключа немає, тому AI не працює"
        text = f"{ui.title('🔑 Ключ OpenAI')}\n\n{state}.\n\nСвій ключ зберігається зашифрованим, повідомлення з ним бот одразу видаляє."
        rows = [
            [kb.button("✏️ Замінити ключ" if status["custom"] else "➕ Додати свій ключ", "keya")],
            [kb.danger("🗑 Видалити ключ", "keyx")] if status["custom"] else [],
            kb.back("set"),
        ]
        await turn.show(text, rows)

    async def key_ask(self, turn: Turn) -> None:
        text = (
            f"{ui.title('🔑 Ключ OpenAI')}\n\nСтвори ключ на <code>platform.openai.com</code> і надішли його сюди. Він починається з "
            "<code>sk-</code>.\n\nБот перевірить ключ, збереже зашифрованим і видалить твоє повідомлення."
        )
        await turn.ask("api_key", text, back="key")

    async def key_save(self, turn: Turn) -> None:
        # One attempt per question: otherwise the next ordinary message would be deleted too.
        text = turn.text
        deleted = await turn.delete_input()
        await turn.end_question()
        if not deleted:
            await turn.send(ui.err("Не вдалося видалити повідомлення з ключем. Видали його вручну."))
        try:
            await self.s.ai.set_workspace_key(turn.uid, text)
        except ValueError as exc:
            turn.notice = ui.err(str(exc))
        else:
            turn.notice = ui.ok("Ключ перевірено і збережено")
            if (await self.s.overview.get(turn.uid)).current_step:
                await self.home(turn)
                return
        await self.key(turn)

    async def key_delete_ask(self, turn: Turn) -> None:
        text = f"{ui.title('🗑 Видалити ключ?')}\n\nЯкщо спільного ключа немає, AI перестане писати тексти."
        await turn.show(text, [[kb.danger("🗑 Так, видалити", "keyxok")], kb.back("key")])

    async def key_delete(self, turn: Turn) -> None:
        await self.s.ai.delete_workspace_key(turn.uid)
        await turn.toast("Ключ видалено")
        await self.key(turn)
