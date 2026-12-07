"""Mini App HTTP API (FastAPI) served by uvicorn inside the main event loop."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import html
import json
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from app.core.security import InitDataError, validate_init_data
from app.core.text import count_custom_emoji, headline, plain_multiline
from app.core.timeutil import iso, utc_now
from app.db.feedback import REJECTION_REASONS
from app.db.posts import ARCHIVE_STATUSES, FAILED, PROPOSED, READY, SCHEDULED
from app.db.workspace import PERIODS, PRESETS, matching_preset
from app.services.actions import ActionError
from app.services.ai.editor import normalize_post_html

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent.parent.parent / "miniapp"
MEDIA_TTL = 900
PUBLIC_SETTINGS = {
    "publish_mode",
    "photo_edit_mode",
    "processing_paused",
    "require_media",
    "channel_topic",
    "text_prompt_custom",
    "emoji_prompt_custom",
    "image_prompt_custom",
    "web_sources_enabled",
    "web_min_score",
    "web_max_per_day",
    "daily_fixtures_enabled",
    "selection_mode",
    *(f"quota_{p}" for p in PERIODS),
    *(f"quota_delay_{p}" for p in PERIODS),
}
TABS = {
    "proposed": ((PROPOSED,), "id DESC"),
    "ready": ((READY,), "score DESC, id DESC"),
    "scheduled": ((SCHEDULED,), "scheduled_at ASC"),
    "failed": ((FAILED,), "id DESC"),
    "archive": (ARCHIVE_STATUSES, "id DESC"),
}


class TextBody(BaseModel):
    html: str = Field(min_length=1, max_length=12000)


class ScheduleBody(BaseModel):
    at: datetime


class RejectBody(BaseModel):
    reason: str = Field(default="skip", max_length=40)
    custom: str = Field(default="", max_length=1200)


class TargetRefBody(BaseModel):
    target_id: int


class NewTargetBody(BaseModel):
    channel_ref: str = Field(min_length=2, max_length=180)
    title: str = Field(default="", max_length=160)


class TargetPatchBody(BaseModel):
    title: str | None = Field(default=None, max_length=160)
    signature_html: str | None = Field(default=None, max_length=1000)


class SourceBody(BaseModel):
    username: str = Field(min_length=2, max_length=200)
    target_id: int | None = None


class ApiKeyBody(BaseModel):
    api_key: str = Field(min_length=20, max_length=300)


def _asset_version() -> str:
    digest = hashlib.sha256()
    for name in ("app.css", "app.js"):
        path = STATIC_DIR / name
        if path.exists():
            digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


def create_app(services) -> FastAPI:
    s = services
    app = FastAPI(title=s.settings.brand_name, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(GZipMiddleware, minimum_size=800)
    version = _asset_version()
    index_html = (STATIC_DIR / "index.html").read_text(encoding="utf-8").replace("{{v}}", version) if STATIC_DIR.exists() else ""

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' https://telegram.org; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; "
            "frame-ancestors https://web.telegram.org https://*.telegram.org; base-uri 'self'; form-action 'none'"
        )
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(ActionError)
    async def action_error(_: Request, exc: ActionError):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(ValueError)
    async def value_error(_: Request, exc: ValueError):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    async def current_user(x_telegram_init_data: str = Header(default="")) -> int:
        try:
            user = validate_init_data(x_telegram_init_data, s.settings.telegram_bot_token)
        except InitDataError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        if not await s.workspace.is_authorized(user.id):
            raise HTTPException(status_code=403, detail=f"Немає доступу. Твій Telegram ID: {user.id}")
        return user.id

    # ---- helpers ------------------------------------------------------------------------------
    def media_url(uid: int, item: dict, *, original: bool) -> str:
        post_id, position = int(item["news_id"]), item["position"]
        file_id = item["original_file_id"] if original else (item.get("edited_file_id") or item["original_file_id"])
        # A processed photo is a different file: without a version the browser would keep showing the old one.
        version = hashlib.sha256(file_id.encode()).hexdigest()[:8]
        query = s.signer.signed_query(MEDIA_TTL, "media", uid, post_id, position, int(original))
        return f"/api/media/{post_id}/{position}?uid={uid}&original={int(original)}&{query}&v={version}"

    async def serialize(uid: int, rows: list[dict], *, full: bool = False) -> list[dict]:
        targets = {t["id"]: t for t in await s.workspace.list_targets(uid)}
        routes = {src["username"]: src.get("target_id") for src in await s.workspace.list_sources(uid)}
        default = next((t for t in targets.values() if t["is_default"]), next(iter(targets.values()), None))
        media = await s.posts.media_summary([int(r["id"]) for r in rows])
        result = []
        for row in rows:
            target = targets.get(row.get("target_id")) or targets.get(routes.get(str(row.get("source") or "").lower())) or default
            offer = row["status"] == PROPOSED
            ref = json.loads(row.get("source_ref") or "{}")
            # An offer is a raw news: nothing has been rewritten yet.
            text = (
                html.escape(plain_multiline(row.get("original_text") or ""))
                if offer
                else normalize_post_html(row.get("rewritten_text") or "")
            )
            item = {
                "id": int(row["id"]),
                "status": row["status"],
                "source": row.get("source") or "",
                "score": int(row.get("score") or 0),
                "created_at": iso(row.get("created_at")),
                "scheduled_at": iso(row.get("scheduled_at")),
                "published_at": iso(row.get("published_at")),
                "text_html": text,
                "title": headline(text)[0],
                "excerpt": headline(text)[1],
                "premium_emoji_count": count_custom_emoji(text),
                "last_error": row.get("last_error") or "",
                "reasons": (ref.get("reasons") or []) if offer else [],
                "target": {"id": target["id"], "title": target.get("title") or target["channel_ref"]} if target else None,
                "media": [
                    {
                        "position": m["position"],
                        "type": m["media_type"],
                        "edited": bool(m.get("edited_file_id")),
                        "url": media_url(uid, m, original=False),
                        "original_url": media_url(uid, m, original=True),
                    }
                    for m in media.get(int(row["id"]), [])
                ],
            }
            if full:
                item["original_text"] = row.get("original_text") or ""
                item["origin_url"] = row.get("origin_url") or ""
            result.append(item)
        return result

    async def one(uid: int, post_id: int) -> dict:
        row = await s.posts.get(uid, post_id)
        if not row:
            raise HTTPException(status_code=404, detail="Пост не знайдено")
        item = (await serialize(uid, [row], full=True))[0]
        # When «У чергу» would publish the post. Null means the queue is free and it would go out at once.
        slot = await s.publishing.next_slot(uid, row)
        item["next_slot"] = slot.isoformat() if slot > utc_now() + timedelta(seconds=60) else None
        return item

    async def settings_payload(uid: int) -> dict:
        ws = await s.workspace.settings(uid)
        return {
            "publish_mode": "auto" if ws.publish_auto else "manual",
            "photo_edit_mode": "auto" if ws.photo_auto else "manual",
            "processing_paused": ws.paused,
            "require_media": ws.require_media,
            "channel_topic": ws.channel_topic,
            "text_prompt_custom": ws.text_prompt,
            "emoji_prompt_custom": ws.emoji_prompt,
            "image_prompt_custom": ws.image_prompt,
            "web_sources_enabled": ws.web_enabled,
            "web_min_score": ws.web_min_score,
            "web_max_per_day": ws.web_max_per_day,
            "daily_fixtures_enabled": ws.fixtures_enabled,
            "has_logo": bool(ws.brand_logo_b64),
            "quotas": await s.quotas.overview(uid, ws),
            "preset": matching_preset(ws.quotas, ws.delays),
            "openai": await s.ai.key_status(uid),
            "selection_mode": "autopilot" if ws.autopilot else "approve",
            "accuracy": vars(await s.curator.accuracy(uid)),
        }

    async def overview_payload(uid: int) -> dict:
        o = await s.overview.get(uid)
        current = o.current_step
        return {
            "ready": o.ready,
            "scheduled": o.scheduled,
            "failed": o.failed,
            "published": o.published,
            "target": o.target,
            "telegram": o.telegram,
            "sources": o.sources,
            "steps": [{"key": step.key, "title": step.title, "hint": step.hint, "done": step.done} for step in o.steps],
            "current_step": current.key if current else None,
            "proposed": o.proposed,
            "candidates": o.candidates,
            "autopilot": o.autopilot,
        }

    # ---- health ---------------------------------------------------------------------------------
    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.get("/readyz")
    async def readyz():
        if not s.db.connected:
            raise HTTPException(status_code=503, detail="database unavailable")
        return {"ok": True}

    # ---- static Mini App -----------------------------------------------------------------------------
    @app.get("/")
    async def root():
        return RedirectResponse("/miniapp/")

    @app.get("/miniapp")
    async def miniapp_redirect():
        return RedirectResponse("/miniapp/")

    @app.get("/miniapp/", response_class=HTMLResponse)
    async def miniapp_index():
        return HTMLResponse(index_html, headers={"Cache-Control": "no-cache"})

    @app.get("/miniapp/{name}")
    async def miniapp_asset(name: str):
        if name not in {"app.css", "app.js"}:
            raise HTTPException(status_code=404)
        return FileResponse(STATIC_DIR / name, headers={"Cache-Control": "public, max-age=31536000, immutable"})

    # ---- workspace -----------------------------------------------------------------------------------
    @app.get("/api/bootstrap")
    async def bootstrap(uid: int = Depends(current_user)):
        stats = await s.posts.stats(uid)
        snapshot = s.health.snapshot()
        return {
            "brand": s.settings.brand_name,
            "timezone": s.settings.tz.key,
            "user_id": uid,
            "owner": s.settings.is_owner(uid),
            "bot_username": s.bot_username,
            "stats": stats,
            "overview": await overview_payload(uid),
            "settings": await settings_payload(uid),
            "presets": {key: {"label": preset.label, "quotas": preset.quotas, "delay": preset.delay} for key, preset in PRESETS.items()},
            "fixtures_time": "{:02d}:{:02d}".format(*s.settings.daily_fixtures_hm),
            "system": {
                "reader_online": s.reader.online,
                "premium_online": s.premium.online,
                "premium_configured": s.premium.configured,
                "premium_username": s.premium.username,
                "storage_persistent": s.persistent,
                "healthy": snapshot["healthy"],
                "uptime_seconds": snapshot["uptime_seconds"],
                "services": {k: {"status": v["status"], "detail": v.get("detail", "")} for k, v in snapshot["services"].items()},
            },
            "premium_palette": await s.emoji.palette(uid),
        }

    @app.get("/api/overview")
    async def overview(uid: int = Depends(current_user)):
        return await overview_payload(uid)

    @app.get("/api/settings")
    async def get_settings(uid: int = Depends(current_user)):
        return await settings_payload(uid)

    @app.patch("/api/settings")
    async def patch_settings(body: dict[str, Any], uid: int = Depends(current_user)):
        unknown = set(body) - PUBLIC_SETTINGS
        if unknown:
            raise HTTPException(status_code=400, detail=f"Невідомі налаштування: {', '.join(sorted(unknown))}")
        for key, value in body.items():
            await s.workspace.set_setting(uid, key, value)
        return await settings_payload(uid)

    @app.put("/api/openai-key")
    async def put_key(body: ApiKeyBody, uid: int = Depends(current_user)):
        await s.ai.set_workspace_key(uid, body.api_key)
        return await s.ai.key_status(uid)

    @app.delete("/api/openai-key")
    async def delete_key(uid: int = Depends(current_user)):
        await s.ai.delete_workspace_key(uid)
        return await s.ai.key_status(uid)

    @app.get("/api/analytics")
    async def analytics(uid: int = Depends(current_user)):
        return await s.posts.analytics(uid)

    # ---- posts ------------------------------------------------------------------------------------------
    @app.get("/api/posts")
    async def posts(tab: str = Query("ready"), limit: int = Query(30, ge=1, le=80), uid: int = Depends(current_user)):
        statuses, order = TABS.get(tab, TABS["ready"])
        rows = await s.posts.list(uid, statuses, limit=limit, order=order)
        return {"tab": tab, "items": await serialize(uid, rows)}

    @app.get("/api/posts/{post_id}")
    async def post_detail(post_id: int, uid: int = Depends(current_user)):
        return await one(uid, post_id)

    @app.post("/api/posts/{post_id}/text")
    async def post_text(post_id: int, body: TextBody, uid: int = Depends(current_user)):
        await s.actions.edit_text(uid, post_id, body.html)
        return await one(uid, post_id)

    @app.post("/api/posts/{post_id}/regenerate")
    async def post_regenerate(post_id: int, uid: int = Depends(current_user)):
        await s.actions.regenerate(uid, post_id)
        return await one(uid, post_id)

    @app.post("/api/posts/{post_id}/publish")
    async def post_publish(post_id: int, uid: int = Depends(current_user)):
        outcome = await s.actions.publish(uid, post_id)
        if not outcome.ok and outcome.retry_at is None:
            raise HTTPException(status_code=409, detail=outcome.error)
        retry_at = outcome.retry_at.isoformat() if outcome.retry_at else None
        return {
            "ok": outcome.ok,
            "already": outcome.already,
            "target": outcome.target,
            "retry_at": retry_at,
            "post": await one(uid, post_id),
        }

    @app.post("/api/posts/{post_id}/enqueue")
    async def post_enqueue(post_id: int, uid: int = Depends(current_user)):
        slot = await s.actions.enqueue(uid, post_id, allow_now=False)
        return {"ok": True, "scheduled_at": slot.isoformat(), "post": await one(uid, post_id)}

    @app.post("/api/posts/{post_id}/schedule")
    async def post_schedule(post_id: int, body: ScheduleBody, uid: int = Depends(current_user)):
        when = body.at if body.at.tzinfo else body.at.replace(tzinfo=s.settings.tz)
        await s.actions.schedule(uid, post_id, when)
        return await one(uid, post_id)

    @app.post("/api/posts/{post_id}/unschedule")
    async def post_unschedule(post_id: int, uid: int = Depends(current_user)):
        await s.actions.unschedule(uid, post_id)
        return await one(uid, post_id)

    @app.post("/api/curation/offer")
    async def curation_offer(uid: int = Depends(current_user)):
        """Offer the best collected news now, without waiting for a slot."""
        return {"result": await s.curator.tick(uid, force=True)}

    @app.post("/api/posts/{post_id}/approve")
    async def post_approve(post_id: int, uid: int = Depends(current_user)):
        await s.curator.approve(uid, post_id)
        return await one(uid, post_id)

    @app.post("/api/posts/{post_id}/decline")
    async def post_decline(post_id: int, body: RejectBody, uid: int = Depends(current_user)):
        reason = body.custom.strip() or REJECTION_REASONS.get(body.reason, "")
        return {"result": await s.curator.decline(uid, post_id, reason)}

    @app.post("/api/posts/{post_id}/reject")
    async def post_reject(post_id: int, body: RejectBody, uid: int = Depends(current_user)):
        await s.actions.reject(uid, post_id, body.reason, body.custom)
        return {"ok": True}

    @app.post("/api/posts/{post_id}/photos/clean")
    async def post_clean_photos(post_id: int, uid: int = Depends(current_user)):
        result = await s.actions.clean_photos(uid, post_id)
        return {"edited": result.edited, "total": result.total, "failures": result.failures, "post": await one(uid, post_id)}

    @app.post("/api/posts/{post_id}/photos/restore")
    async def post_restore_photos(post_id: int, uid: int = Depends(current_user)):
        await s.actions.restore_photos(uid, post_id)
        return await one(uid, post_id)

    @app.post("/api/posts/{post_id}/target")
    async def post_target(post_id: int, body: TargetRefBody, uid: int = Depends(current_user)):
        await s.actions.set_target(uid, post_id, body.target_id)
        return await one(uid, post_id)

    # ---- media (signed: <img> cannot send headers) -----------------------------------------------------------
    @app.get("/api/media/{post_id}/{position}")
    async def media(post_id: int, position: int, uid: int, exp: int, sig: str, original: int = 0):
        if not s.signer.verify_query(exp, sig, "media", uid, post_id, position, int(bool(original))):
            raise HTTPException(status_code=403, detail="Посилання застаріло")
        if not await s.posts.get(uid, post_id):
            raise HTTPException(status_code=404)
        item = next((m for m in await s.posts.media(post_id) if m["position"] == position), None)
        if not item:
            raise HTTPException(status_code=404)
        file_id = item["original_file_id"] if original else (item.get("edited_file_id") or item["original_file_id"])
        data = await s.media.download(file_id)
        return Response(
            data,
            media_type="video/mp4" if item["media_type"] == "video" else "image/jpeg",
            headers={"Cache-Control": f"private, max-age={MEDIA_TTL}"},
        )

    # ---- channels ----------------------------------------------------------------------------------------------
    @app.get("/api/channels")
    async def channels(uid: int = Depends(current_user)):
        targets = await s.workspace.list_targets(uid)
        sources = await s.workspace.list_sources(uid)
        missing = set(filter(None, (await s.workspace.get_global("missing_sources")).split(",")))
        default_id = next((t["id"] for t in targets if t["is_default"]), None)
        return {
            "targets": [
                {
                    "id": t["id"],
                    "channel_ref": t["channel_ref"],
                    "title": t.get("title") or t["channel_ref"],
                    "url": t.get("url"),
                    "is_default": bool(t["is_default"]),
                    "source_count": t["source_count"],
                    "signature_html": t.get("signature_html") or "",
                }
                for t in targets
            ],
            "sources": [
                {
                    "id": src["id"],
                    "username": src["username"],
                    "url": f"https://t.me/{src['username']}",
                    "target_id": src.get("target_id") or default_id,
                    "available": src["username"] not in missing,
                }
                for src in sources
            ],
        }

    @app.post("/api/channels/targets")
    async def add_target(body: NewTargetBody, uid: int = Depends(current_user)):
        channel = await s.channel_access.verify(uid, body.channel_ref, body.title)
        return {"id": await s.workspace.add_target(uid, channel.ref, channel.title)}

    @app.patch("/api/channels/targets/{target_id}")
    async def patch_target(target_id: int, body: TargetPatchBody, uid: int = Depends(current_user)):
        await s.workspace.update_target(uid, target_id, title=body.title, signature_html=body.signature_html)
        return {"ok": True}

    @app.post("/api/channels/targets/{target_id}/default")
    async def default_target(target_id: int, uid: int = Depends(current_user)):
        await s.workspace.set_default_target(uid, target_id)
        return {"ok": True}

    @app.delete("/api/channels/targets/{target_id}")
    async def delete_target(target_id: int, uid: int = Depends(current_user)):
        await s.workspace.delete_target(uid, target_id)
        return {"ok": True}

    @app.post("/api/channels/sources")
    async def add_source(body: SourceBody, uid: int = Depends(current_user)):
        name = await s.workspace.add_source(uid, body.username, body.target_id)
        s.sources_changed()
        return {"ok": True, "username": name}

    @app.post("/api/channels/sources/{source_id}/route")
    async def route_source(source_id: int, body: TargetRefBody, uid: int = Depends(current_user)):
        await s.workspace.route_source(uid, source_id, body.target_id)
        return {"ok": True}

    @app.delete("/api/channels/sources/{source_id}")
    async def delete_source(source_id: int, uid: int = Depends(current_user)):
        await s.workspace.delete_source(uid, source_id)
        s.sources_changed()
        return {"ok": True}

    @app.get("/api/system")
    async def system(uid: int = Depends(current_user)):
        snapshot = s.health.snapshot()
        if not s.settings.is_owner(uid):
            snapshot["services"] = {k: {"status": v["status"]} for k, v in snapshot["services"].items()}
        return snapshot

    app.state.started = time.time()
    return app


class _EmbeddedServer(uvicorn.Server):
    """uvicorn without its own signal handling: the runtime owns SIGTERM/SIGINT."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


class ApiServer:
    def __init__(self, services) -> None:
        self.services = services
        self.app = create_app(services)
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        config = uvicorn.Config(
            self.app,
            host="0.0.0.0",
            port=self.services.settings.port,
            log_level="warning",
            access_log=False,
            lifespan="off",
            proxy_headers=True,
            server_header=False,
        )
        self._server = _EmbeddedServer(config)
        self._task = asyncio.create_task(self._server.serve(), name="http-api")
        self.services.health.mark("api", "online", f"port {self.services.settings.port}")
        self._task.add_done_callback(self._on_exit)

    def _on_exit(self, task: asyncio.Task) -> None:
        if self._server is None or self._server.should_exit:
            return
        reason = "cancelled" if task.cancelled() else repr(task.exception() or "server exited")
        log.error("HTTP API stopped: %s", reason)
        self.services.health.mark("api", "error", reason)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            await asyncio.wait({self._task}, timeout=10)
