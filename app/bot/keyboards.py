"""Keyboards of the bot.

Callback data is short and namespaced: ``<action>:<args>``. Green marks the one main action
of a screen, red marks the actions that remove something.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from telegram import (
    ChatAdministratorRights,
    InlineKeyboardMarkup,
    KeyboardButton,
    KeyboardButtonRequestChat,
    KeyboardButtonRequestUsers,
    ReplyKeyboardMarkup,
    WebAppInfo,
)
from telegram import InlineKeyboardButton as Btn
from telegram.constants import KeyboardButtonStyle

from app.db.posts import FAILED, PUBLISHED, READY, SCHEDULED

NAV_POSTS, NAV_MENU = "📰 Пости", "🏠 Меню"
PICK_CANCEL = "✖️ Скасувати"
PICK_CHANNEL, PICK_GROUP, PICK_SOURCE, PICK_USER = 1, 2, 3, 4  # request ids of Telegram's native pickers
SCHEDULE_PRESETS = ((30, "30 хв"), (60, "1 год"), (180, "3 год"), (360, "6 год"))

Rows = list[list[Btn]]


def markup(rows: Rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([row for row in rows if row])


def button(text: str, data: str) -> Btn:
    return Btn(text, callback_data=data)


def main(text: str, data: str) -> Btn:
    return Btn(text, callback_data=data, style=KeyboardButtonStyle.SUCCESS)


def danger(text: str, data: str) -> Btn:
    return Btn(text, callback_data=data, style=KeyboardButtonStyle.DANGER)


def webapp(text: str, url: str) -> Btn:
    return Btn(text, web_app=WebAppInfo(url=url))


def back(target: str = "m", label: str = "⬅️ Назад") -> list[Btn]:
    return [Btn(label, callback_data=target)]


def toggle(on: bool, label: str) -> str:
    return f"{'✅' if on else '⬜'} {label}"


def choice(selected: bool, label: str) -> str:
    return f"{'🔘' if selected else '⚪'} {label}"


def stepper(label: str, less: str, more: str) -> list[Btn]:
    return [button("➖", less), button(label, "noop"), button("➕", more)]


# ---- keyboards under the input field -------------------------------------------------------
def navigation() -> ReplyKeyboardMarkup:
    """Always visible, so the menu never has to be searched for among the post cards."""
    return ReplyKeyboardMarkup([[NAV_POSTS, NAV_MENU]], resize_keyboard=True, is_persistent=True)


def _admin_rights() -> ChatAdministratorRights:
    """Only the right to post: the bot never edits or deletes anything in a channel."""
    granted = {"can_post_messages"}
    names = ("can_manage_chat", "can_delete_messages", "can_manage_video_chats", "can_restrict_members", "can_promote_members",
             "can_change_info", "can_invite_users", "can_post_stories", "can_edit_stories", "can_delete_stories",
             "can_post_messages", "can_edit_messages")  # fmt: skip
    return ChatAdministratorRights(is_anonymous=False, **{name: name in granted for name in names})


def pick_target() -> ReplyKeyboardMarkup:
    """Telegram shows the person's own channels and offers to make the bot an admin there."""
    rights = _admin_rights()
    channel = KeyboardButtonRequestChat(
        PICK_CHANNEL,
        chat_is_channel=True,
        user_administrator_rights=rights,
        bot_administrator_rights=rights,
        request_title=True,
        request_username=True,
    )
    group = KeyboardButtonRequestChat(PICK_GROUP, chat_is_channel=False, bot_is_member=True, request_title=True, request_username=True)
    return _picker(
        [KeyboardButton("📢 Вибрати канал", request_chat=channel, style=KeyboardButtonStyle.SUCCESS)],
        [KeyboardButton("👥 Вибрати групу", request_chat=group)],
    )


def pick_source() -> ReplyKeyboardMarkup:
    source = KeyboardButtonRequestChat(PICK_SOURCE, chat_is_channel=True, chat_has_username=True, request_title=True, request_username=True)
    return _picker([KeyboardButton("📲 Вибрати канал-джерело", request_chat=source, style=KeyboardButtonStyle.SUCCESS)])


def pick_user() -> ReplyKeyboardMarkup:
    person = KeyboardButtonRequestUsers(PICK_USER, user_is_bot=False, max_quantity=1, request_name=True)
    return _picker([KeyboardButton("👤 Вибрати людину", request_users=person, style=KeyboardButtonStyle.SUCCESS)])


def _picker(*rows: list[KeyboardButton]) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup([*rows, [KeyboardButton(PICK_CANCEL)]], resize_keyboard=True, is_persistent=True)


# ---- post card -------------------------------------------------------------------------------
def post_actions(post: dict) -> InlineKeyboardMarkup:
    """The few buttons needed most of the time; the rest is behind «Ще»."""
    pid = post["id"]
    status = post.get("status")
    if status == READY:
        return markup(
            [
                [main("🚀 Опублікувати", f"pub:{pid}")],
                [button("⏳ У чергу", f"qn:{pid}"), button("🗓 Обрати час", f"sch:{pid}")],
                [button("✏️ Змінити текст", f"ed:{pid}"), button("🛠 Ще", f"mo:{pid}")],
                [danger("🗑 Відхилити", f"rj:{pid}"), button("Наступний ➡️", f"nx:{pid}")],
            ]
        )
    if status == SCHEDULED:
        return markup(
            [
                [main("🚀 Опублікувати зараз", f"pub:{pid}")],
                [button("🗓 Змінити час", f"sch:{pid}"), button("↩️ Зняти з плану", f"uns:{pid}")],
                [button("✏️ Змінити текст", f"ed:{pid}"), button("🛠 Ще", f"mo:{pid}")],
            ]
        )
    if status == FAILED:
        return markup(
            [
                [main("🔁 Спробувати ще раз", f"pub:{pid}")],
                [button("🗓 Обрати час", f"sch:{pid}"), button("✏️ Змінити текст", f"ed:{pid}")],
                [button("🛠 Ще", f"mo:{pid}"), danger("🗑 Відхилити", f"rj:{pid}")],
            ]
        )
    return markup([[main("Наступний пост ➡️", f"nx:{pid}"), button(NAV_MENU, "mn")]])


