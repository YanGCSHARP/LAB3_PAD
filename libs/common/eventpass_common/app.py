"""FastAPI application factory shared by all services.

Startup (connecting to PostgreSQL / RabbitMQ, creating the schema) runs as a background
task, not inside the lifespan hook. So the HTTP server answers /health immediately, while
/ready stays 503 until every dependency is connected. A slow database therefore delays
traffic (readiness), but does not get the container killed (liveness).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI

from . import __version__
from .health import Health
from .logging import SERVICE_NAME, install_request_middleware, setup_logging
from .settings import env

Hook = Callable[[FastAPI], Awaitable[None]]


def build_app(title: str, description: str, health: Health,
              startup: Hook | None = None, shutdown: Hook | None = None) -> FastAPI:
    setup_logging(env("LOG_LEVEL", "INFO"))
    log = logging.getLogger("app")

    async def run_startup(app: FastAPI) -> None:
        if startup is not None:
            await startup(app)
        health.started = True
        log.info("%s %s is ready", SERVICE_NAME, __version__)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        log.info("starting %s (environment=%s)", SERVICE_NAME, env("ENVIRONMENT", "dev"))
        task = asyncio.create_task(run_startup(app))
        yield
        task.cancel()                      # SIGTERM from Kubernetes: stop retries, close connections
        if shutdown is not None:
            await shutdown(app)
        log.info("%s stopped", SERVICE_NAME)

    app = FastAPI(title=title, description=description, version=__version__, lifespan=lifespan)
    install_request_middleware(app)
    app.include_router(health.router)
    return app
