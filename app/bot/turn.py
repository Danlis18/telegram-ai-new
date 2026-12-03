"""One step of the conversation: a pressed button or a received message, and the ways to answer it.

The chat stays readable because of three rules kept here and nowhere else:

* there is one menu message: it is edited in place, and a new one replaces the old one;
* a question waits for exactly one answer, and any other button cancels it;
* prompts and the person's answers are removed once they are no longer needed.
"""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from telegram import InlineKeyboardMarkup, LinkPreviewOptions, Message, ReplyKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from app.bot import keyboards as kb
from app.bot import ui
from app.services.actions import ActionError

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
_AWAIT, _SCREEN = "await", "screen"


class Turn:
    def __init__(self, services, update: Update, context: ContextTypes.DEFAULT_TYPE, uid: int, args: Sequence[str] = ()) -> None:
        self.s = services
        self.update = update
        self.context = context
        self.uid = uid
        self.args = list(args)
        self.notice = ""
        self._answered = False
        self._fresh = False

    # ---- what came in ------------------------------------------------------------------------
    @property
    def message(self) -> Message | None:
        return self.update.effective_message

    @property
    def text(self) -> str:
        return (self.message.text or "").strip() if self.message else ""

    @property
    def data(self) -> dict[str, Any]:
        """The pending question, if any."""
        return self.context.user_data.get(_AWAIT) or {}

    def arg(self, index: int = 0) -> str:
        if index >= len(self.args):
            raise ActionError("Кнопка застаріла. Відкрий меню ще раз")
        return self.args[index]

    def number(self, index: int = 0) -> int:
        value = self.arg(index)
        if not value.lstrip("-").isdigit():
            raise ActionError("Кнопка застаріла. Відкрий меню ще раз")
        return int(value)

    # ---- answers ------------------------------------------------------------------------------
    @property
    def answered(self) -> bool:
        return self._answered

    async def toast(self, text: str | None = None, *, alert: bool = False) -> None:
        """A short note over the chat. Telegram accepts only one per button press."""
        query = self.update.callback_query
        if query is None or self._answered:
            return
        self._answered = True
        with contextlib.suppress(BadRequest):
            await query.answer(text[:190] if text else None, show_alert=alert)

    def fresh(self) -> Turn:
        """Show the next screen as a new message: the pressed button belongs to a post card."""
        self._fresh = True
        return self

    async def show(self, text: str, rows: kb.Rows = ()) -> None:
        if self.notice:
            text = f"{self.notice}\n\n{text}"
        markup = kb.markup(list(rows))
        query = self.update.callback_query
        current = self.context.user_data.get(_SCREEN)
        edit_id = current
        if query is not None:
            pressed = query.message if query.message is not None and getattr(query.message, "text", None) is not None else None
            edit_id = pressed.message_id if pressed else None
        if edit_id is not None and not self._fresh:
            try:
                await self.s.bot.edit_message_text(
                    text, self.uid, edit_id, parse_mode="HTML", reply_markup=markup, link_preview_options=NO_PREVIEW
                )
                self.context.user_data[_SCREEN] = edit_id
                return
            except BadRequest as exc:
                if "not modified" in str(exc).lower():
                    self.context.user_data[_SCREEN] = edit_id
                    return
        message = await self.send(text, markup)
        self.context.user_data[_SCREEN] = message.message_id
        if current and current != message.message_id:
            await self._delete(current)

    async def send(self, text: str, markup: InlineKeyboardMarkup | ReplyKeyboardMarkup | None = None, *, track: bool = True) -> Message:
        message = await self.s.bot.send_message(self.uid, text, parse_mode="HTML", reply_markup=markup, link_preview_options=NO_PREVIEW)
        if track:
            await self.s.feedback.track_message(self.uid, message.message_id)
        return message

    async def _delete(self, message_id: int) -> None:
        with contextlib.suppress(TelegramError):
            await self.s.bot.delete_message(self.uid, message_id)

    async def dismiss(self) -> None:
        """Remove the message whose button was pressed."""
        if self.update.callback_query and self.update.callback_query.message:
            await self._delete(self.update.callback_query.message.message_id)

    async def delete_input(self) -> bool:
        """Remove the person's own message. Returns whether Telegram did it."""
        try:
            await self.message.delete()
        except TelegramError:
            return False
        return True

    # ---- questions ----------------------------------------------------------------------------
    async def ask(self, kind: str, text: str, *, back: str, rows: kb.Rows = (), **data: Any) -> None:
        """Turn the menu message into a question."""
        self.context.user_data[_AWAIT] = {"kind": kind, "messages": [], **data}
        await self.show(text, [*rows, kb.back(back, "✖️ Скасувати")])

    async def ask_below(self, kind: str, *texts: str, rows: kb.Rows = (), cancel: str = "x", **data: Any) -> None:
        """Ask with separate messages under a post card; they disappear after the answer."""
        sent = []
        for index, text in enumerate(texts):
            last = index == len(texts) - 1
            message = await self.send(text, kb.markup([*rows, kb.back(cancel, "✖️ Скасувати")]) if last else None)
            sent.append(message.message_id)
        self.context.user_data[_AWAIT] = {"kind": kind, "messages": sent, **data}

    async def ask_with_picker(self, kind: str, text: str, picker: ReplyKeyboardMarkup, pointer: str, *, back: str, **data: Any) -> None:
        """A question that can also be answered with Telegram's own list of channels or people."""
        await self.ask(kind, text, back=back, **data)
        message = await self.send(pointer, picker)
        self.data["messages"].append(message.message_id)
        self.data["picker"] = True

    async def end_question(self, note: str = "Гаразд, скасовано.") -> dict[str, Any]:
        """Forget the pending question and clean up after it. Safe to call when there is none."""
        data = self.context.user_data.pop(_AWAIT, None)
        if not data:
            return {}
        if data.get("picker"):
            # Telegram replaces a keyboard under the input field only together with a message.
            await self.send(note, kb.navigation(), track=False)
        for message_id in data["messages"]:
            await self._delete(message_id)
        return data

    async def accept(self, note: str) -> None:
        """The answer is fine: clean up and say so on top of the next screen."""
        await self.delete_input()
        data = await self.end_question(ui.ok(note))
        if data.get("picker"):
            self.fresh()  # the note has just been sent, the next screen goes below it
        else:
            self.notice = ui.ok(note)

    async def complain(self, text: str) -> None:
        """The answer does not fit: explain and keep waiting."""
        message = await self.send(ui.err(text))
        if self.data:
            self.data["messages"].append(message.message_id)


Handler = Callable[[Turn], Awaitable[None]]


class Screens:
    """A group of related screens: what they do when a button is pressed and when an answer arrives."""

    def __init__(self, services) -> None:
        self.s = services
        self.routes: dict[str, Handler] = {}
        self.answers: dict[str, Handler] = {}
