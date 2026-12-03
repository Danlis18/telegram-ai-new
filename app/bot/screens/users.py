"""People who may use the bot. Only the owner sees these screens."""

from __future__ import annotations

from app.bot import keyboards as kb
from app.bot import ui
from app.bot.turn import Screens, Turn
from app.services.actions import ActionError


class UserScreens(Screens):
    def __init__(self, services) -> None:
        super().__init__(services)
        self.routes = {"us": self.users, "usa": self.add_ask, "usv": self.user, "ust": self.switch}
        self.answers = {"user_add": self.add}
        self.picked = {kb.PICK_USER: self.add_picked}

    def _owner_only(self, turn: Turn) -> None:
        if not self.s.settings.is_owner(turn.uid):
            raise ActionError("Це може лише власник бота")

    @staticmethod
    def _name(user: dict) -> str:
        return user.get("display_name") or str(user["telegram_user_id"])

    async def users(self, turn: Turn) -> None:
        self._owner_only(turn)
        rows: kb.Rows = []
        for user in await self.s.workspace.list_users():
            if user["role"] == "owner":
                continue
            rows.append([kb.button(kb.toggle(bool(user["is_active"]), ui.short(self._name(user), 40)), f"usv:{user['telegram_user_id']}")])
        text = f"{ui.title('👥 Користувачі')}\n\n" + (
            "У кожного свої канали, джерела, налаштування й ліміти." if rows else "Поки що ботом користуєшся лише ти."
        )
        await turn.show(text, [*rows, [kb.main("➕ Додати людину", "usa")], kb.back("set")])

    async def _user(self, turn: Turn) -> dict:
        self._owner_only(turn)
        user = await self.s.workspace.get_user(turn.number())
        if not user or user["role"] == "owner":
            raise ActionError("Користувача не знайдено")
        return user

    async def user(self, turn: Turn) -> None:
        user = await self._user(turn)
        active = bool(user["is_active"])
        text = (
            f"{ui.title('👤 ' + self._name(user))}\n\nID: <code>{user['telegram_user_id']}</code>\nДоступ: {'є' if active else 'вимкнено'}"
        )
        data = f"ust:{user['telegram_user_id']}"
        await turn.show(text, [[kb.danger("🚫 Забрати доступ", data) if active else kb.main("✅ Дати доступ", data)], kb.back("us")])

    async def switch(self, turn: Turn) -> None:
        user = await self._user(turn)
        await self.s.workspace.set_user_active(user["telegram_user_id"], not user["is_active"])
        self.s.sources_changed()
        await turn.toast("Доступ забрано" if user["is_active"] else "Доступ надано")
        await self.user(turn)

    async def add_ask(self, turn: Turn) -> None:
        self._owner_only(turn)
        text = (
            f"{ui.title('➕ Нова людина')}\n\nОбери її кнопкою під полем вводу або надішли її ID та ім’я:\n<code>123456789 Олена</code>\n\n"
            + ui.hint("Свій ID людина дізнається в цьому боті командою /id.")
        )
        await turn.ask_with_picker("user_add", text, kb.pick_user(), "Обери людину кнопкою під полем вводу ↓", back="us")

    async def _save(self, turn: Turn, user_id: int, name: str) -> None:
        self._owner_only(turn)
        await self.s.workspace.add_user(user_id, name)
        await turn.accept("Людину додано. Попроси її написати боту /start")
        await self.users(turn)

    async def add(self, turn: Turn) -> None:
        raw_id, _, name = turn.text.partition(" ")
        if not raw_id.isdigit():
            raise ActionError("Потрібен числовий ID, наприклад 123456789 Олена")
        await self._save(turn, int(raw_id), name)

    async def add_picked(self, turn: Turn) -> None:
        person = turn.message.users_shared.users[0]
        name = " ".join(filter(None, [person.first_name, person.last_name]))
        await self._save(turn, person.user_id, name)
