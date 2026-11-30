"""Who may publish where.

The bot is shared by all workspaces, so "the bot is an admin" is not enough: without checking
the person, any user could add somebody else's channel and publish into it.
"""

from __future__ import annotations

from dataclasses import dataclass

from telegram import Bot
from telegram.error import BadRequest, Forbidden

from app.core.config import Settings
from app.db.workspace import normalize_target


@dataclass(frozen=True)
class Channel:
    ref: str
    title: str


class ChannelAccess:
    def __init__(self, settings: Settings, bot: Bot) -> None:
        self.settings = settings
        self.bot = bot

    async def verify(self, user_id: int, channel_ref: str, title: str = "") -> Channel:
        """Return the channel if both the bot and this user may publish there, else raise ``ValueError``."""
        ref = normalize_target(channel_ref)
        try:
            chat = await self.bot.get_chat(int(ref) if ref.lstrip("-").isdigit() else ref)
            member = await self.bot.get_chat_member(chat.id, self.bot.id)
        except (BadRequest, Forbidden) as exc:
            raise ValueError("Бот не бачить цей канал. Додай бота адміністратором і спробуй ще раз") from exc
        if chat.type not in {"channel", "supergroup", "group"}:
            raise ValueError("Публікувати можна лише в канал або групу")
        can_post = member.status == "creator" or (
            member.status == "administrator" and (chat.type != "channel" or bool(getattr(member, "can_post_messages", False)))
        )
        if not can_post:
            raise ValueError("Бот має бути адміністратором каналу з правом публікації")
        if not self.settings.is_owner(user_id):
            try:
                person = await self.bot.get_chat_member(chat.id, user_id)
            except (BadRequest, Forbidden) as exc:
                raise ValueError("Не вдалося перевірити, що ти адміністратор цього каналу") from exc
            if person.status not in {"creator", "administrator"}:
                raise ValueError("Додати можна лише канал, де ти сам адміністратор")
        username = getattr(chat, "username", None)
        return Channel(f"@{username}" if username else str(chat.id), title.strip() or chat.title or ref)
