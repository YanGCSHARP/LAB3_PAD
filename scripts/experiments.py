"""Experiments on the running Kubernetes deployment; results go to docs/experiments.md.

    .venv\\Scripts\\python scripts/experiments.py --url http://localhost:30180

Each experiment changes the cluster temporarily (scale, restart, ConfigMap patch) and
restores the original state at the end.
"""

import argparse
import collections
import json
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

import httpx

NS = "eventpass"
ROOT = Path(__file__).resolve().parents[1]


def kubectl(*args: str, check: bool = True) -> str:
    result = subprocess.run(["kubectl", "-n", NS, *args], capture_output=True, text=True)
    if check and result.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)}: {result.stderr}")
    return result.stdout.strip()


def ready_replicas(deployment: str) -> int:
    out = kubectl("get", "deployment", deployment, "-o", "jsonpath={.status.readyReplicas}")
    return int(out or 0)


def wait_ready(deployment: str, replicas: int, timeout: float = 180) -> float:
    started = time.monotonic()
    kubectl("rollout", "status", f"deployment/{deployment}", f"--timeout={int(timeout)}s")
    while ready_replicas(deployment) != replicas:
        if time.monotonic() - started > timeout:
            raise TimeoutError(deployment)
        time.sleep(0.5)
    return time.monotonic() - started


def login(client: httpx.Client) -> dict:
    email = f"exp-{uuid.uuid4().hex[:8]}@test.md"
    client.post("/api/auth/register", json={"email": email, "password": "secret-pass-1", "full_name": "Exp"})
    token = client.post("/api/auth/login", json={"email": email, "password": "secret-pass-1"}).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def distribution(client: httpx.Client, path: str, n: int, headers: dict | None = None) -> dict:
    counter = collections.Counter(client.get(path, headers=headers).headers.get("x-upstream-pod", "?")
                                  for _ in range(n))
    return dict(sorted(counter.items()))