def post_more(post: dict, *, has_photo: bool, has_edited: bool, multi_target: bool) -> InlineKeyboardMarkup:
    pid = post["id"]
    photo_row = []
    if has_photo and not str(post.get("source") or "").startswith("web:"):  # web pictures are generated, nothing to clean
        photo_row.append(button("🪄 Прибрати водяний знак", f"ph:{pid}"))
    if has_edited:
        photo_row.append(button("↩️ Оригінал фото", f"pr:{pid}"))
    return markup(
        [
            [button("🔄 Переписати наново", f"rg:{pid}"), button("📄 Текст джерела", f"or:{pid}")],
            photo_row,
            [button("🔀 Інший канал", f"tg:{pid}")] if multi_target else [],
            [danger("🗑 Відхилити", f"rj:{pid}")] if post.get("status") == SCHEDULED else [],
            back(f"card:{pid}"),
        ]
    )


def offer_actions(post_id: int) -> InlineKeyboardMarkup:
    """A raw news, before any AI: take it, or tell why not."""
    return markup(
        [
            [main("✅ Беру — переписати", f"cpa:{post_id}")],
            [button("⏭ Інша новина", f"cpn:{post_id}"), danger("🗑 Не те…", f"cpr:{post_id}")],
        ]
    )


def offer_reasons(post_id: int) -> InlineKeyboardMarkup:
    return markup(
        [
            [button("⌛ Неактуальна", f"cprr:{post_id}:stale"), button("👎 Нецікава", f"cprr:{post_id}:weak")],
            [button("♻️ Вже було", f"cprr:{post_id}:duplicate"), button("🎯 Не та тема", f"cprr:{post_id}:topic")],
            [button("⚠️ Ненадійне джерело", f"cprr:{post_id}:bad_source"), button("✏️ Своя причина", f"cprc:{post_id}")],
            back(f"card:{post_id}"),
        ]
    )


def autopilot_offer() -> InlineKeyboardMarkup:
    return markup([[main("🤖 Увімкнути автопілот", "auto:on")], [button("🎓 Ще повчуся", "del")]])


def confirm_publish(post_id: int, target_title: str) -> InlineKeyboardMarkup:
    return markup([[main(f"🚀 Так, у «{target_title[:28]}»", f"pubok:{post_id}")], back(f"card:{post_id}", "⬅️ Ні, ще не публікувати")])


def schedule_menu(post_id: int, local_now: datetime) -> InlineKeyboardMarkup:
    presets = [button(f"+{label}", f"sp:{post_id}:{minutes}") for minutes, label in SCHEDULE_PRESETS]
    fixed = []
    if local_now + timedelta(minutes=1) < local_now.replace(hour=19, minute=0, second=0, microsecond=0):
        fixed.append(button("🌆 Сьогодні 19:00", f"spd:{post_id}:19"))
    fixed.append(button("🌅 Завтра 09:00", f"spt:{post_id}:9"))
    return markup([presets, fixed, [button("✏️ Свій час", f"sm:{post_id}")], back(f"card:{post_id}")])


def reject_menu(post_id: int) -> InlineKeyboardMarkup:
    return markup(
        [
            [button("⌛ Неактуальна", f"rjr:{post_id}:stale"), button("👎 Слабка", f"rjr:{post_id}:weak")],
            [button("♻️ Вже було", f"rjr:{post_id}:duplicate"), button("🎯 Не та тема", f"rjr:{post_id}:topic")],
            [button("⚠️ Ненадійне джерело", f"rjr:{post_id}:bad_source"), button("✏️ Своя причина", f"rjc:{post_id}")],
            [button("⏭ Пропустити без причини", f"rjr:{post_id}:skip")],
            back(f"card:{post_id}"),
        ]
    )


def target_picker(post_id: int, targets: list[dict], current_id: int | None) -> InlineKeyboardMarkup:
    rows = [
        [button(choice(int(t["id"]) == int(current_id or 0), (t.get("title") or t["channel_ref"])[:40]), f"tgs:{post_id}:{t['id']}")]
        for t in targets
    ]
    return markup([*rows, back(f"card:{post_id}")])


STATUS_ICONS = {"proposed": "🧪", "candidate": "📥", "declined": "⏭", READY: "🟢", SCHEDULED: "🗓", FAILED: "⚠️", PUBLISHED: "✅", "publishing": "⏳", "skipped": "⏭", "rejected": "🗑",
                "ai_error": "⚠️", "raw": "✂️", "advertising": "💰", "duplicate": "♻️", "received": "⏳"}  # fmt: skip
STATUS_LABELS = {"proposed": "Пропозиція", "candidate": "Зібрано", "declined": "Не взято", READY: "Готовий", SCHEDULED: "У плані", FAILED: "Помилка", PUBLISHED: "Опубліковано", "publishing": "Публікується",
                 "skipped": "Пропущено", "rejected": "Відхилено", "ai_error": "Помилка AI", "raw": "Закороткий текст",
                 "advertising": "Реклама", "duplicate": "Повтор", "received": "Готується"}  # fmt: skip
