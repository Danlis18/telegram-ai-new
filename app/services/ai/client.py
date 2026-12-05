"""OpenAI access per workspace.

Each workspace may store its own encrypted API key; the platform key is the shared
fallback and is also used when a workspace key runs out of credits. Clients are
cached per key (one HTTP connection pool each) and calls are bounded by
semaphores so bursts cannot exhaust memory or rate limits.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import httpx
from openai import AsyncOpenAI, BadRequestError

from app.core.config import Settings
from app.core.security import SecretBox
from app.db import FeedbackRepo, WorkspaceRepo

log = logging.getLogger(__name__)
T = TypeVar("T")


class AIUnavailable(RuntimeError):
    """No usable API key for this workspace."""


def is_quota_message(text: str) -> bool:
    """OpenAI's own words for an account without money left."""
    lowered = text.casefold()
    return any(marker in lowered for marker in ("insufficient_quota", "credit_balance_exhausted", "no credits remaining"))


def quota_exhausted(exc: BaseException) -> bool:
    return is_quota_message(str(exc))


class OpenAIRouter:
    def __init__(self, settings: Settings, workspace: WorkspaceRepo, feedback: FeedbackRepo, secrets: SecretBox) -> None:
        self.settings = settings
        self.workspace = workspace
        self.feedback = feedback
        self.secrets = secrets
        self._clients: dict[str, AsyncOpenAI] = {}
        self._unsupported: set[tuple[str, str]] = set()
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.openai_timeout_seconds, connect=15),
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
        )
        self.text_slots = asyncio.Semaphore(settings.ai_text_concurrency)
        self.image_slots = asyncio.Semaphore(settings.ai_image_concurrency)

    async def close(self) -> None:
        for client in self._clients.values():
            await client.close()
        await self._http.aclose()

    def _client(self, key: str) -> AsyncOpenAI:
        client = self._clients.get(key)
        if client is None:
            client = AsyncOpenAI(api_key=key, http_client=self._http, max_retries=2)
            self._clients[key] = client
        return client

    async def workspace_key(self, user_id: int) -> str | None:
        encrypted = (await self.workspace.settings(user_id)).openai_key_encrypted
        return self.secrets.decrypt(encrypted) if encrypted else None

    async def call(self, user_id: int, fn: Callable[[AsyncOpenAI], Awaitable[T]], *, kind: str = "text") -> T:
        """Run ``fn(client)`` with the workspace key, falling back to the shared key on exhausted credits."""
        own = await self.workspace_key(user_id)
        shared = self.settings.openai_api_key
        primary = own or shared
        if not primary:
            raise AIUnavailable("OpenAI API key не налаштовано: додай власний ключ у налаштуваннях")
        slots = self.image_slots if kind == "image" else self.text_slots
        async with slots:
            try:
                return await fn(self._client(primary))
            except Exception as exc:
                if own and shared and shared != own and quota_exhausted(exc):
                    log.warning("Workspace %s OpenAI credits exhausted; using shared key", user_id)
                    return await fn(self._client(shared))
                raise

    async def with_optional(self, call: Callable[..., Awaitable[T]], scope: str, **optional: Any) -> T:
        """Call with optional parameters, dropping (and remembering) the ones this model rejects."""
        active = {k: v for k, v in optional.items() if (scope, k) not in self._unsupported}
        while True:
            try:
                return await call(**active)
            except BadRequestError as exc:
                rejected = next((k for k in active if k in str(exc)), None)
                if rejected is None:
                    raise
                log.warning("OpenAI model does not support %r for %s; continuing without it", rejected, scope)
                self._unsupported.add((scope, rejected))
                active.pop(rejected)

    async def validate_key(self, key: str) -> None:
        key = (key or "").strip()
        if len(key) < 20 or not key.startswith("sk-"):
            raise ValueError("Схоже, це не ключ OpenAI: він починається з sk-")
        probe = AsyncOpenAI(api_key=key, http_client=self._http, max_retries=0)
        try:
            # A tiny Responses call proves the key has usable credits, not just valid syntax.
            async def ping(**extra):
                return await probe.responses.create(model=self.settings.openai_model, input="OK", max_output_tokens=16, **extra)

            await self.with_optional(ping, "text", **self.reasoning())
        except Exception as exc:
            if quota_exhausted(exc):
                raise ValueError("Ключ правильний, але на рахунку OpenAI API немає коштів") from exc
            raise ValueError(f"OpenAI не прийняв цей ключ: {type(exc).__name__}") from exc

    async def set_workspace_key(self, user_id: int, key: str) -> None:
        await self.validate_key(key)
        await self.workspace.set_setting(user_id, "openai_api_key_encrypted", self.secrets.encrypt(key.strip()))

    async def delete_workspace_key(self, user_id: int) -> None:
        await self.workspace.set_setting(user_id, "openai_api_key_encrypted", "")

    async def key_status(self, user_id: int) -> dict[str, Any]:
        key = await self.workspace_key(user_id)
        if key:
            return {"custom": True, "masked": f"••••{key[-4:]}", "shared_available": bool(self.settings.openai_api_key)}
        return {"custom": False, "masked": "", "shared_available": bool(self.settings.openai_api_key)}

    async def rotate_encryption(self) -> int:
        """Re-encrypt workspace keys stored with the legacy key derivation."""
        rotated = 0
        for row in await self.workspace.encrypted_keys():
            token = row["value"]
            if self.secrets.needs_rotation(token):
                value = self.secrets.decrypt(token)
                if value:
                    await self.workspace.set_setting(int(row["user_id"]), "openai_api_key_encrypted", self.secrets.encrypt(value))
                    rotated += 1
        return rotated

    def reasoning(self) -> dict[str, Any]:
        model = self.settings.openai_model.lower()
        effort = (self.settings.openai_reasoning_effort or "").strip().lower()
        if effort and (model.startswith("gpt-5") or model.startswith("o")):
            return {"reasoning": {"effort": effort}}
        return {}

    @property
    def image_model(self) -> str:
        configured = (self.settings.openai_image_model or "").strip()
        return "gpt-image-2" if not configured or configured == "gpt-image-1" else configured
