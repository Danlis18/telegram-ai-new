"""Telegram bot: who may use it, and which screen handles what.

Screens live in ``app/bot/screens``. This module only receives updates, checks access, picks
the handler and turns every error into an understandable message.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from telegram import BotCommand, CopyTextButton, MenuButtonWebApp, Update, WebAppInfo
from telegram import InlineKeyboardButton as Btn
from telegram.error import BadRequest
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from app.bot import keyboards as kb
from app.bot import ui
from app.bot.screens.channels import ChannelScreens
from app.bot.screens.home import HomeScreens
from app.bot.screens.posts import PostScreens
from app.bot.screens.settings import SettingsScreens
from app.bot.screens.users import UserScreens
from app.bot.turn import Handler, Turn
from app.services.actions import ActionError

log = logging.getLogger(__name__)
COMMANDS = (
    ("menu", "Головне меню"),
    ("posts", "Переглянути нові пости"),
    ("channels", "Канали й джерела"),
    ("settings", "Налаштування"),
    ("help", "Як це працює"),
    ("cancel", "Скасувати дію"),
)
OPEN_CHANNEL_PICKER = "channel"  # t.me/<bot>?start=channel, used by the Mini App


def _merge(*groups: dict) -> dict:
    """Join handler tables and refuse two handlers under one name."""
    result: dict = {}
    for group in groups:
        if clash := result.keys() & group.keys():
            raise ValueError(f"Duplicate bot handlers: {sorted(map(str, clash))}")
        result.update(group)
    return result


class BotApplication:
    def __init__(self, services) -> None:
        self.s = services
        self.app: Application | None = None
        self.home = HomeScreens(services)
        self.posts = PostScreens(services)
        self.channels = ChannelScreens(services, self.home.home)
        self.settings = SettingsScreens(services, self.home.home)
        self.users = UserScreens(services)
        screens = (self.home, self.posts, self.channels, self.settings, self.users)
        self.routes: dict[str, Handler] = _merge(*(s.routes for s in screens))
        self.answers: dict[str, Handler] = _merge(*(s.answers for s in screens))
        self.images: dict[str, Handler] = self.settings.images
        self.picked: dict[int, Handler] = _merge(self.channels.picked, self.users.picked)

    # ---- lifecycle ---------------------------------------------------------------------------
    def build(self) -> Application:
        app = Application.builder().bot(self.s.bot).concurrent_updates(self.s.settings.telegram_concurrent_updates).build()
        # Private chats only: in a group the bot publishes into, people's messages are not for it.
        private = filters.ChatType.PRIVATE
        for name, handler in {
            "start": self.cmd_start,
            "menu": self.cmd_menu,
            "posts": self.cmd_posts,
            "channels": self.cmd_channels,
            "settings": self.cmd_settings,
            "help": self.cmd_help,
            "cancel": self.cmd_cancel,
            "id": self.cmd_id,
        }.items():
            app.add_handler(CommandHandler(name, handler, filters=private))
        app.add_handler(CallbackQueryHandler(self.on_button))
        app.add_handler(MessageHandler(private & (filters.StatusUpdate.CHAT_SHARED | filters.StatusUpdate.USERS_SHARED), self.on_picked))
        app.add_handler(MessageHandler(private & ~filters.COMMAND & ~filters.StatusUpdate.ALL, self.on_message))
        app.add_error_handler(self.on_error)
        return app

    async def start(self) -> None:
        app = self.build()
        await app.initialize()
        await app.start()
        await app.updater.start_polling(drop_pending_updates=True, allowed_updates=["message", "callback_query"])
        self.app = app
        self.s.bot_username = self.s.bot.username
        await self._configure_menu()
        self.s.health.mark("bot", "online", f"@{self.s.bot_username}")

    async def stop(self) -> None:
        if self.app is None:
            return
        await self.app.updater.stop()
        await self.app.stop()
        await self.app.shutdown()

    async def _configure_menu(self) -> None:
        await self.s.bot.set_my_commands([BotCommand(name, text) for name, text in COMMANDS])
        url = self.s.settings.miniapp_url
        if url:
            try:
                await self.s.bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Застосунок", web_app=WebAppInfo(url=url)))
            except BadRequest:
                log.warning("Cannot set Mini App menu button (URL must be HTTPS)")

    # ---- access & errors -------------------------------------------------------------------------
    async def _turn(self, update: Update, context: ContextTypes.DEFAULT_TYPE, args: Sequence[str] = ()) -> Turn | None:
        user = update.effective_user
        if user and await self.s.workspace.is_authorized(user.id):
            return Turn(self.s, update, context, int(user.id), args)
        if update.callback_query:
            await update.callback_query.answer("Немає доступу", show_alert=True)
        elif update.effective_message and user:
            copy = Btn("⧉ Скопіювати ID", copy_text=CopyTextButton(str(user.id)))
            await update.effective_message.reply_text(
                f"{ui.title('Немає доступу')}\n\nТвій ID: <code>{user.id}</code>\n\nНадішли його власнику бота, щоб отримати доступ.",
                parse_mode="HTML",
                reply_markup=kb.markup([[copy]]),
            )
        return None

    async def _run(self, turn: Turn, handler: Handler) -> None:
        try:
            await handler(turn)
        except (ActionError, ValueError) as exc:
            await self._explain(turn, str(exc))
        except Exception:
            log.exception("Bot action failed: %s", getattr(turn.update.callback_query, "data", None) or "message")
            await self._explain(turn, "Сталася помилка. Спробуй ще раз.")
        finally:
            await turn.toast()

    @staticmethod
    async def _explain(turn: Turn, text: str) -> None:
        if turn.update.callback_query and not turn.answered:
            await turn.toast(text, alert=True)
        else:
            await turn.complain(text)

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        log.error("Bot handler failed", exc_info=context.error)

    # ---- commands ------------------------------------------------------------------------------------
    async def _command(self, update: Update, context: ContextTypes.DEFAULT_TYPE, handler: Handler, args: Sequence[str] = ()) -> None:
        turn = await self._turn(update, context, args)
        if turn is None:
            return
        await turn.end_question()
        await self._run(turn.fresh(), handler)

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        turn = await self._turn(update, context)
        if turn is None:
            return
        await turn.end_question()
        # Untracked on purpose: deleting this message would also remove the keyboard it carries.
        await turn.send(f"<code>{ui.PROMPT}</code> <b>{ui.esc(self.s.settings.brand_name)}</b> на зв’язку", kb.navigation(), track=False)
        picker = OPEN_CHANNEL_PICKER in (context.args or [])
        await self._run(turn.fresh(), self.channels.target_ask if picker else self.home.home)

    async def cmd_menu(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._command(update, context, self.home.home)

    async def cmd_posts(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._command(update, context, self.posts.queue)

    async def cmd_channels(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._command(update, context, self.channels.channels)

    async def cmd_settings(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._command(update, context, self.settings.settings)

    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._command(update, context, self.home.help)

    async def cmd_cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._command(update, context, self.home.home)

    async def cmd_id(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Works without access: this is how a new person learns the ID to send to the owner."""
        user_id = update.effective_user.id
        copy = Btn("⧉ Скопіювати", copy_text=CopyTextButton(str(user_id)))
        await update.effective_message.reply_text(f"Твій ID: <code>{user_id}</code>", parse_mode="HTML", reply_markup=kb.markup([[copy]]))

    # ---- buttons, pickers and messages ------------------------------------------------------------------
    async def on_button(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        action, *args = (update.callback_query.data or "noop").split(":")
        turn = await self._turn(update, context, args)
        if turn is None:
            return
        handler = self.routes.get(action)
        if handler is None:
            await turn.toast("Кнопка застаріла. Відкрий меню ще раз", alert=True)
            return
        if action != "noop":
            await turn.end_question()  # any other button means the person changed their mind
        await self._run(turn, handler)

    async def on_picked(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        turn = await self._turn(update, context)
        if turn is None:
            return
        shared = turn.message.chat_shared or turn.message.users_shared
        handler = self.picked.get(shared.request_id)
        if handler:
            await self._run(turn, handler)

    async def on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        turn = await self._turn(update, context)
        if turn is None:
            return
        shortcut = {kb.NAV_POSTS: self.posts.queue, kb.NAV_MENU: self.home.home, kb.PICK_CANCEL: self.home.home}.get(turn.text)
        if shortcut:
            await turn.delete_input()
            await turn.end_question()
            await self._run(turn.fresh(), shortcut)
            return
        kind = turn.data.get("kind")
        has_image = bool(turn.message.photo or turn.message.document)
        handler = self.images.get(kind) if has_image and kind in self.images else self.answers.get(kind)
        if handler is None:
            turn.notice = ui.hint("Я не чекав повідомлення. Обери, що зробити.")
            turn.fresh()
            handler = self.home.home
        await self._run(turn, handler)
