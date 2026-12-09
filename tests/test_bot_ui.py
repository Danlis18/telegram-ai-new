from html.parser import HTMLParser

from app.bot import keyboards as kb
from app.bot import ui
from app.bot.cards import CardService
from app.bot.screens.home import HELP
from app.core.config import Settings

OWNER = 1001
TELEGRAM_TAGS = {"b", "i", "u", "s", "code", "pre", "a", "blockquote", "tg-emoji"}


class _Balance(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag not in TELEGRAM_TAGS:
            self.errors.append(f"unsupported <{tag}>")
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack.pop() != tag:
            self.errors.append(f"unbalanced </{tag}>")


def assert_telegram_html(text: str) -> None:
    parser = _Balance()
    parser.feed(text)
    assert not parser.errors and not parser.stack, (parser.errors, parser.stack, text)


def test_ui_primitives():
    block = ui.kv([("Готові", 3), ("Опубліковано", 12), ("x<y", "a&b")])
    assert block.startswith("<pre>") and "Готові        3" in block and "x&lt;y" in block
    assert ui.bar(2, 4, width=4) == "██░░"
    assert [ui.posts(n) for n in (1, 2, 5, 11, 12, 21, 22, 25, 111)] == [
        "1 пост", "2 пости", "5 постів", "11 постів", "12 постів", "21 пост", "22 пости", "25 постів", "111 постів",
    ]  # fmt: skip
    assert ui.up_to(1) == "до 1 поста" and ui.up_to(6) == "до 6 постів" and ui.up_to(11) == "до 11 постів"
    assert ui.short("a  b\nc", 10) == "a b c" and len(ui.short("x" * 50, 10)) == 10
    for text in (block, ui.title("Черга", "<5>"), ui.ok("done"), ui.err("<boom>"), ui.hint("a & b"), HELP):
        assert_telegram_html(text)


def test_card_shows_few_buttons_and_the_main_one_first():
    for status in ("ready", "scheduled", "failed"):
        rows = kb.post_actions({"id": 7, "status": status}).inline_keyboard
        assert len(rows) <= 4 and rows[0][0].callback_data == "pub:7" and rows[0][0].style == "success"
        assert sum(button.style == "success" for row in rows for button in row) == 1, "one main action"

    def more(**flags) -> dict[str, str]:
        rows = kb.post_more({"id": 7, "status": "ready", "source": "@club"}, has_edited=False, multi_target=False, **flags).inline_keyboard
        return {b.callback_data: b.text for row in rows for b in row}

    photo = more(can_meme=True)
    assert "mm:7" in photo and "мем" in photo["rg:7"] and "ph:7" not in photo, "regenerating makes a meme instead of cleaning"
    video = more(can_meme=False)
    assert "mm:7" not in video and "мем" not in video["rg:7"], "a video is never replaced by a meme"


def test_channel_picker_asks_only_for_the_right_to_post():
    channel = kb.pick_target().to_dict()["keyboard"][0][0]["request_chat"]
    for rights in (channel["bot_administrator_rights"], channel["user_administrator_rights"]):
        assert [name for name, value in rights.items() if value] == ["can_post_messages"]


def test_schedule_menu_offers_only_the_future():
    from datetime import datetime

    def actions(hour):
        rows = kb.schedule_menu(1, datetime(2026, 12, 1, hour, 0)).inline_keyboard
        return {b.callback_data for row in rows for b in row}

    assert "spd:1:19" in actions(10) and "spd:1:19" not in actions(19) and "spd:1:19" not in actions(22)


def test_local_time_parsing():
    from datetime import UTC, datetime
    from zoneinfo import ZoneInfo

    from app.bot.screens.posts import parse_local_datetime

    kyiv, now = ZoneInfo("Europe/Kyiv"), datetime(2026, 12, 1, 12, 0, tzinfo=UTC)  # 14:00 in Kyiv

    def parsed(raw):
        value = parse_local_datetime(raw, kyiv, now)
        return value and value.strftime("%Y-%m-%d %H:%M")

    assert parsed("18:30") == "2026-12-01 18:30" and parsed("13:00") == "2026-12-02 13:00"
    assert parsed("25.12 18:30") == "2026-12-25 18:30" and parsed("05.01 09:00") == "2027-01-05 09:00"
    assert parsed("25.12.2027 18:30") == "2027-12-25 18:30" and parsed(" 18:30 ") == "2026-12-01 18:30"
    assert parsed("29.02 10:00") is None and parsed("завтра") is None and parsed("25:99") is None


async def test_card_render_is_valid_html(repos):
    workspace, posts, feedback = repos
    await workspace.add_target(OWNER, "@chan", "Канал <1>")
    post_id = await posts.create(OWNER, source="src", source_message_id=1, original_text="x", status="failed")
    await posts.update(OWNER, post_id, rewritten_text="<b>Hi</b> & <blockquote>q</blockquote>", score=80, last_error="Bad <request>")
    cards = CardService(Settings(telegram_bot_token="1:x", admin_user_id=OWNER), None, posts, workspace, feedback)
    text, keyboard = await cards.render(OWNER, await posts.get(OWNER, post_id))
    assert_telegram_html(text)
    assert "Помилка" in text and "Bad &lt;request&gt;" in text and "Канал &lt;1&gt;" in text
    assert any(button.callback_data == f"pub:{post_id}" for row in keyboard.inline_keyboard for button in row)
