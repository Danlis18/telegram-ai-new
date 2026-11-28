"""Inline keyboards in a terminal style: monochrome glyphs, ``[■]`` toggles, ``./command`` labels.

Callback data is short and namespaced: ``<action>:<args>``.
"""

from __future__ import annotations

from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup, WebAppInfo

from app.db.posts import FAILED, READY, SCHEDULED
from app.db.workspace import PERIODS

SCHEDULE_PRESETS = ((30, "+30m"), (60, "+1h"), (180, "+3h"), (360, "+6h"))


def markup(rows: list[list[Btn]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([row for row in rows if row])


def back(target: str = "m", label: str = "‹ cd ..") -> list[Btn]:
    return [Btn(label, callback_data=target)]


def toggle(on: bool, label: str) -> str:
    return f"[{'■' if on else ' '}] {label}"


def main_menu(*, owner: bool, miniapp_url: str | None, counts: dict[str, int] | None = None) -> InlineKeyboardMarkup:
    counts = counts or {}
    ready = counts.get("ready", 0)
    rows = [
        [Btn(f"▸ Черга [{ready}]", callback_data="q"), Btn(f"◷ План [{counts.get('scheduled', 0)}]", callback_data="q:s")],
        [Btn("⇄ Канали", callback_data="ch"), Btn("⚙ Автоматизація", callback_data="set")],
        [Btn("◈ AI і фото", callback_data="ai"), Btn("⌁ Зовнішні джерела", callback_data="ext")],
        [Btn("⏱ Ліміти", callback_data="qt"), Btn("▤ Статистика", callback_data="st")],
        [Btn("▣ Архів", callback_data="a"), Btn("? help", callback_data="help")],
    ]
    if counts.get("failed"):
        rows.insert(1, [Btn(f"✕ Помилки публікації [{counts['failed']}]", callback_data="q:f")])
    if owner:
        rows.append([Btn("⚇ Користувачі", callback_data="us")])
    if miniapp_url:
        rows.append([Btn(">_ Відкрити Mini App", web_app=WebAppInfo(url=miniapp_url))])
    return markup(rows)


def post_actions(post: dict, *, has_photo: bool, has_edited: bool, multi_target: bool) -> InlineKeyboardMarkup:
    pid = post["id"]
    status = post.get("status")
    rows: list[list[Btn]] = []
    if status == READY:
        rows += [
            [Btn("▶ Опублікувати", callback_data=f"pub:{pid}"), Btn("⏱ У чергу", callback_data=f"qn:{pid}")],
            [Btn("◷ Запланувати", callback_data=f"sch:{pid}"), Btn("✎ Текст", callback_data=f"ed:{pid}")],
            [Btn("⟳ Інший варіант", callback_data=f"rg:{pid}"), Btn("⌕ Джерело", callback_data=f"or:{pid}")],
        ]
    elif status == SCHEDULED:
        rows += [
            [Btn("▶ Зараз", callback_data=f"pub:{pid}"), Btn("◷ Змінити час", callback_data=f"sch:{pid}")],
            [Btn("↶ Зняти з плану", callback_data=f"uns:{pid}"), Btn("✎ Текст", callback_data=f"ed:{pid}")],
        ]
    elif status == FAILED:
        rows += [
            [Btn("↻ Повторити", callback_data=f"pubok:{pid}"), Btn("◷ Запланувати", callback_data=f"sch:{pid}")],
            [Btn("✎ Текст", callback_data=f"ed:{pid}"), Btn("⌕ Джерело", callback_data=f"or:{pid}")],
        ]
    else:
        return markup([[Btn("▸ До черги", callback_data="q")]])
    if has_photo:
        photo_row = [Btn("◐ Почистити фото (AI)", callback_data=f"ph:{pid}")]
        if has_edited:
            photo_row.append(Btn("↶ Оригінал фото", callback_data=f"pr:{pid}"))
        rows.append(photo_row)
    if multi_target:
        rows.append([Btn("⇄ Змінити канал", callback_data=f"tg:{pid}")])
    rows.append([Btn("✕ Відхилити", callback_data=f"rj:{pid}")])
    return markup(rows)


def confirm_publish(post_id: int, target_title: str) -> InlineKeyboardMarkup:
    return markup(
        [
            [Btn(f"✓ run publish → {target_title[:26]}", callback_data=f"pubok:{post_id}")],
            [Btn("✕ abort", callback_data=f"card:{post_id}")],
        ]
    )


def schedule_menu(post_id: int) -> InlineKeyboardMarkup:
    presets = [Btn(label, callback_data=f"sp:{post_id}:{minutes}") for minutes, label in SCHEDULE_PRESETS]
    return markup(
        [
            presets,
            [Btn("◷ Сьогодні 19:00", callback_data=f"spd:{post_id}:19"), Btn("◷ Завтра 09:00", callback_data=f"spt:{post_id}:9")],
            [Btn("⌨ Свій час", callback_data=f"sm:{post_id}")],
            [Btn("‹ cd ..", callback_data=f"card:{post_id}")],
        ]
    )


def reject_menu(post_id: int) -> InlineKeyboardMarkup:
    return markup(
        [
            [Btn("◷ Неактуальна", callback_data=f"rjr:{post_id}:stale"), Btn("▽ Слабка", callback_data=f"rjr:{post_id}:weak")],
            [Btn("⧉ Повтор", callback_data=f"rjr:{post_id}:duplicate"), Btn("⌖ Не та тема", callback_data=f"rjr:{post_id}:topic")],
            [Btn("⚠ Слабке джерело", callback_data=f"rjr:{post_id}:bad_source"), Btn("✎ Своя причина", callback_data=f"rjc:{post_id}")],
            [Btn("» Просто пропустити", callback_data=f"rjr:{post_id}:skip")],
            [Btn("‹ cd ..", callback_data=f"card:{post_id}")],
        ]
    )


def target_picker(post_id: int, targets: list[dict], current_id: int | None) -> InlineKeyboardMarkup:
    rows = [
        [
            Btn(
                ("● " if int(t["id"]) == int(current_id or 0) else "○ ") + (t.get("title") or t["channel_ref"])[:40],
                callback_data=f"tgs:{post_id}:{t['id']}",
            )
        ]
        for t in targets
    ]
    rows.append([Btn("‹ cd ..", callback_data=f"card:{post_id}")])
    return markup(rows)


def cancel(target: str) -> InlineKeyboardMarkup:
    return markup([[Btn("✕ Скасувати (^C)", callback_data=target)]])


def automation(ws) -> InlineKeyboardMarkup:
    return markup(
        [
            [Btn(toggle(ws.publish_auto, "Автопублікація через чергу"), callback_data="tgl:publish")],
            [Btn(toggle(ws.photo_auto, "Автообробка фото"), callback_data="tgl:photo")],
            [Btn(toggle(not ws.paused, "Збір з джерел"), callback_data="tgl:paused")],
            [Btn(toggle(ws.require_media, "Лише пости з медіа"), callback_data="tgl:media")],
            back(),
        ]
    )


def quotas(overview: dict[str, dict]) -> InlineKeyboardMarkup:
    rows: list[list[Btn]] = []
    for key, item in overview.items():
        rows.append([Btn(f"── {item['label']} ──", callback_data="noop")])
        rows.append(
            [
                Btn("−", callback_data=f"qtd:{key}:-1"),
                Btn(f"posts {item['count']}/{item['quota']}", callback_data="noop"),
                Btn("+", callback_data=f"qtd:{key}:1"),
            ]
        )
        rows.append(
            [
                Btn("−15", callback_data=f"qdd:{key}:-15"),
                Btn(f"gap {item['delay_minutes']}m", callback_data="noop"),
                Btn("+15", callback_data=f"qdd:{key}:15"),
            ]
        )
    rows.append(back())
    return markup(rows)


def period_keys() -> list[str]:
    return list(PERIODS)
