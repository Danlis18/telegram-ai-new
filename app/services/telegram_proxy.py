"""SOCKS5 preflight for Telethon accounts.

When a proxy is configured, an account session must never be used until the proxy is
proven to reach Telegram: a broken proxy stops the connection instead of exposing the
session from the server's own address.
"""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import quote

from app.core.config import Settings

log = logging.getLogger(__name__)

TELEGRAM_ENDPOINTS = (("149.154.167.51", 443), ("149.154.167.50", 443))


class ProxyUnavailable(RuntimeError):
    pass


def _mask(text: str, settings: Settings) -> str:
    for secret in (settings.telegram_proxy_user, settings.telegram_proxy_password):
        if secret:
            text = text.replace(secret, "***")
    return text


async def _connect(url: str, host: str, port: int, seconds: float) -> None:
    from python_socks.async_.asyncio import Proxy

    sock = await asyncio.wait_for(Proxy.from_url(url).connect(dest_host=host, dest_port=port), timeout=seconds)
    sock.close()


async def ensure_proxy(settings: Settings, *, seconds: float = 8.0) -> None:
    """Return when no proxy is configured or it works; raise :class:`ProxyUnavailable` otherwise."""
    try:
        proxy = settings.proxy
    except ValueError as exc:
        raise ProxyUnavailable(str(exc)) from exc
    if not proxy:
        return
    auth = ""
    if proxy.get("username"):
        auth = f"{quote(str(proxy['username']), safe='')}:{quote(str(proxy.get('password') or ''), safe='')}@"
    url = f"socks5://{auth}{proxy['addr']}:{proxy['port']}"
    last: Exception | None = None
    for host, port in TELEGRAM_ENDPOINTS:
        try:
            await _connect(url, host, port, seconds)
            return
        except Exception as exc:
            last = exc
    raise ProxyUnavailable(_mask(f"SOCKS5 {proxy['addr']}:{proxy['port']} unavailable: {type(last).__name__}: {last}"[:300], settings))
