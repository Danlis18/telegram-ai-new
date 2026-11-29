"""Telegram bot: commands, one callback router and explicit input states."""

from __future__ import annotations

import base64
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from telegram import BotCommand, LinkPreviewOptions, MenuButtonWebApp, Update, WebAppInfo
from telegram import InlineKeyboardButton as Btn
from telegram.constants import ChatAction
from telegram.error import BadRequest, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from app.bot import keyboards as kb
from app.bot import ui
from app.core.text import plain, plain_multiline, supported_only
from app.core.timeutil import from_db, utc_now
from app.db.feedback import REJECTION_REASONS
from app.db.posts import ARCHIVE_STATUSES, FAILED, READY, SCHEDULED
from app.db.workspace import PERIODS
from app.services import imaging
from app.services.actions import ActionError
from app.services.ai.editor import normalize_post_html
from app.services.publishing.service import PublishOutcome

log = logging.getLogger(__name__)
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
Handler = Callable[[Update, ContextTypes.DEFAULT_TYPE, int, list[str]], Awaitable[None]]

HELP = (
    f"{ui.header('man', 'auto_posting')}\n\n"
    "<pre>"
    "pipeline:\n"
    "  sources ─▸ filters ─▸ ai_editor ─▸ card ─▸ channel\n\n"
    "filters:  ліміти · реклама · гео · повтори (до AI)\n"
    "card:     ▶ зараз · ⏱ у чергу · ◷ план\n"
    "learning: ✎ правки й ✕ відхилення навчають AI"
    "</pre>\n"
    "<b>1.</b> <code>⇄ Канали</code> — додай канал публікації та джерела.\n"
    "<b>2.</b> Готові пости приходять карткою. <code>⏱ У чергу</code> ставить пост у найближчий вільний слот "
    "з урахуванням інтервалу.\n"
    "<b>3.</b> <code>⚙ Автоматизація</code> — автопублікація і автообробка фото.\n"
    "<b>4.</b> Підпис поста задається для кожного каналу окремо."
)


def _parse_local_datetime(raw: str, tz, now: datetime) -> datetime | None:
    raw = raw.strip()
    local_now = now.astimezone(tz)
    for fmt in ("%d.%m.%Y %H:%M", "%d.%m %H:%M", "%H:%M"):
        try:
            parsed = datetime.strptime(raw, fmt)
        except ValueError:
            continue
        if fmt == "%H:%M":
            candidate = local_now.replace(hour=parsed.hour, minute=parsed.minute, second=0, microsecond=0)
            if candidate <= local_now:
                candidate += timedelta(days=1)
            return candidate
        year = parsed.year if fmt == "%d.%m.%Y %H:%M" else local_now.year
        candidate = parsed.replace(year=year, tzinfo=tz)
        if fmt == "%d.%m %H:%M" and candidate < local_now - timedelta(days=1):
            candidate = candidate.replace(year=year + 1)
        return candidate
    return None


