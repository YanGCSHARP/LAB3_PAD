"""End-to-end tests through the API gateway. Work against both deployments:

    docker compose up -d                 ->  EVENTPASS_URL=http://localhost:8080 (default)
    Minikube (kubectl port-forward)      ->  EVENTPASS_URL=http://localhost:8080

    python -m pytest tests/e2e -v
"""

import os
import time
import uuid
from pathlib import Path

import httpx
import pytest

BASE_URL = os.getenv("EVENTPASS_URL", "http://localhost:8080")
ROOT = Path(__file__).resolve().parents[2]


def read_env_file() -> dict[str, str]:
    values = {}
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip()
    return values


def wait_until(predicate, timeout: float = 15.0, step: float = 0.5):
    deadline = time.monotonic() + timeout
    while True:
        result = predicate()
        if result or time.monotonic() > deadline:
            return result
        time.sleep(step)


@pytest.fixture(scope="session")
def api() -> httpx.Client:
    with httpx.Client(base_url=BASE_URL, timeout=15) as client:
        ready = wait_until(lambda: client.get("/api/status").json().get("all_ready"), timeout=90, step=2)
        assert ready, f"not all services are ready: {client.get('/api/status').json()}"
        yield client


def register_and_login(api: httpx.Client) -> dict:
    email = f"user-{uuid.uuid4().hex[:8]}@test.md"
    r = api.post("/api/auth/register", json={"email": email, "password": "secret-pass-1", "full_name": "Test User"})
    assert r.status_code == 201, r.text
    r = api.post("/api/auth/login", json={"email": email, "password": "secret-pass-1"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}", "_email": email}


@pytest.fixture()
def user(api) -> dict:
    headers = register_and_login(api)
    headers.pop("_email")
    return headers


@pytest.fixture(scope="session")
def admin(api) -> dict:
    env = read_env_file()
    email = os.getenv("ADMIN_EMAIL", env.get("ADMIN_EMAIL"))
    password = os.getenv("ADMIN_PASSWORD", env.get("ADMIN_PASSWORD"))
    r = api.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    assert r.json()["user"]["role"] == "admin"
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def new_event(api, admin, price: int, capacity: int = 50) -> dict:
    """Each test books its own fresh event, so results do not depend on earlier runs or load tests."""
    r = api.post("/api/events", headers=admin, json={
        "title": f"Test event {uuid.uuid4().hex[:6]}", "venue": "Test Hall", "city": "Chișinău",
        "starts_at": "2030-01-01T19:00:00Z", "price": price, "capacity": capacity})
    assert r.status_code == 201, r.text
    return r.json()


def seats(api, event_id: int) -> int:
    return api.get(f"/api/events/{event_id}").json()["available"]


def notifications(api, user, kind: str) -> list:
    return [n for n in api.get("/api/notifications", headers=user).json() if n["kind"] == kind]


# ---------------------------------------------------------------- tests

def test_all_services_ready(api):
    status = api.get("/api/status").json()
    assert status["all_ready"], status
    assert set(status["services"]) == {"auth-service", "event-service", "booking-service",
                                       "payment-service", "notification-service"}


def test_events_are_public_and_seeded(api):
    r = api.get("/api/events")
    assert r.status_code == 200
    assert len(r.json()) >= 5
    assert r.headers["X-Upstream-Service"] == "event-service"


def test_protected_routes_need_a_valid_token(api):
    assert api.get("/api/bookings").status_code == 401
    assert api.get("/api/bookings", headers={"Authorization": "Bearer not-a-jwt"}).status_code == 401


def test_internal_endpoints_are_not_routed(api):
    assert api.post("/internal/events/1/reserve", json={"quantity": 1}).status_code == 404
    assert api.post("/api/internal/payments", json={}).status_code in (401, 404)


def test_duplicate_registration_is_rejected(api):
    email = f"dup-{uuid.uuid4().hex[:8]}@test.md"
    body = {"email": email, "password": "secret-pass-1", "full_name": "Dup"}
    assert api.post("/api/auth/register", json=body).status_code == 201
    assert api.post("/api/auth/register", json=body).status_code == 409


def test_successful_booking_saga(api, user, admin):
    event = new_event(api, admin, price=350)
    before = seats(api, event["id"])

    r = api.post("/api/bookings", json={"event_id": event["id"], "quantity": 2}, headers=user)
    assert r.status_code == 201, r.text
    booking = r.json()
    assert booking["status"] == "confirmed"
    assert booking["total"] == event["price"] * 2
    assert seats(api, event["id"]) == before - 2

    payments = api.get("/api/payments", headers=user).json()
    assert [p["status"] for p in payments if p["booking_id"] == booking["id"]] == ["succeeded"]

    # asynchronous path: booking-service -> RabbitMQ -> notification-service
    assert wait_until(lambda: notifications(api, user, "booking.confirmed")), "no confirmation notification"
    assert wait_until(lambda: notifications(api, user, "user.registered")), "no welcome notification"


def test_declined_payment_releases_seats(api, user, admin):
    event = new_event(api, admin, price=4500)          # 4500 MDL x 2 > 5000 MDL limit -> declined
    before = seats(api, event["id"])

    r = api.post("/api/bookings", json={"event_id": event["id"], "quantity": 2}, headers=user)
    assert r.status_code == 201, r.text
    booking = r.json()
    assert booking["status"] == "failed"
    assert "Declined" in booking["failure_reason"]
    assert seats(api, event["id"]) == before          # compensation returned the seats
    assert wait_until(lambda: notifications(api, user, "booking.failed"))


def test_cancel_refunds_and_returns_seats(api, user, admin):
    event = new_event(api, admin, price=200)
    before = seats(api, event["id"])
    booking = api.post("/api/bookings", json={"event_id": event["id"], "quantity": 1}, headers=user).json()
    assert booking["status"] == "confirmed"

    r = api.post(f"/api/bookings/{booking['id']}/cancel", headers=user)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled"
    assert seats(api, event["id"]) == before
    payments = api.get("/api/payments", headers=user).json()
    assert [p["status"] for p in payments if p["booking_id"] == booking["id"]] == ["refunded"]
    assert api.post(f"/api/bookings/{booking['id']}/cancel", headers=user).status_code == 409


def test_cannot_oversell_and_cannot_see_foreign_bookings(api, user, admin):
    event_id = new_event(api, admin, price=50, capacity=1)["id"]

    first = api.post("/api/bookings", json={"event_id": event_id, "quantity": 1}, headers=user)
    assert first.json()["status"] == "confirmed"
    second = api.post("/api/bookings", json={"event_id": event_id, "quantity": 1}, headers=user)
    assert second.status_code == 409

    stranger = register_and_login(api)
    stranger.pop("_email")
    assert api.get(f"/api/bookings/{first.json()['id']}", headers=stranger).status_code == 404


def test_regular_user_cannot_create_events(api, user):
    r = api.post("/api/events", headers=user, json={
        "title": "Nope", "venue": "X", "city": "Y", "starts_at": "2030-01-01T19:00:00Z",
        "price": 1, "capacity": 1})
    assert r.status_code == 403
