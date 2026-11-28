import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from telethon.tl import types

from app.core.security import InitDataError, SecretBox, UrlSigner, validate_init_data
from app.core.text import entities_to_html, restrict_custom_emoji, safe_html, safe_signature, truncate_html_caption
from app.services.ai.editor import normalize_post_html
from app.services.publishing.formatter import html_to_mtproto, render_post

TOKEN = "123456:TEST-token"


def make_init_data(user_id: int, *, token: str = TOKEN, auth_date: int | None = None) -> str:
    pairs = {"auth_date": str(auth_date or int(time.time())), "user": json.dumps({"id": user_id, "first_name": "T"})}
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


def test_safe_html_keeps_only_telegram_subset():
    raw = '<b>Hi</b> <script>x()</script> <tg-emoji emoji-id="42">🔥</tg-emoji> <a href="http://x">l</a> & <strong>s</strong>'
    out = safe_html(raw)
    assert "<b>Hi</b>" in out and "<b>s</b>" in out
    assert '<tg-emoji emoji-id="42">🔥</tg-emoji>' in out
    assert "<script>" not in out and "&lt;script&gt;" in out
    assert "<a " not in out and "&amp;" in out


def test_normalize_is_idempotent():
    once = normalize_post_html("Tom & Jerry <b>win</b> 3<5")
    assert normalize_post_html(once) == once


def test_signature_keeps_https_links_only():
    sig = safe_signature('<a href="https://t.me/chan"><b>Chan</b></a> <a href="javascript:alert(1)">x</a>')
    assert '<a href="https://t.me/chan"><b>Chan</b></a>' in sig
    assert "javascript" not in sig or "&lt;a" in sig
    assert render_post("<b>Body</b>", sig).endswith(sig)


def test_restrict_custom_emoji_drops_invented_ids():
    text = '<tg-emoji emoji-id="1">⚽</tg-emoji> <tg-emoji emoji-id="999">🔥</tg-emoji>'
    assert restrict_custom_emoji(text, {"1"}) == '<tg-emoji emoji-id="1">⚽</tg-emoji> 🔥'


def test_entities_to_html_with_custom_emoji_and_bold():
    text = "🔥 Goal now"
    entities = [types.MessageEntityCustomEmoji(0, 2, 777), types.MessageEntityBold(3, 4)]
    assert entities_to_html(text, entities) == '<tg-emoji emoji-id="777">🔥</tg-emoji> <b>Goal</b> now'


def test_html_to_mtproto_offsets_are_utf16():
    text, entities = html_to_mtproto('<tg-emoji emoji-id="5">🔥</tg-emoji> <b>Гол</b>\n\n<blockquote>Цитата</blockquote>')
    assert text.startswith("🔥 Гол")
    emoji, bold, quote = entities
    assert (emoji.offset, emoji.length, emoji.document_id) == (0, 2, 5)
    assert (bold.offset, bold.length) == (3, 3)
    assert isinstance(quote, types.MessageEntityBlockquote)


def test_truncate_caption():
    long = "<b>" + "слово " * 400 + "</b>"
    out = truncate_html_caption(long, 1024)
    assert out.endswith("…") and "<b>" not in out


def test_init_data_validation():
    user = validate_init_data(make_init_data(77), TOKEN)
    assert user.id == 77
    with pytest.raises(InitDataError):
        validate_init_data(make_init_data(77, token="other:token"), TOKEN)
    with pytest.raises(InitDataError):
        validate_init_data(make_init_data(77, auth_date=int(time.time()) - 2 * 86400), TOKEN)
    with pytest.raises(InitDataError):
        validate_init_data("", TOKEN)


def test_secretbox_rotation_from_legacy_key():
    legacy = SecretBox(TOKEN, None)
    token = legacy.encrypt("sk-secret")
    modern = SecretBox(TOKEN, "app-secret")
    assert modern.decrypt(token) == "sk-secret"
    assert modern.needs_rotation(token)
    rotated = modern.encrypt("sk-secret")
    assert not modern.needs_rotation(rotated)
    assert SecretBox(TOKEN, "another").decrypt(rotated) is None


def test_url_signer():
    signer = UrlSigner("s")
    query = signer.signed_query(60, "media", 1, 2)
    params = dict(part.split("=") for part in query.split("&"))
    assert signer.verify_query(int(params["exp"]), params["sig"], "media", 1, 2)
    assert not signer.verify_query(int(params["exp"]), params["sig"], "media", 1, 3)
    assert not signer.verify_query(int(time.time()) - 1, signer.sign(int(time.time()) - 1, "media", 1, 2), "media", 1, 2)


def test_unused_namespace_guard():
    assert SimpleNamespace(a=1).a == 1