class BotApplication:
    def __init__(self, services) -> None:
        self.s = services
        self.app: Application | None = None
        self._routes: dict[str, Handler] = {
            "m": self.cb_menu,
            "q": self.cb_queue,
            "a": self.cb_archive,
            "st": self.cb_stats,
            "help": self.cb_help,
            "noop": self.cb_noop,
            "card": self.cb_card,
            "p": self.cb_open_post,
            "pub": self.cb_publish_confirm,
            "pubok": self.cb_publish,
            "qn": self.cb_enqueue,
            "sch": self.cb_schedule_menu,
            "sp": self.cb_schedule_in,
            "spt": self.cb_schedule_tomorrow,
            "spd": self.cb_schedule_today,
            "sm": self.cb_schedule_manual,
            "uns": self.cb_unschedule,
            "ed": self.cb_edit,
            "rg": self.cb_regenerate,
            "or": self.cb_original,
            "ph": self.cb_photos,
            "pr": self.cb_restore_photos,
            "tg": self.cb_target_menu,
            "tgs": self.cb_target_set,
            "rj": self.cb_reject_menu,
            "rjr": self.cb_reject,
            "rjc": self.cb_reject_custom,
            "set": self.cb_automation,
            "tgl": self.cb_toggle,
            "ai": self.cb_ai,
            "pmt": self.cb_prompt,
            "logo": self.cb_logo,
            "logox": self.cb_logo_delete,
            "tpl": self.cb_templates,
            "tplu": self.cb_template_upload,
            "tplm": self.cb_template_mode,
            "tpls": self.cb_template_select,
            "tpld": self.cb_template_delete,
            "ext": self.cb_external,
            "key": self.cb_key,
            "keyx": self.cb_key_delete,
            "qt": self.cb_quotas,
            "qtd": self.cb_quota_delta,
            "qdd": self.cb_delay_delta,
            "ch": self.cb_channels,
            "cht": self.cb_target_view,
            "chta": self.cb_target_add,
            "chtd": self.cb_target_default,
            "chsg": self.cb_target_signature,
            "chtx": self.cb_target_delete_ask,
            "chtxok": self.cb_target_delete,
            "chsa": self.cb_source_add,
            "chsr": self.cb_source_route,
            "chsrs": self.cb_source_route_set,
            "chsx": self.cb_source_delete,
            "us": self.cb_users,
            "usa": self.cb_user_add,
            "ust": self.cb_user_toggle,
        }

    # ---- lifecycle ---------------------------------------------------------------------------
    def build(self) -> Application:
        app = Application.builder().bot(self.s.bot).concurrent_updates(self.s.settings.telegram_concurrent_updates).build()
        app.add_handler(CommandHandler(["start", "menu"], self.cmd_start))
        app.add_handler(CommandHandler("app", self.cmd_app))
        app.add_handler(CommandHandler("id", self.cmd_id))
        app.add_handler(CallbackQueryHandler(self.on_callback))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.on_text))
        app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, self.on_image))
        app.add_error_handler(self.on_error)
        return app

    async def start(self) -> None:
        app = self.build()
        await app.initialize()
        await app.start()
        await app.updater.start_polling(drop_pending_updates=True, allowed_updates=["message", "callback_query"])
        self.app = app
        await self._configure_menu()
        self.s.health.mark("bot", "online", f"@{self.s.bot.username}")

    async def stop(self) -> None:
        if self.app is None:
            return
        await self.app.updater.stop()
        await self.app.stop()
        await self.app.shutdown()

    async def _configure_menu(self) -> None:
        commands = [BotCommand("start", "Головне меню"), BotCommand("id", "Мій Telegram ID")]
        url = self.s.settings.miniapp_url
        if url:
            commands.insert(1, BotCommand("app", "Відкрити Mini App"))
        await self.s.bot.set_my_commands(commands)
        if url:
            try:
                await self.s.bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Open", web_app=WebAppInfo(url=url)))
            except BadRequest:
                log.warning("Cannot set Mini App menu button (URL must be HTTPS)")

    # ---- auth & helpers -----------------------------------------------------------------------
    async def _uid(self, update: Update) -> int | None:
        user = update.effective_user
        if user and await self.s.workspace.is_authorized(user.id):
            return int(user.id)
        if update.callback_query:
            await self._answer(update, "Немає доступу", alert=True)
        elif update.effective_message:
            await update.effective_message.reply_text(
                f"{ui.header('login')}\n<pre>permission denied</pre>"
                f"<code>uid={user.id if user else '—'}</code>\n" + ui.comment("передай цей ID власнику, щоб отримати доступ"),
                parse_mode="HTML",
            )
        return None

    async def _show(self, update: Update, text: str, markup=None) -> None:
        query = update.callback_query
        if query and query.message and query.message.text is not None:
            try:
                await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup, link_preview_options=NO_PREVIEW)
                return
            except BadRequest as exc:
                if "not modified" in str(exc).lower():
                    return
        chat_id = update.effective_chat.id
        message = await self.s.bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup, link_preview_options=NO_PREVIEW)
        await self.s.feedback.track_message(chat_id, message.message_id)

    @staticmethod
    async def _answer(update: Update, text: str | None = None, *, alert: bool = False) -> None:
        query = update.callback_query
        if query is None or getattr(query, "_autoposting_answered", False):
            return
        query._autoposting_answered = True  # type: ignore[attr-defined]
        try:
            await query.answer(text[:190] if text else None, show_alert=alert)
        except BadRequest:
            pass

    def _await(self, context: ContextTypes.DEFAULT_TYPE, kind: str, **data) -> None:
        context.user_data["await"] = {"kind": kind, **data}

    async def _ask(self, update: Update, context, kind: str, prompt: str, back: str, **data) -> None:
        self._await(context, kind, back=back, **data)
        await self._show(update, prompt, kb.cancel(back))

    @staticmethod
    def _ids(args: list[str]) -> list[int]:
        return [int(a) for a in args if a.lstrip("-").isdigit()]

    # ---- entry points -------------------------------------------------------------------------------
    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = await self._uid(update)
        if uid is None:
            return
        context.user_data.pop("await", None)
        await self._show_menu(update, uid)

    async def cmd_app(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._uid(update) is None:
            return
        url = self.s.settings.miniapp_url
        if not url:
            await update.effective_message.reply_text(
                ui.err("Mini App не налаштовано: потрібен публічний HTTPS-домен (MINIAPP_PUBLIC_URL)"), parse_mode="HTML"
            )
            return
        await update.effective_message.reply_text(
            f"{ui.header('open', 'mini_app')}",
            parse_mode="HTML",
            reply_markup=kb.markup([[Btn(">_ Відкрити", web_app=WebAppInfo(url=url))]]),
        )

    async def cmd_id(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        await update.effective_message.reply_text(f"{ui.header('whoami')}\n<pre>uid={user.id}</pre>", parse_mode="HTML")

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        log.error("Bot handler failed", exc_info=context.error)

    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = await self._uid(update)
        if uid is None:
            return
        query = update.callback_query
        action, *args = (query.data or "noop").split(":")
        handler = self._routes.get(action)
        if handler is None:
            await self._answer(update, "Кнопка застаріла")
            return
        try:
            await handler(update, context, uid, args)
        except ActionError as exc:
            await self._answer(update, str(exc), alert=True)
        except Exception:
            log.exception("Callback %s failed", query.data)
            await self._answer(update, "Сталася помилка. Спробуй ще раз.", alert=True)
        else:
            await self._answer(update)

    # ---- main menu & lists ----------------------------------------------------------------------------
    async def _counts(self, uid: int) -> dict[str, int]:
        return await self.s.posts.stats(uid)

    async def _show_menu(self, update: Update, uid: int) -> None:
        counts = await self._counts(uid)
        premium = None if not self.s.premium.configured else self.s.premium.online
        text = f"{ui.header(ui.slug(self.s.settings.brand_name))} <b>control</b>\n" + ui.kv(
            [
                ("ready", counts.get("ready", 0)),
                ("scheduled", counts.get("scheduled", 0)),
                ("published", counts.get("published", 0)),
                ("errors", counts.get("failed", 0)),
                ("reader", ui.state(self.s.reader.online)),
                ("premium", ui.state(premium)),
            ]
        )
        if not await self.s.workspace.list_targets(uid):
            text += "\n" + ui.comment("почни з ⇄ Канали: додай канал публікації та джерела")
        await self._show(
            update, text, kb.main_menu(owner=self.s.settings.is_owner(uid), miniapp_url=self.s.settings.miniapp_url, counts=counts)
        )

    async def cb_menu(self, update, context, uid, args) -> None:
        context.user_data.pop("await", None)
        await self._show_menu(update, uid)

    async def cb_noop(self, update, context, uid, args) -> None:
        return

    async def cb_help(self, update, context, uid, args) -> None:
        await self._show(update, HELP, kb.markup([kb.back()]))

    async def cb_queue(self, update, context, uid, args) -> None:
        tab = args[0] if args else "r"
        statuses, path, order = {
            "s": ((SCHEDULED,), "scheduled", "scheduled_at ASC"),
            "f": ((FAILED,), "errors", "id DESC"),
        }.get(tab, ((READY,), "ready", "score DESC, id DESC"))
        rows = await self.s.posts.list(uid, statuses, limit=20, order=order)
        title = ui.header("queue", path)
        if not rows:
            await self._show(update, f"{title}\n<pre>0 items</pre>", kb.markup([kb.back()]))
            return
        buttons = []
        for row in rows:
            when = ""
            if row["status"] == SCHEDULED:
                when = (from_db(row.get("scheduled_at")) or utc_now()).astimezone(self.s.settings.tz).strftime("%d.%m %H:%M ")
            label = f"{when}{int(row.get('score') or 0)}% │ {plain(row.get('rewritten_text'))[:40]}"
            buttons.append([Btn(label, callback_data=f"p:{row['id']}")])
        buttons.append([Btn("⟳ refresh", callback_data=f"q:{tab}"), Btn("‹ cd ~", callback_data="m")])
        await self._show(
            update, f"{title}\n<pre>{len(rows)} items</pre>{ui.comment('обери пост, щоб відкрити картку')}", kb.markup(buttons)
        )

    async def cb_archive(self, update, context, uid, args) -> None:
        rows = await self.s.posts.list(uid, ARCHIVE_STATUSES, limit=15)
        codes = {
            "published": "SENT",
            "skipped": "SKIP",
            "rejected": "REJ ",
            "ai_error": "ERR ",
            "raw": "RAW ",
            "advertising": "ADS ",
            "duplicate": "DUP ",
        }
        lines = [f"[{codes.get(r['status'], '----')}] #{r['id']:<5} {int(r.get('score') or 0):>3}%  {str(r['source'])[:22]}" for r in rows]
        body = "<pre>" + ui.esc("\n".join(lines) or "empty") + "</pre>"
        await self._show(update, f"{ui.header('archive', 'tail -15')}\n{body}", kb.markup([kb.back()]))

    async def cb_stats(self, update, context, uid, args) -> None:
        stats = await self.s.posts.stats(uid)
        usage = await self.s.feedback.usage(uid)
        learned = await self.s.feedback.corrections_count(uid)
        missing = [m for m in (await self.s.workspace.get_global("missing_sources")).split(",") if m]
        text = f"{ui.header('stats')}\n" + ui.kv(
            [
                ("today_in", stats.get("today", 0)),
                ("ready", stats.get("ready", 0)),
                ("scheduled", stats.get("scheduled", 0)),
                ("published", stats.get("published", 0)),
                ("pub_errors", stats.get("failed", 0)),
                ("ai_rejected", stats.get("rejected", 0)),
                ("duplicates", stats.get("duplicate", 0)),
                ("ads_blocked", stats.get("advertising", 0)),
                ("avg_score", f"{stats.get('avg_score', 0)}%"),
                ("learned_edits", learned),
                ("ai_texts", usage.get("text_generations", 0)),
                ("ai_photos", usage.get("image_edits", 0) + usage.get("image_generations", 0)),
                ("ai_errors", usage.get("text_errors", 0) + usage.get("image_errors", 0)),
                ("sources", self.s.reader.source_status()["active"]),
            ]
        )
        if missing:
            text += "\n" + ui.comment("недоступні: " + ", ".join("@" + m for m in missing[:10]))
        await self._show(update, text, kb.markup([[Btn("⟳ refresh", callback_data="st"), Btn("‹ cd ~", callback_data="m")]]))

    # ---- post card ---------------------------------------------------------------------------------------
    async def _post_or_fail(self, uid: int, post_id: int) -> dict:
        post = await self.s.posts.get(uid, post_id)
        if not post:
            raise ActionError("Пост не знайдено")
        return post

    async def cb_open_post(self, update, context, uid, args) -> None:
        post = await self._post_or_fail(uid, self._ids(args)[0])
        await self.s.cards.send(uid, post)

    async def cb_card(self, update, context, uid, args) -> None:
        context.user_data.pop("await", None)
        await self.s.cards.refresh(uid, self._ids(args)[0])

    async def cb_publish_confirm(self, update, context, uid, args) -> None:
        post = await self._post_or_fail(uid, self._ids(args)[0])
        target = await self.s.workspace.resolve_target(uid, source=post.get("source"), target_id=post.get("target_id"))
        if not target:
            raise ActionError("Спершу додай канал публікації в «📺 Канали»")
        await self.s.cards.show_markup(uid, post["id"], kb.confirm_publish(post["id"], target.get("title") or target["channel_ref"]))

    async def cb_publish(self, update, context, uid, args) -> None:
        post_id = self._ids(args)[0]
        await self._answer(update, "> publishing…")
        outcome = await self.s.actions.publish(uid, post_id)
        await self._report_publish(update, outcome)

    async def _report_publish(self, update: Update, outcome: PublishOutcome) -> None:
        if outcome.ok:
            text = "[ OK ] вже опубліковано" if outcome.already else f"[ OK ] → {outcome.target}"
        elif outcome.retry_at:
            text = "[WAIT] Telegram недоступний — повторю автоматично"
        else:
            text = f"[ERR!] {outcome.error[:180]}"
        await self._answer(update, text, alert=not outcome.ok)

    async def cb_enqueue(self, update, context, uid, args) -> None:
        result = await self.s.actions.enqueue(uid, self._ids(args)[0])
        if isinstance(result, datetime):
            await self._answer(update, f"[QUEUE] слот {result.astimezone(self.s.settings.tz):%d.%m %H:%M}")
        else:
            await self._report_publish(update, result)

    async def cb_schedule_menu(self, update, context, uid, args) -> None:
        post = await self._post_or_fail(uid, self._ids(args)[0])
        await self.s.cards.show_markup(uid, post["id"], kb.schedule_menu(post["id"]))

    async def _schedule(self, update, uid: int, post_id: int, when: datetime) -> None:
        result = await self.s.actions.schedule(uid, post_id, when)
        await self._answer(update, f"[PLAN] {result.astimezone(self.s.settings.tz):%d.%m %H:%M}")

    async def cb_schedule_in(self, update, context, uid, args) -> None:
        post_id, minutes = self._ids(args)[:2]
        await self._schedule(update, uid, post_id, utc_now() + timedelta(minutes=minutes))

    async def cb_schedule_tomorrow(self, update, context, uid, args) -> None:
        post_id, hour = self._ids(args)[:2]
        local = utc_now().astimezone(self.s.settings.tz) + timedelta(days=1)
        await self._schedule(update, uid, post_id, local.replace(hour=hour, minute=0, second=0, microsecond=0))

    async def cb_schedule_today(self, update, context, uid, args) -> None:
        post_id, hour = self._ids(args)[:2]
        local = utc_now().astimezone(self.s.settings.tz).replace(hour=hour, minute=0, second=0, microsecond=0)
        await self._schedule(update, uid, post_id, local)

    async def cb_schedule_manual(self, update, context, uid, args) -> None:
        post_id = self._ids(args)[0]
        self._await(context, "schedule", post_id=post_id)
        await self.s.cards.notify(
            uid,
            f"{ui.header('schedule', f'post_{post_id}')}\n<code>18:30 · 25.12 18:30 · 25.12.2026 18:30</code>\n"
            + ui.comment(f"часовий пояс {self.s.settings.tz.key}"),
            kb.cancel(f"card:{post_id}"),
        )

    async def cb_unschedule(self, update, context, uid, args) -> None:
        await self.s.actions.unschedule(uid, self._ids(args)[0])

    async def cb_edit(self, update, context, uid, args) -> None:
        post = await self._post_or_fail(uid, self._ids(args)[0])
        self._await(context, "edit_text", post_id=post["id"])
        await self.s.cards.notify(
            uid,
            f"{ui.header('vim', f'post_{post["id"]}.html')}\n"
            + ui.comment("скопіюй текст нижче, виправ і надішли наступним повідомленням; форматування і Premium emoji зберігаються"),
            kb.cancel(f"card:{post['id']}"),
        )
        await self.s.cards.notify(uid, normalize_post_html(post.get("rewritten_text") or "—"))

    async def cb_regenerate(self, update, context, uid, args) -> None:
        await self._answer(update, "> ai rewrite…")
        await self.s.bot.send_chat_action(uid, ChatAction.TYPING)
        await self.s.actions.regenerate(uid, self._ids(args)[0])

    async def cb_original(self, update, context, uid, args) -> None:
        post = await self._post_or_fail(uid, self._ids(args)[0])
        source = ui.esc(plain_multiline(post.get("original_text") or "—")[:3500])
        await self.s.cards.notify(uid, f"{ui.header('cat', f'source_{post["id"]}.txt')} <code>{ui.esc(post['source'])}</code>\n\n{source}")

    async def cb_photos(self, update, context, uid, args) -> None:
        post_id = self._ids(args)[0]
        await self._answer(update, "◐ Обробляю фото, це займе до хвилини…")
        progress = await self.s.cards.notify(uid, f"{ui.header('ai', 'clean_photos')}\n<code>{ui.bar(0, 1)} init…</code>")

        async def report(index: int, total: int) -> None:
            await self.s.bot.send_chat_action(uid, ChatAction.UPLOAD_PHOTO)
            if progress:
                try:
                    await progress.edit_text(
                        f"{ui.header('ai', 'clean_photos')}\n<code>{ui.bar(index - 1, total)} post#{post_id}</code>", parse_mode="HTML"
                    )
                except BadRequest:
                    pass

        result = await self.s.actions.clean_photos(uid, post_id, report)
        summary = f"{ui.header('ai', 'clean_photos')}\n<code>{ui.bar(result.edited, result.total)} done</code>"
        if result.failures:
            summary += "\n<pre>" + ui.esc("\n".join(result.failures[:4])) + "</pre>" + ui.comment("для них залишено оригінал")
        if progress:
            try:
                await progress.edit_text(summary, parse_mode="HTML")
            except BadRequest:
                pass

    async def cb_restore_photos(self, update, context, uid, args) -> None:
        await self.s.actions.restore_photos(uid, self._ids(args)[0])

    async def cb_target_menu(self, update, context, uid, args) -> None:
        post = await self._post_or_fail(uid, self._ids(args)[0])
        targets = await self.s.workspace.list_targets(uid)
        current = await self.s.workspace.resolve_target(uid, source=post.get("source"), target_id=post.get("target_id"))
        await self.s.cards.show_markup(uid, post["id"], kb.target_picker(post["id"], targets, (current or {}).get("id")))

    async def cb_target_set(self, update, context, uid, args) -> None:
        post_id, target_id = self._ids(args)[:2]
        await self.s.actions.set_target(uid, post_id, target_id)

    async def cb_reject_menu(self, update, context, uid, args) -> None:
        post_id = self._ids(args)[0]
        await self.s.cards.show_markup(uid, post_id, kb.reject_menu(post_id))

    async def cb_reject(self, update, context, uid, args) -> None:
        post_id, code = int(args[0]), args[1] if len(args) > 1 else "skip"
        await self.s.actions.reject(uid, post_id, code)
        await self._answer(update, "[SKIP] пропущено" if code == "skip" else "[REJ] AI врахує це і пошукає заміну")

    async def cb_reject_custom(self, update, context, uid, args) -> None:
        post_id = self._ids(args)[0]
        self._await(context, "reject", post_id=post_id)
        await self.s.cards.notify(
            uid,
            f"{ui.header('reject', f'post_{post_id}')}\n{ui.comment('напиши причину — AI врахує її для наступних новин')}",
            kb.cancel(f"card:{post_id}"),
        )

    # ---- automation & AI settings ----------------------------------------------------------------------------
    async def cb_automation(self, update, context, uid, args) -> None:
        ws = await self.s.workspace.settings(uid)
        target = await self.s.workspace.default_target(uid)
        text = f"{ui.header('config', 'automation')}\n" + ui.kv(
            [
                ("publish", "auto → queue" if ws.publish_auto else "manual"),
                ("photo_edit", "auto" if ws.photo_auto else "manual"),
                ("collector", "paused" if ws.paused else "running"),
                ("text_only", "skip" if ws.require_media else "accept"),
                ("channel", (target or {}).get("title") or (target or {}).get("channel_ref") or "—"),
                ("ai_threshold", f"{self.s.settings.min_publish_score}%"),
                ("timezone", self.s.settings.tz.key),
            ]
        )
        await self._show(update, text, kb.automation(ws))

    async def cb_toggle(self, update, context, uid, args) -> None:
        ws = await self.s.workspace.settings(uid)
        key = args[0] if args else ""
        if key == "publish":
            await self.s.workspace.set_setting(uid, "publish_mode", "manual" if ws.publish_auto else "auto")
        elif key == "photo":
            await self.s.workspace.set_setting(uid, "photo_edit_mode", "manual" if ws.photo_auto else "auto")
        elif key == "paused":
            await self.s.workspace.set_setting(uid, "processing_paused", not ws.paused)
        elif key == "media":
            await self.s.workspace.set_setting(uid, "require_media", not ws.require_media)
        await self.cb_automation(update, context, uid, args)

    async def cb_ai(self, update, context, uid, args) -> None:
        ws = await self.s.workspace.settings(uid)

        def short(value: str) -> str:
            value = " ".join(value.split())
            return (value[:34] + "…" if len(value) > 34 else value) if value else "default"

        text = f"{ui.header('config', 'ai')}\n" + ui.kv(
            [
                ("topic", short(ws.channel_topic)),
                ("text_rules", short(ws.text_prompt)),
                ("emoji_rules", short(ws.emoji_prompt)),
                ("photo_rules", short(ws.image_prompt)),
                ("logo", "set" if ws.brand_logo_b64 else "none"),
                ("template", "on" if ws.template_enabled else "off"),
            ]
        )
        rows = [
            [Btn("⌖ Тематика", callback_data="pmt:topic"), Btn("✎ Текст", callback_data="pmt:text")],
            [Btn("☺ Emoji", callback_data="pmt:emoji"), Btn("◐ Фото", callback_data="pmt:image")],
            [Btn("◆ Логотип", callback_data="logo")] + ([Btn("rm лого", callback_data="logox")] if ws.brand_logo_b64 else []),
            [Btn("▦ Шаблони", callback_data="tpl")],
            kb.back(),
        ]
        await self._show(update, text, kb.markup(rows))

    async def cb_prompt(self, update, context, uid, args) -> None:
        kind = args[0] if args else "text"
        labels = {
            "topic": "тематику каналу (напр. «спорт: футбол, теніс, бокс»)",
            "text": "додаткові правила для тексту",
            "emoji": "правила для emoji",
            "image": "правила для обробки фото",
        }
        await self._ask(
            update,
            context,
            "prompt",
            f"{ui.header('config', f'ai/{kind}')}\n{ui.comment('надішли ' + labels.get(kind, 'текст'))}\n<code>-</code> — скинути до стандарту",
            "ai",
            key=kind,
        )

    async def cb_logo(self, update, context, uid, args) -> None:
        await self._ask(update, context, "logo", f"{ui.header('upload', 'logo')}\n{ui.comment('надішли PNG з прозорістю файлом')}", "ai")

    async def cb_logo_delete(self, update, context, uid, args) -> None:
        await self.s.workspace.set_setting(uid, "brand_logo_b64", "")
        await self.cb_ai(update, context, uid, args)

    async def cb_templates(self, update, context, uid, args) -> None:
        ws = await self.s.workspace.settings(uid)
        rows = [[Btn(kb.toggle(ws.template_enabled, "Накладка шаблону"), callback_data="tplm")]]
        for item in await self.s.feedback.templates(uid):
            mark = "● " if item["id"] == ws.selected_template_id else "○ "
            rows.append(
                [
                    Btn(f"{mark}#{item['id']} {item['name'][:30]}", callback_data=f"tpls:{item['id']}"),
                    Btn("rm", callback_data=f"tpld:{item['id']}"),
                ]
            )
        rows += [[Btn("+ Додати PNG-шаблон", callback_data="tplu")], kb.back("ai")]
        await self._show(
            update,
            f"{ui.header('config', 'ai/templates')}\n{ui.comment('PNG з прозорістю накладається на оброблене фото')}",
            kb.markup(rows),
        )

    async def cb_template_upload(self, update, context, uid, args) -> None:
        await self._ask(
            update, context, "template", f"{ui.header('upload', 'template')}\n{ui.comment('надішли PNG файлом, без стиснення')}", "tpl"
        )

    async def cb_template_mode(self, update, context, uid, args) -> None:
        ws = await self.s.workspace.settings(uid)
        await self.s.workspace.set_setting(uid, "template_mode", "off" if ws.template_enabled else "on")
        await self.cb_templates(update, context, uid, args)

    async def cb_template_select(self, update, context, uid, args) -> None:
        await self.s.workspace.set_setting(uid, "selected_template_id", str(self._ids(args)[0]))
        await self.cb_templates(update, context, uid, args)

    async def cb_template_delete(self, update, context, uid, args) -> None:
        template_id = self._ids(args)[0]
        await self.s.feedback.delete_template(uid, template_id)
        if (await self.s.workspace.settings(uid)).selected_template_id == template_id:
            await self.s.workspace.set_setting(uid, "selected_template_id", "")
        await self.cb_templates(update, context, uid, args)

    # ---- external sources & API key ------------------------------------------------------------------------
    async def cb_external(self, update, context, uid, args) -> None:
        ws = await self.s.workspace.settings(uid)
        if args:
            action = args[0]
            delta = int(args[1]) if len(args) > 1 and args[1].lstrip("-").isdigit() else 0
            if action == "web":
                await self.s.workspace.set_setting(uid, "web_sources_enabled", not ws.web_enabled)
            elif action == "fx":
                await self.s.workspace.set_setting(uid, "daily_fixtures_enabled", not ws.fixtures_enabled)
            elif action == "sc":
                await self.s.workspace.set_setting(uid, "web_min_score", ws.web_min_score + delta)
            elif action == "dl":
                await self.s.workspace.set_setting(uid, "web_max_per_day", ws.web_max_per_day + delta)
            ws = await self.s.workspace.settings(uid)
        key = await self.s.ai.key_status(uid)
        openai = f"own {key['masked']}" if key["custom"] else ("shared" if key["shared_available"] else "missing")
        text = f"{ui.header('config', 'external')}\n" + ui.kv(
            [
                ("rss_news", "on" if ws.web_enabled else "off"),
                ("web_rank", f">= {ws.web_min_score}"),
                ("web_daily", f"<= {ws.web_max_per_day}"),
                ("fixtures", "on" if ws.fixtures_enabled else "off"),
                ("openai_key", openai),
            ]
        )
        rows = [
            [
                Btn(kb.toggle(ws.web_enabled, "RSS-новини"), callback_data="ext:web"),
                Btn(kb.toggle(ws.fixtures_enabled, "Топ-матчі"), callback_data="ext:fx"),
            ],
            [Btn("− rank", callback_data="ext:sc:-5"), Btn("+ rank", callback_data="ext:sc:5")],
            [Btn("− daily", callback_data="ext:dl:-1"), Btn("+ daily", callback_data="ext:dl:1")],
            [Btn("⚿ Власний OpenAI ключ", callback_data="key")] + ([Btn("rm ключ", callback_data="keyx")] if key["custom"] else []),
            kb.back(),
        ]
        await self._show(update, text, kb.markup(rows))

    async def cb_key(self, update, context, uid, args) -> None:
        await self._ask(
            update,
            context,
            "api_key",
            f"{ui.header('auth', 'openai')}\n{ui.comment('надішли ключ sk-… — повідомлення з ключем одразу видалиться')}",
            "ext",
        )

    async def cb_key_delete(self, update, context, uid, args) -> None:
        await self.s.ai.delete_workspace_key(uid)
        await self.cb_external(update, context, uid, [])

    # ---- quotas ---------------------------------------------------------------------------------------------
    async def cb_quotas(self, update, context, uid, args) -> None:
        ws = await self.s.workspace.settings(uid)
        overview = await self.s.quotas.overview(uid, ws)
        await self._show(
            update,
            f"{ui.header('config', 'limits')}\n{ui.comment('posts — скільки готових постів за період; gap — інтервал між ними, він же крок черги')}",
            kb.quotas(overview),
        )

    async def cb_quota_delta(self, update, context, uid, args) -> None:
        period, delta = args[0], int(args[1])
        if period in PERIODS:
            ws = await self.s.workspace.settings(uid)
            await self.s.workspace.set_setting(uid, f"quota_{period}", ws.quotas[period] + delta)
        await self.cb_quotas(update, context, uid, args)

    async def cb_delay_delta(self, update, context, uid, args) -> None:
        period, delta = args[0], int(args[1])
        if period in PERIODS:
            ws = await self.s.workspace.settings(uid)
            await self.s.workspace.set_setting(uid, f"quota_delay_{period}", ws.delays[period] + delta)
        await self.cb_quotas(update, context, uid, args)

    # ---- channels -----------------------------------------------------------------------------------------------
    async def cb_channels(self, update, context, uid, args) -> None:
        targets = await self.s.workspace.list_targets(uid)
        sources = await self.s.workspace.list_sources(uid)
        by_id = {t["id"]: t for t in targets}
        rows = [[Btn("── targets ──", callback_data="noop")]]
        for t in targets:
            mark = "● " if t["is_default"] else "○ "
            rows.append(
                [Btn(f"{mark}{(t.get('title') or t['channel_ref'])[:30]} [{t['source_count']} src]", callback_data=f"cht:{t['id']}")]
            )
        rows.append([Btn("+ Канал публікації", callback_data="chta")])
        rows.append([Btn("── sources ──", callback_data="noop")])
        for src in sources:
            target = by_id.get(src.get("target_id"))
            label = (target.get("title") or target["channel_ref"])[:18] if target else "—"
            rows.append(
                [Btn(f"@{src['username']} → {label}", callback_data=f"chsr:{src['id']}"), Btn("rm", callback_data=f"chsx:{src['id']}")]
            )
        if targets:
            rows.append([Btn("+ Джерела", callback_data=f"chsa:{targets[0]['id']}")])
        rows.append(kb.back())
        missing = [m for m in (await self.s.workspace.get_global("missing_sources")).split(",") if m]
        own_missing = [s["username"] for s in sources if s["username"] in missing]
        text = f"{ui.header('channels')}\n" + ui.kv(
            [("targets", len(targets)), ("sources", len(sources)), ("unreachable", len(own_missing))]
        )
        text += ui.comment("● — основний канал; джерело публікується в канал, до якого прив’язане")
        if own_missing:
            text += "\n" + ui.err("reader не бачить: " + ", ".join("@" + m for m in own_missing))
        await self._show(update, text, kb.markup(rows))

    async def cb_target_view(self, update, context, uid, args) -> None:
        target = await self.s.workspace.get_target(uid, self._ids(args)[0])
        if not target:
            raise ActionError("Канал не знайдено")
        sources = [s for s in await self.s.workspace.list_sources(uid) if s.get("target_id") == target["id"]]
        signature = target.get("signature_html") or "<i>— без підпису</i>"
        text = (
            f"{ui.header('channels', ui.slug(target.get('title') or target['channel_ref']))}\n"
            + ui.kv(
                [
                    ("ref", target["channel_ref"]),
                    ("default", "yes" if target["is_default"] else "no"),
                    ("sources", ", ".join("@" + s["username"] for s in sources) or "—"),
                ]
            )
            + f"<b>signature:</b>\n{signature}\n\n"
            + ui.comment("бот і Premium-акаунт мають бути адмінами каналу з правом публікації")
        )
        rows = [
            [Btn("+ Джерела сюди", callback_data=f"chsa:{target['id']}"), Btn("✎ Підпис", callback_data=f"chsg:{target['id']}")],
            [] if target["is_default"] else [Btn("● Зробити основним", callback_data=f"chtd:{target['id']}")],
            [Btn("rm канал", callback_data=f"chtx:{target['id']}")],
            kb.back("ch"),
        ]
        await self._show(update, text, kb.markup(rows))

    async def cb_target_add(self, update, context, uid, args) -> None:
        await self._ask(
            update,
            context,
            "target_add",
            f"{ui.header('channels', 'add')}\n<code>@username [назва]</code> або <code>-100… [назва]</code>\n"
            + ui.comment("спершу додай бота (і Premium-акаунт) адміном каналу"),
            "ch",
        )

    async def cb_target_default(self, update, context, uid, args) -> None:
        await self.s.workspace.set_default_target(uid, self._ids(args)[0])
        await self.cb_target_view(update, context, uid, args)

    async def cb_target_signature(self, update, context, uid, args) -> None:
        target_id = self._ids(args)[0]
        await self._ask(
            update,
            context,
            "signature",
            f"{ui.header('channels', 'signature')}\n"
            + ui.comment("надішли підпис для кінця кожного поста: можна посилання і Premium emoji")
            + "\n<code>-</code> — без підпису",
            f"cht:{target_id}",
            target_id=target_id,
        )

    async def cb_target_delete_ask(self, update, context, uid, args) -> None:
        target_id = self._ids(args)[0]
        await self._show(
            update,
            f"{ui.header('rm', 'channel')}\n<pre>are you sure? [y/N]</pre>" + ui.comment("джерела перейдуть на основний канал"),
            kb.markup(
                [
                    [Btn("y — видалити", callback_data=f"chtxok:{target_id}")],
                    kb.back(f"cht:{target_id}", "N — скасувати"),
                ]
            ),
        )

    async def cb_target_delete(self, update, context, uid, args) -> None:
        await self.s.workspace.delete_target(uid, self._ids(args)[0])
        await self.cb_channels(update, context, uid, [])

    async def cb_source_add(self, update, context, uid, args) -> None:
        target_id = self._ids(args)[0]
        await self._ask(
            update,
            context,
            "source_add",
            f"{ui.header('sources', 'add')}\n<code>@channel1 @channel2 t.me/channel3</code>\n"
            + ui.comment("публічні канали, можна кілька через пробіл"),
            "ch",
            target_id=target_id,
        )

    async def cb_source_route(self, update, context, uid, args) -> None:
        source_id = self._ids(args)[0]
        targets = await self.s.workspace.list_targets(uid)
        rows = [[Btn(f"→ {(t.get('title') or t['channel_ref'])[:36]}", callback_data=f"chsrs:{source_id}:{t['id']}")] for t in targets]
        rows.append(kb.back("ch"))
        await self._show(
            update, f"{ui.header('sources', 'route')}\n{ui.comment('куди публікувати новини з цього джерела?')}", kb.markup(rows)
        )

    async def cb_source_route_set(self, update, context, uid, args) -> None:
        source_id, target_id = self._ids(args)[:2]
        await self.s.workspace.route_source(uid, source_id, target_id)
        await self.cb_channels(update, context, uid, [])

    async def cb_source_delete(self, update, context, uid, args) -> None:
        await self.s.workspace.delete_source(uid, self._ids(args)[0])
        self.s.sources_changed()
        await self.cb_channels(update, context, uid, [])

    # ---- users (owner) ----------------------------------------------------------------------------------------------
    def _owner_only(self, uid: int) -> None:
        if not self.s.settings.is_owner(uid):
            raise ActionError("Лише для власника")

    async def cb_users(self, update, context, uid, args) -> None:
        self._owner_only(uid)
        rows = []
        for user in await self.s.workspace.list_users():
            role = "root" if user["role"] == "owner" else ("user" if user["is_active"] else "off ")
            label = f"[{role}] {user.get('display_name') or user['telegram_user_id']} · {user['telegram_user_id']}"
            rows.append([Btn(label, callback_data=f"ust:{user['telegram_user_id']}" if user["role"] != "owner" else "noop")])
        rows += [[Btn("+ useradd", callback_data="usa")], kb.back()]
        await self._show(
            update,
            f"{ui.header('users')}\n"
            + ui.comment("у кожного власні канали, джерела, налаштування й ліміти; натисни, щоб увімкнути/вимкнути"),
            kb.markup(rows),
        )

    async def cb_user_add(self, update, context, uid, args) -> None:
        self._owner_only(uid)
        await self._ask(
            update,
            context,
            "user_add",
            f"{ui.header('useradd')}\n<code>123456789 Олена</code>\n" + ui.comment("ID користувач дізнається командою /id у цьому боті"),
            "us",
        )

    async def cb_user_toggle(self, update, context, uid, args) -> None:
        self._owner_only(uid)
        target = self._ids(args)[0]
        user = await self.s.workspace.get_user(target)
        if user:
            await self.s.workspace.set_user_active(target, not user["is_active"])
            self.s.sources_changed()
        await self.cb_users(update, context, uid, [])

    # ---- text & image input -------------------------------------------------------------------------------------------
    @staticmethod
    async def _reply(message, text: str, markup=None) -> None:
        await message.reply_text(text, parse_mode="HTML", reply_markup=markup, link_preview_options=NO_PREVIEW)

    async def on_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        state = context.user_data.get("await")
        if not state:
            return
        uid = await self._uid(update)
        if uid is None:
            return
        message = update.effective_message
        text = (message.text or "").strip()
        kind = state["kind"]
        try:
            if kind == "edit_text":
                await self.s.actions.edit_text(uid, state["post_id"], supported_only(message.text_html))
                await self._reply(message, ui.ok("текст оновлено в картці") + "\n" + ui.comment("правка збережена як приклад стилю для AI"))
            elif kind == "schedule":
                when = _parse_local_datetime(text, self.s.settings.tz, utc_now())
                if when is None:
                    await self._reply(message, ui.err("не розпізнав час") + "\n<code>18:30 · 25.12 18:30 · 25.12.2026 18:30</code>")
                    return
                result = await self.s.actions.schedule(uid, state["post_id"], when)
                await self._reply(message, ui.ok(f"scheduled → {result.astimezone(self.s.settings.tz):%d.%m %H:%M}"))
            elif kind == "reject":
                await self.s.actions.reject(uid, state["post_id"], "custom", text)
                await self._reply(message, ui.ok("відхилено, AI врахує причину"))
            elif kind == "prompt":
                key = {
                    "topic": "channel_topic",
                    "text": "text_prompt_custom",
                    "emoji": "emoji_prompt_custom",
                    "image": "image_prompt_custom",
                }[state["key"]]
                await self.s.workspace.set_setting(uid, key, "" if text == "-" or text.upper() == "RESET" else text)
                await self._reply(message, ui.ok("збережено"), kb.markup([kb.back("ai", "‹ config/ai")]))
            elif kind == "api_key":
                # One attempt per prompt: otherwise the next ordinary message would be deleted too.
                context.user_data.pop("await", None)
                try:
                    await message.delete()
                except TelegramError:
                    await self.s.cards.notify(uid, ui.err("не вдалося видалити повідомлення з ключем — видали його сам"))
                await self.s.ai.set_workspace_key(uid, text)
                await self.s.cards.notify(
                    uid, ui.ok("ключ перевірено і збережено (зашифровано)"), kb.markup([kb.back("ext", "‹ config/external")])
                )
            elif kind == "target_add":
                ref, _, title = text.partition(" ")
                channel = await self.s.channel_access.verify(uid, ref, title)
                await self.s.workspace.add_target(uid, channel.ref, channel.title)
                await self._reply(message, ui.ok("канал додано"), kb.markup([kb.back("ch", "‹ channels")]))
            elif kind == "signature":
                await self.s.workspace.update_target(uid, state["target_id"], signature_html="" if text == "-" else message.text_html)
                await self._reply(message, ui.ok("підпис збережено"), kb.markup([kb.back(f"cht:{state['target_id']}", "‹ channel")]))
            elif kind == "source_add":
                added, errors = [], []
                for item in re.split(r"[\s,]+", text):
                    if not item:
                        continue
                    try:
                        added.append(await self.s.workspace.add_source(uid, item, state.get("target_id")))
                    except ValueError as exc:
                        errors.append(f"{item}: {exc}")
                if added:
                    self.s.sources_changed()
                reply = ui.ok("added " + ", ".join("@" + a for a in added)) if added else ui.err("нічого не додано")
                if errors:
                    reply += "\n<pre>" + ui.esc("\n".join(errors[:5])) + "</pre>"
                await self._reply(message, reply, kb.markup([kb.back("ch", "‹ channels")]))
            elif kind == "user_add":
                self._owner_only(uid)
                raw_id, _, name = text.partition(" ")
                if not raw_id.isdigit():
                    await self._reply(message, ui.err("потрібен числовий Telegram ID"))
                    return
                await self.s.workspace.add_user(int(raw_id), name)
                await self._reply(message, ui.ok("користувача додано"), kb.markup([kb.back("us", "‹ users")]))
            else:
                return
        except (ActionError, ValueError, KeyError) as exc:
            await self._reply(message, ui.err(str(exc)))
            return
        context.user_data.pop("await", None)

    async def on_image(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        state = context.user_data.get("await")
        if not state or state["kind"] not in {"logo", "template"}:
            return
        uid = await self._uid(update)
        if uid is None:
            return
        message = update.effective_message
        tg_file = message.document or (message.photo[-1] if message.photo else None)
        if tg_file is None:
            return
        if tg_file.file_size and tg_file.file_size > 8 * 1024 * 1024:
            await self._reply(message, ui.err("файл завеликий (макс. 8 МБ)"))
            return
        data = bytes(await (await tg_file.get_file()).download_as_bytearray())
        try:
            width, height = await imaging.validate(data)
            if state["kind"] == "logo" and min(width, height) < 64:
                raise imaging.ImageError("логотип замалий (мінімум 64×64)")
            if state["kind"] == "template" and not await imaging.has_transparency(data):
                raise imaging.ImageError("у шаблоні немає прозорої області: він повністю закрив би фото")
        except imaging.ImageError as exc:
            await self._reply(message, ui.err(str(exc)))
            return
        if state["kind"] == "logo":
            await self.s.workspace.set_setting(uid, "brand_logo_b64", base64.b64encode(data).decode("ascii"))
            await self._reply(message, ui.ok("логотип збережено"), kb.markup([kb.back("ai", "‹ config/ai")]))
        else:
            template_id = await self.s.feedback.add_template(
                uid, message.caption or getattr(tg_file, "file_name", None) or "Template", data
            )
            await self.s.workspace.set_setting(uid, "selected_template_id", str(template_id))
            await self._reply(message, ui.ok("шаблон додано і вибрано"), kb.markup([kb.back("tpl", "‹ templates")]))
        context.user_data.pop("await", None)


__all__ = ["REJECTION_REASONS", "BotApplication"]
