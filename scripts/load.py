"""Simple load generator: N concurrent virtual users browse events and book tickets.

    .venv\\Scripts\\python scripts/load.py --url http://localhost:30180 --users 20 --seconds 30

Used to size resources (docker stats / kubectl top during the run) and to drive the
optional HPA (k8s/extras/hpa-booking-service.yaml).
"""

import argparse
import asyncio
import collections
import statistics
import time
import uuid

import httpx


async def virtual_user(client: httpx.AsyncClient, deadline: float, latencies: list, codes: collections.Counter):
    email = f"load-{uuid.uuid4().hex[:8]}@test.md"
    await client.post("/api/auth/register", json={"email": email, "password": "secret-pass-1", "full_name": "Load"})
    r = await client.post("/api/auth/login", json={"email": email, "password": "secret-pass-1"})
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
    events = (await client.get("/api/events", params={"only_available": "true"})).json()
    cheap = [e for e in events if e["price"] <= 600 and e["available"] > 50]
    i = 0
    while time.monotonic() < deadline:
        i += 1
        started = time.perf_counter()
        if i % 5 == 0 and cheap:
            r = await client.post("/api/bookings", json={"event_id": cheap[i % len(cheap)]["id"], "quantity": 1},
                                  headers=headers)
        else:
            r = await client.get("/api/bookings" if i % 2 else "/api/events", headers=headers)
        latencies.append((time.perf_counter() - started) * 1000)
        codes[r.status_code] += 1


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://localhost:30180")
    parser.add_argument("--users", type=int, default=20)
    parser.add_argument("--seconds", type=int, default=30)
    args = parser.parse_args()

    latencies: list[float] = []
    codes: collections.Counter = collections.Counter()
    async with httpx.AsyncClient(base_url=args.url, timeout=30) as client:
        deadline = time.monotonic() + args.seconds
        await asyncio.gather(*(virtual_user(client, deadline, latencies, codes) for _ in range(args.users)))
    latencies.sort()
    print(f"requests: {len(latencies)}  rps: {len(latencies) / args.seconds:.1f}  codes: {dict(codes)}")
    print(f"latency ms: p50={statistics.median(latencies):.0f}  "
          f"p95={latencies[int(len(latencies) * 0.95)]:.0f}  max={latencies[-1]:.0f}")


if __name__ == "__main__":
    asyncio.run(main())
