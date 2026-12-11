"""Liveness (/health) and readiness (/ready) endpoints.

- /health answers 200 while the process is alive and its event loop responds.
  It never checks dependencies: if the database is down, restarting this
  container would not help, so liveness must not fail because of it.
- /ready answers 200 only when the service can do useful work: startup finished
  (schema created, broker connected) and every dependency check passes.
  Kubernetes removes a not-ready pod from the Service endpoints, so no traffic
  reaches it, but it does not restart it.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from .logging import POD_NAME, SERVICE_NAME

log = logging.getLogger("health")

Check = Callable[[], Awaitable[None]]


class Health:
    def __init__(self) -> None:
        self.started = False
        self.started_at = time.time()
        self._checks: dict[str, Check] = {}
        self.router = APIRouter(tags=["health"])
        self.router.add_api_route("/health", self.liveness, methods=["GET"], summary="Liveness probe")
        self.router.add_api_route("/ready", self.readiness, methods=["GET"], summary="Readiness probe")

    def add_check(self, name: str, check: Check) -> None:
        self._checks[name] = check

    async def liveness(self) -> dict:
        return {"status": "ok", "service": SERVICE_NAME, "pod": POD_NAME,
                "uptime_sec": round(time.time() - self.started_at, 1)}

    async def readiness(self) -> JSONResponse:
        checks: dict[str, str] = {"startup": "ok" if self.started else "in progress"}
        ok = self.started
        for name, check in self._checks.items():
            try:
                await asyncio.wait_for(check(), timeout=2.0)
                checks[name] = "ok"
            except Exception as exc:  # noqa: BLE001 - any failure means "not ready"
                ok = False
                checks[name] = f"fail: {type(exc).__name__}: {exc}"[:200]
        body = {"status": "ready" if ok else "not ready", "service": SERVICE_NAME,
                "pod": POD_NAME, "checks": checks}
        return JSONResponse(body, status_code=200 if ok else 503)


async def retry_until_success(name: str, action: Callable[[], Awaitable[None]],
                              first_delay: float = 1.0, max_delay: float = 15.0) -> None:
    """Dependencies may start later than the service (or restart): keep retrying with
    exponential backoff instead of crashing, readiness stays false meanwhile."""
    delay = first_delay
    while True:
        try:
            await action()
            log.info("%s: connected", name)
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("%s not available yet (%s: %s), retry in %.0fs", name, type(exc).__name__, exc, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, max_delay)
