import asyncio
import time
from datetime import datetime, timedelta

import httpx
import pytest
from test_text_and_security import TOKEN, make_init_data

from app.api.server import create_app
from app.core.config import Settings
from app.core.timeutil import utc_now
from app.runtime import build_services
from app.services.channel_access import Channel
from app.services.pipeline import Candidate

OWNER = 1001


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.delenv("RAILWAY_VOLUME_MOUNT_PATH", raising=False)
    settings = Settings(telegram_bot_token=TOKEN, admin_user_id=OWNER, database_path=str(tmp_path / "api.db"), app_secret="s")
    services = await build_services(settings)
    app = create_app(services)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http, services
    await services.ai.close()
    await services.web.close()
    await services.db.close()


def auth(user_id=OWNER):
    return {"X-Telegram-Init-Data": make_init_data(user_id)}


async def test_health_and_static(client):
    http, _ = client
    assert (await http.get("/healthz")).json() == {"ok": True}
    index = await http.get("/miniapp/")
    assert index.status_code == 200 and "{{v}}" not in index.text and "app.js?v=" in index.text
    asset = await http.get("/miniapp/app.js")
    assert "immutable" in asset.headers["cache-control"]
    assert (await http.get("/miniapp/../app/core/config.py")).status_code == 404


async def test_auth_required(client):
    http, _ = client
    assert (await http.get("/api/bootstrap")).status_code == 401
    assert (await http.get("/api/bootstrap", headers=auth(999))).status_code == 403


async def test_bootstrap_channels_settings_flow(client):
    http, services = client
    asked = []

    async def verify(user_id, ref, title=""):  # Telegram is not contacted from tests
        asked.append((user_id, ref))
        if ref == "@foreign":
            raise ValueError("Додати можна лише канал, де ти сам адміністратор")
        return Channel(ref, title)

    services.channel_access.verify = verify
    foreign = await http.post("/api/channels/targets", headers=auth(), json={"channel_ref": "@foreign"})
    assert foreign.status_code == 400 and asked == [(OWNER, "@foreign")]
    assert (await http.get("/api/channels", headers=auth())).json()["targets"] == []
    boot = (await http.get("/api/bootstrap", headers=auth())).json()
    assert boot["owner"] and boot["brand"] == "Auto Posting"
    assert (
        await http.post("/api/channels/targets", headers=auth(), json={"channel_ref": "@my_channel", "title": "Мій"})
    ).status_code == 200
    assert (await http.post("/api/channels/sources", headers=auth(), json={"username": "t.me/news_source"})).status_code == 200
    assert services.reader.sync_requested.is_set()
    channels = (await http.get("/api/channels", headers=auth())).json()
    assert channels["targets"][0]["is_default"] and channels["sources"][0]["username"] == "news_source"
    bad = await http.post("/api/channels/sources", headers=auth(), json={"username": "+invite"})
    assert bad.status_code == 400

    patched = await http.patch("/api/settings", headers=auth(), json={"publish_mode": "auto", "quota_day": 5, "channel_topic": "спорт"})
    assert patched.json()["publish_mode"] == "auto" and patched.json()["quotas"]["day"]["quota"] == 5
    assert (await http.patch("/api/settings", headers=auth(), json={"openai_api_key_encrypted": "x"})).status_code == 400


async def test_post_listing_and_media_signature(client):
    http, services = client
    post_id = await services.posts.create(OWNER, source="src", source_message_id=1, original_text="orig", status="ready")
    await services.posts.update(OWNER, post_id, rewritten_text="<b>Текст</b> <script>")
    await services.posts.replace_media(post_id, [{"media_type": "photo", "original_file_id": "FILE"}])
    items = (await http.get("/api/posts?tab=ready", headers=auth())).json()["items"]
    assert items[0]["text_html"] == "<b>Текст</b> &lt;script&gt;"
    url = items[0]["media"][0]["url"]
    tampered = url.replace("uid=1001", "uid=1002")
    assert (await http.get(tampered)).status_code == 403
    assert (await http.get(f"/api/posts/{post_id}", headers=auth(5))).status_code == 403


