from html.parser import HTMLParser

from app.bot import keyboards as kb
from app.bot import ui
from app.bot.application import HELP
from app.bot.cards import CardService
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
    block = ui.kv([("ready", 3), ("reader", ui.state(True)), ("x<y", "a&b")])
    assert block.startswith("<pre>") and "ready  ▸ 3" in block and "x&lt;y" in block
    assert ui.bar(2, 4, width=4) == "[██░░] 2/4"
    assert ui.state(None) == "○ off"
    for text in (block, ui.header("queue", "ready"), ui.tag("ready"), ui.ok("done"), ui.err("<boom>"), ui.comment("hi"), HELP):
        assert_telegram_html(text)


def test_keyboard_labels_are_terminal_style():
    menu = kb.main_menu(owner=True, miniapp_url=None, counts={"ready": 2, "failed": 1})
    labels = [button.text for row in menu.inline_keyboard for button in row]
    assert "▸ Черга [2]" in labels and any(label.startswith("✕ Помилки") for label in labels)
    assert kb.toggle(True, "x") == "[■] x" and kb.toggle(False, "x") == "[ ] x"


async def test_card_render_is_valid_html(repos):
    workspace, posts, feedback = repos
    await workspace.add_target(OWNER, "@chan", "Канал <1>")
    post_id = await posts.create(OWNER, source="src", source_message_id=1, original_text="x", status="failed")
    await posts.update(OWNER, post_id, rewritten_text="<b>Hi</b> & <blockquote>q</blockquote>", score=80, last_error="Bad <request>")
    cards = CardService(Settings(telegram_bot_token="1:x", admin_user_id=OWNER), None, posts, workspace, feedback)
    text, keyboard = await cards.render(OWNER, await posts.get(OWNER, post_id), [])
    assert_telegram_html(text)
    assert "[ERROR]" in text and "post#" in text and "Канал &lt;1&gt;" in text
    assert any(button.callback_data == f"pubok:{post_id}" for row in keyboard.inline_keyboard for button in row)
