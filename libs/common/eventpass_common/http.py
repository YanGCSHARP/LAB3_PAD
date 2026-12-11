"""HTTP client for calls between services.

Services find each other by Kubernetes Service name (http://payment-service:8000),
never by localhost: the URL comes from the ConfigMap.

Keep-alive is configurable (UPSTREAM_KEEPALIVE). A Kubernetes Service balances
TCP connections, not HTTP requests: with a pooled keep-alive connection all requests
would go to the one pod that accepted it. With keep-alive off every request opens a new
connection and kube-proxy spreads them over all replicas, which the scaling demo shows.
"""

import asyncio

import httpx

from .logging import request_id_var
from .settings import env, env_bool, env_float


async def _propagate_headers(request: httpx.Request) -> None:
    request.headers["X-Request-ID"] = request_id_var.get()
    key = env("INTERNAL_API_KEY")
    if key and "/internal/" in request.url.path:
        request.headers["X-Internal-Key"] = key


def build_client() -> httpx.AsyncClient:
    keepalive = env_bool("UPSTREAM_KEEPALIVE", False)
    return httpx.AsyncClient(
        timeout=httpx.Timeout(env_float("UPSTREAM_TIMEOUT_SECONDS", 5.0), connect=2.0),
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=20 if keepalive else 0),
        event_hooks={"request": [_propagate_headers]},
    )


async def request(client: httpx.AsyncClient, method: str, url: str, **kwargs) -> httpx.Response:
    """One retry on connection errors only: the request never reached the server
    (e.g. the pod was just terminated), so retrying even a POST is safe."""
    try:
        return await client.request(method, url, **kwargs)
    except httpx.ConnectError:
        await asyncio.sleep(0.3)
        return await client.request(method, url, **kwargs)
