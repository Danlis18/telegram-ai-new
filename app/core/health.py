"""In-process health registry for services and background workers."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

log = logging.getLogger(__name__)

ONLINE, WARNING, ERROR, STOPPED, RUNNING = "online", "warning", "error", "stopped", "running"
_HEALTHY = {ONLINE, RUNNING}


class HealthRegistry:
    def __init__(self) -> None:
        self._started = time.monotonic()
        self._started_at = datetime.now(UTC)
        self._services: dict[str, dict[str, Any]] = {}
        self._tasks: dict[str, asyncio.Task] = {}

    def mark(self, name: str, status: str, detail: str = "", **extra: Any) -> None:
        self._services[name] = {
            "status": status,
            "detail": str(detail)[:300],
            "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            **extra,
        }

    def get(self, name: str) -> dict[str, Any]:
        return dict(self._services.get(name) or {})

    def is_online(self, name: str) -> bool:
        return self._services.get(name, {}).get("status") in _HEALTHY

    def spawn(
        self,
        name: str,
        factory: Callable[[], Awaitable[None]],
        *,
        detail: str = "",
        restart_delay: float = 30.0,
    ) -> asyncio.Task:
        """Run a long-lived worker under supervision: crashes are logged and restarted."""

        async def supervised() -> None:
            while True:
                self.mark(name, RUNNING, detail)
                try:
                    await factory()
                    if self._services[name].get("status") == RUNNING:
                        self.mark(name, STOPPED, "worker exited")
                    return  # a status set by the worker itself (error, not configured) stays visible
                except asyncio.CancelledError:
                    self.mark(name, STOPPED, "cancelled")
                    raise
                except Exception as exc:
                    log.exception("Worker %s crashed; restarting in %.0fs", name, restart_delay)
                    self.mark(name, ERROR, f"{type(exc).__name__}: {exc}")
                    await asyncio.sleep(restart_delay)

        task = asyncio.create_task(supervised(), name=name)
        self._tasks[name] = task
        return task

    async def stop_all(self) -> None:
        tasks = [task for task in self._tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def snapshot(self) -> dict[str, Any]:
        services = {key: dict(value) for key, value in self._services.items()}
        degraded = [key for key, value in services.items() if value.get("status") not in _HEALTHY]
        return {
            "healthy": not any(services[key].get("status") == ERROR for key in degraded),
            "degraded": degraded,
            "started_at": self._started_at.isoformat(timespec="seconds"),
            "uptime_seconds": int(time.monotonic() - self._started),
            "services": services,
        }