async def test_overview_queue_slot_and_presets(client):
    http, services = client
    boot = (await http.get("/api/bootstrap", headers=auth())).json()
    assert boot["overview"]["current_step"] == "channel" and len(boot["overview"]["steps"]) == 4
    assert boot["settings"]["preset"] == "normal" and set(boot["presets"]) == {"calm", "normal", "active"}
    await services.workspace.add_target(OWNER, "@chan", "Chan")
    assert (await http.get("/api/overview", headers=auth())).json()["current_step"] == "ai"

    ids = []
    for index in range(2):
        ids.append(await services.posts.create(OWNER, source="s", source_message_id=index, original_text=f"t{index}", status="ready"))
        await services.posts.update(OWNER, ids[-1], rewritten_text="<b>Заголовок</b>\n\nТекст & <i>ще</i>\nкінець")
    post = (await http.get(f"/api/posts/{ids[0]}", headers=auth())).json()
    assert post["title"] == "Заголовок" and post["excerpt"] == "Текст & ще кінець"
    assert post["next_slot"] is None, "the queue is free: the post would go out at once"
    refused = await http.post(f"/api/posts/{ids[0]}/enqueue", headers=auth())
    assert refused.status_code == 400 and "Черга вільна" in refused.json()["detail"]
    assert (await services.posts.get(OWNER, ids[0]))["status"] == "ready", "and nothing was published"

    await http.post(f"/api/posts/{ids[0]}/schedule", headers=auth(), json={"at": (utc_now() + timedelta(minutes=5)).isoformat()})
    post = (await http.get(f"/api/posts/{ids[1]}", headers=auth())).json()
    queued = (await http.post(f"/api/posts/{ids[1]}/enqueue", headers=auth())).json()
    assert queued["post"]["status"] == "scheduled"
    assert abs(datetime.fromisoformat(queued["scheduled_at"]) - datetime.fromisoformat(post["next_slot"])) < timedelta(seconds=5)


async def test_everything_private_needs_a_signature(client):
    http, _ = client
    for route in http._transport.app.routes:
        if getattr(route, "path", "").startswith("/api/") and not route.path.startswith("/api/media/"):
            for method in route.methods:
                url = route.path.replace("{post_id}", "1").replace("{target_id}", "1").replace("{source_id}", "1")
                assert (await http.request(method, url)).status_code == 401, (method, url)


async def test_media_links_are_stable_until_the_picture_changes(client):
    """A new link on every refresh made the Mini App download every picture again, each time through Telegram."""
    http, services = client
    post_id = await services.posts.create(OWNER, source="src", source_message_id=1, original_text="o", status="ready")
    await services.posts.replace_media(post_id, [{"media_type": "photo", "original_file_id": "FILE"}])

    async def link():
        return (await http.get("/api/posts", headers=auth())).json()["items"][0]["media"][0]["url"]

    first = await link()
    await asyncio.sleep(1.1)
    assert await link() == first or int(time.time()) % 900 < 3  # the second case: a new validity window has just begun
    await services.posts.set_media_edit((await services.posts.media(post_id))[0]["id"], "EDITED")
    assert (await link()).split("&v=")[1] != first.split("&v=")[1]
    downloaded = []

    async def download(file_id):
        downloaded.append(file_id)
        return b"jpg"

    services.media.download = download
    assert (await http.get(await link())).status_code == 200 and downloaded == ["EDITED"]


async def test_offers_through_the_mini_app(client):
    http, services = client
    await services.workspace.add_target(OWNER, "@chan", "Chan")
    await services.workspace.set_setting(OWNER, "require_media", False)
    text = "Клуб офіційно оголосив про підписання нового захисника на п'ять років, деталі контракту й заяви тренера"
    await services.pipeline.collect(Candidate("chan", 1, text), OWNER)

    sent = []

    async def send(user_id, post, uploads=None):
        sent.append(post["id"])
        return []

    services.cards.send = send
    assert (await http.post("/api/curation/offer", headers=auth())).json() == {"result": "offered"}
    offers = (await http.get("/api/posts?tab=proposed", headers=auth())).json()["items"]
    assert len(offers) == 1 and offers[0]["reasons"] and "Клуб офіційно" in offers[0]["text_html"]
    assert (await http.get("/api/overview", headers=auth())).json()["proposed"] is True
    declined = await http.post(f"/api/posts/{offers[0]['id']}/decline", headers=auth(), json={"reason": "topic"})
    assert declined.json() == {"result": "empty"}
    assert (await services.feedback.selections(OWNER))[0]["reason"] == "Не підходить тематика"
    settings = (await http.patch("/api/settings", headers=auth(), json={"selection_mode": "autopilot"})).json()
    assert settings["selection_mode"] == "autopilot" and settings["accuracy"]["decisions"] == 1
