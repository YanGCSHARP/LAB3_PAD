"""API Gateway: the only entry point for clients.

- routes /api/<resource>/... to the owning service by its Kubernetes Service name;
- checks the JWT at the edge (public routes excepted), so invalid tokens never reach services
  (services verify the token again: defense in depth);
- adds a request id, maps network errors to 503/504, reports which pod answered;
- GET /api/status shows the readiness of every service in one call.

The gateway's own readiness does not depend on the services: one broken service must not
take the whole API out of rotation.
"""

import asyncio
import logging
import os

import httpx
import jwt
from fastapi import FastAPI, Request, Response, status
from fastapi.responses import JSONResponse

from eventpass_common import http
from eventpass_common.app import build_app
from eventpass_common.health import Health
from eventpass_common.security import decode_access_token
from eventpass_common.settings import env

log = logging.getLogger("gateway")

# prefix -> (service name, upstream URL from the ConfigMap)
ROUTES: dict[str, tuple[str, str]] = {
    "/api/auth": ("auth-service", env("AUTH_SERVICE_URL", "http://auth-service:8000")),
    "/api/events": ("event-service", env("EVENT_SERVICE_URL", "http://event-service:8000")),
    "/api/bookings": ("booking-service", env("BOOKING_SERVICE_URL", "http://booking-service:8000")),
    "/api/payments": ("payment-service", env("PAYMENT_SERVICE_URL", "http://payment-service:8000")),
    "/api/notifications": ("notification-service",
                           env("NOTIFICATION_SERVICE_URL", "http://notification-service:8000")),
}

PUBLIC = {("POST", "/api/auth/register"), ("POST", "/api/auth/login")}
PUBLIC_GET_PREFIXES = ("/api/events",)

HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
              "transfer-encoding", "upgrade", "host", "content-length"}

health = Health()


async def startup(app: FastAPI) -> None:
    app.state.http = http.build_client()


async def shutdown(app: FastAPI) -> None:
    await app.state.http.aclose()


app = build_app("EventPass API Gateway", "Single entry point: routing, JWT check, service status.",
                health, startup, shutdown)


def resolve(path: str) -> tuple[str, str] | None:
    for prefix, target in ROUTES.items():
        if path == prefix or path.startswith(prefix + "/"):
            return target
    return None


def is_public(method: str, path: str) -> bool:
    return (method, path) in PUBLIC or (method == "GET" and path.startswith(PUBLIC_GET_PREFIXES))


@app.get("/", include_in_schema=False)
async def root() -> dict:
    return {"service": "gateway", "pod": os.getenv("HOSTNAME", "local"),
            "routes": {prefix: name for prefix, (name, _) in ROUTES.items()},
            "status": "/api/status"}


@app.get("/api/status", tags=["gateway"])
async def services_status() -> dict:
    """Readiness of every backend service, checked in parallel through their Services."""
    async def probe(name: str, url: str) -> tuple[str, dict]:
        try:
            r = await app.state.http.get(f"{url}/ready", timeout=2.0)
            body = r.json()
            return name, {"ready": r.status_code == 200, "pod": body.get("pod"), "checks": body.get("checks")}
        except (httpx.HTTPError, ValueError) as exc:
            return name, {"ready": False, "error": type(exc).__name__}

    results = dict(await asyncio.gather(*(probe(name, url) for name, url in ROUTES.values())))
    return {"gateway_pod": os.getenv("HOSTNAME", "local"),
            "all_ready": all(r["ready"] for r in results.values()), "services": results}


# ------------------------------------------------------------------ one Swagger for the whole API
# The proxy route below is generic, so FastAPI cannot describe the real endpoints by itself.
# /openapi.json therefore merges the gateway's own schema with the public part (/api/...) of every
# service's schema, fetched live through the Kubernetes Services. /docs shows the result.
_gateway_openapi = app.openapi


async def merged_openapi() -> dict:
    schema = dict(_gateway_openapi())
    paths = dict(schema.get("paths", {}))
    components = {k: dict(v) for k, v in schema.get("components", {}).items()}
    unavailable = []

    async def fetch(name: str, url: str) -> tuple[str, dict | None]:
        try:
            r = await app.state.http.get(f"{url}/openapi.json", timeout=2.0)
            return name, r.json() if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return name, None

    for name, spec in await asyncio.gather(*(fetch(n, u) for n, u in ROUTES.values())):
        if spec is None:
            unavailable.append(name)
            continue
        for path, item in spec.get("paths", {}).items():
            if path.startswith("/api/"):            # /internal/* and probes stay hidden
                paths[path] = item
        for kind, items in spec.get("components", {}).items():
            components.setdefault(kind, {}).update(items)

    schema["paths"] = dict(sorted(paths.items()))
    schema["components"] = components
    if unavailable:
        schema["info"] = {**schema["info"], "description": schema["info"]["description"]
                          + f"\n\n**Not shown (service unavailable):** {', '.join(unavailable)}"}
    return schema


app.router.routes = [r for r in app.router.routes if getattr(r, "path", None) != "/openapi.json"]


@app.get("/openapi.json", include_in_schema=False)
async def openapi_json() -> JSONResponse:
    return JSONResponse(await merged_openapi())


@app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
async def proxy(request: Request, path: str) -> Response:
    full_path = request.url.path
    target = resolve(full_path)
    if target is None:
        return JSONResponse({"detail": "Route not found"}, status.HTTP_404_NOT_FOUND)
    service, base_url = target

    if not is_public(request.method, full_path):
        auth = request.headers.get("authorization", "")
        scheme, _, token = auth.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return JSONResponse({"detail": "Missing bearer token"}, status.HTTP_401_UNAUTHORIZED)
        try:
            decode_access_token(token)
        except jwt.PyJWTError:
            return JSONResponse({"detail": "Invalid or expired token"}, status.HTTP_401_UNAUTHORIZED)

    headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP}
    headers["X-Forwarded-For"] = request.client.host if request.client else "unknown"
    try:
        upstream = await http.request(
            app.state.http, request.method, f"{base_url}{full_path}",
            params=request.query_params, content=await request.body(), headers=headers)
    except httpx.TimeoutException:
        log.warning("%s timed out", service)
        return JSONResponse({"detail": f"{service} timed out"}, status.HTTP_504_GATEWAY_TIMEOUT)
    except httpx.TransportError as exc:
        log.warning("%s unavailable: %s", service, exc)
        return JSONResponse({"detail": f"{service} is unavailable"}, status.HTTP_503_SERVICE_UNAVAILABLE)

    response_headers = {k: v for k, v in upstream.headers.items()
                        if k.lower() not in HOP_BY_HOP | {"content-encoding", "x-served-by", "x-request-id"}}
    response_headers["X-Upstream-Service"] = service
    response_headers["X-Upstream-Pod"] = upstream.headers.get("x-served-by", "?")
    return Response(upstream.content, upstream.status_code, response_headers)