class Traffic:
    """Background load: GET requests in a loop, counts successes and failures."""

    def __init__(self, base_url: str, path: str, headers: dict, interval: float = 0.05):
        self.base_url, self.path, self.headers, self.interval = base_url, path, headers, interval
        self.ok = 0
        self.errors: collections.Counter = collections.Counter()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        with httpx.Client(base_url=self.base_url, timeout=10) as client:
            while not self._stop.is_set():
                try:
                    r = client.get(self.path, headers=self.headers)
                    if r.status_code == 200:
                        self.ok += 1
                    else:
                        self.errors[f"HTTP {r.status_code}"] += 1
                except httpx.HTTPError as exc:
                    self.errors[type(exc).__name__] += 1
                time.sleep(self.interval)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join()

    def summary(self) -> dict:
        total = self.ok + sum(self.errors.values())
        return {"requests": total, "ok": self.ok, "errors": dict(self.errors),
                "availability_%": round(100 * self.ok / total, 2) if total else None}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://localhost:30180")
    parser.add_argument("--out", default=str(ROOT / "docs" / "experiments.json"))
    args = parser.parse_args()
    results: dict = {"date": datetime.now().isoformat(timespec="seconds"), "url": args.url}

    with httpx.Client(base_url=args.url, timeout=15) as client:
        assert client.get("/api/status").json()["all_ready"], "deploy first"
        user = login(client)

        # 1. Load balancing over replicas and horizontal scaling
        print("1. balancing / scaling")
        results["balancing_2_replicas"] = distribution(client, "/api/events", 60)
        kubectl("scale", "deployment/event-service", "--replicas=3")
        results["scale_2_to_3_seconds"] = round(wait_ready("event-service", 3), 1)
        results["balancing_3_replicas"] = distribution(client, "/api/events", 60)
        kubectl("scale", "deployment/event-service", "--replicas=2")
        wait_ready("event-service", 2)

        # 2. HTTP keep-alive vs per-request connections between gateway and services
        print("2. keep-alive")
        kubectl("patch", "configmap", "eventpass-config", "--type", "merge", "-p",
                json.dumps({"data": {"UPSTREAM_KEEPALIVE": "true"}}))
        kubectl("rollout", "restart", "deployment/gateway")
        wait_ready("gateway", 2)
        time.sleep(3)
        results["balancing_keepalive_on"] = distribution(client, "/api/events", 60)
        kubectl("patch", "configmap", "eventpass-config", "--type", "merge", "-p",
                json.dumps({"data": {"UPSTREAM_KEEPALIVE": "false"}}))
        kubectl("rollout", "restart", "deployment/gateway")
        wait_ready("gateway", 2)
        time.sleep(3)

        # 3. Self-healing: delete a pod under traffic
        print("3. pod deletion")
        pod = kubectl("get", "pods", "-l", "app=booking-service", "-o", "jsonpath={.items[0].metadata.name}")
        with Traffic(args.url, "/api/bookings", user) as traffic:
            time.sleep(3)
            t0 = time.monotonic()
            kubectl("delete", "pod", pod, "--wait=false")
            while ready_replicas("booking-service") == 2:       # until Kubernetes notices
                time.sleep(0.2)
            while ready_replicas("booking-service") < 2:        # until the replacement is ready
                time.sleep(0.2)
            recovery = time.monotonic() - t0
            time.sleep(3)
        results["pod_delete"] = {"deleted": pod, "replacement_ready_seconds": round(recovery, 1),
                                 **traffic.summary()}

        # 4. Rolling update (new pods replace old ones one by one, maxUnavailable: 0)
        print("4. rolling restart")
        with Traffic(args.url, "/api/bookings", user) as traffic:
            time.sleep(2)
            t0 = time.monotonic()
            kubectl("rollout", "restart", "deployment/booking-service")
            wait_ready("booking-service", 2)
            duration = time.monotonic() - t0
            time.sleep(3)
        results["rolling_restart"] = {"seconds": round(duration, 1), **traffic.summary()}

        # 5. payment-service is down: booking fails gracefully and the seats are returned
        print("5. payment-service down")
        event = max(client.get("/api/events").json(), key=lambda e: e["available"])
        before = client.get(f"/api/events/{event['id']}").json()["available"]
        kubectl("scale", "deployment/payment-service", "--replicas=0")
        while client.get("/api/status").json()["services"]["payment-service"]["ready"]:
            time.sleep(0.5)
        r = client.post("/api/bookings", json={"event_id": event["id"], "quantity": 1}, headers=user)
        after = client.get(f"/api/events/{event['id']}").json()["available"]
        results["payment_down"] = {"http_status": r.status_code, "booking_status": r.json().get("status"),
                                   "reason": r.json().get("failure_reason"),
                                   "seats_before": before, "seats_after": after,
                                   "events_still_listed": client.get("/api/events").status_code}
        kubectl("scale", "deployment/payment-service", "--replicas=1")
        wait_ready("payment-service", 1)

        # 6. notification-service is down: events wait in the RabbitMQ queue
        print("6. notification-service down")
        kubectl("scale", "deployment/notification-service", "--replicas=0")
        kubectl("wait", "--for=delete", "pod", "-l", "app=notification-service", "--timeout=60s", check=False)
        r = client.post("/api/bookings", json={"event_id": event["id"], "quantity": 1}, headers=user)
        time.sleep(1)
        queued = kubectl("exec", "rabbitmq-0", "--", "rabbitmqctl", "-q", "list_queues", "name", "messages")
        t0 = time.monotonic()
        kubectl("scale", "deployment/notification-service", "--replicas=1")
        delivered = None
        while time.monotonic() - t0 < 120:
            try:
                resp = client.get("/api/notifications", headers=user)
                kinds = [n["kind"] for n in resp.json()] if resp.status_code == 200 else []
            except (httpx.HTTPError, ValueError):
                kinds = []
            if "booking.confirmed" in kinds:
                delivered = round(time.monotonic() - t0, 1)
                break
            time.sleep(0.5)
        results["notification_down"] = {"booking_status": r.json().get("status"), "queue_while_down": queued,
                                        "delivered_after_restart_seconds": delivered}

        # 7. resource usage (needs metrics-server; skipped if absent)
        top = subprocess.run(["kubectl", "-n", NS, "top", "pods"], capture_output=True, text=True)
        results["kubectl_top"] = top.stdout.strip() if top.returncode == 0 else f"n/a: {top.stderr.strip()}"

    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(results, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
