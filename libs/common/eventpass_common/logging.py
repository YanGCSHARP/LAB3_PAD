"""Logging and the HTTP middleware every service installs.

Logs go to stdout, where Docker and Kubernetes collect them (`kubectl logs`).
Each line carries the service, the pod name and the request id, so one request can be
followed gateway -> booking -> event/payment by searching for its id.
"""

import logging
import os
import sys
import time
import uuid
from contextvars import ContextVar

from fastapi import FastAPI, Request

SERVICE_NAME = os.getenv("SERVICE_NAME", "service")
POD_NAME = os.getenv("HOSTNAME", "local")      # Kubernetes sets HOSTNAME to the pod name

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")

_QUIET_PATHS = {"/health", "/ready"}           # probes would flood the log every few seconds


class _ContextFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        record.service = SERVICE_NAME
        record.pod = POD_NAME
        return True


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(_ContextFilter())
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-5s [%(service)s %(pod)s] rid=%(request_id)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    ))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    for name in ("uvicorn", "uvicorn.error"):
        logging.getLogger(name).handlers = []
        logging.getLogger(name).propagate = True
    logging.getLogger("uvicorn.access").disabled = True
    for noisy in ("httpx", "httpcore", "aiormq", "aio_pika"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def install_request_middleware(app: FastAPI) -> None:
    """Request id propagation, access log, and the X-Served-By header (which pod answered)."""
    log = logging.getLogger("access")

    @app.middleware("http")
    async def _request_context(request: Request, call_next):
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
        token = request_id_var.set(rid)
        started = time.perf_counter()
        try:
            response = await call_next(request)
            elapsed_ms = (time.perf_counter() - started) * 1000
            if request.url.path not in _QUIET_PATHS:
                log.info("%s %s -> %s %.1fms", request.method, request.url.path,
                         response.status_code, elapsed_ms)
        finally:
            request_id_var.reset(token)
        response.headers["X-Request-ID"] = rid
        response.headers["X-Served-By"] = POD_NAME
        return response
