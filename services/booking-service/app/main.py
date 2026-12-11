"""booking-service: books tickets and coordinates the booking saga.

    POST /api/bookings
      1. event-service   /internal/events/{id}/reserve   (sync HTTP)  seats -= n
      2. own database    booking = pending
      3. payment-service /internal/payments              (sync HTTP)
           succeeded -> booking = confirmed
           declined / payment-service down -> release seats (compensation), booking = failed
      4. RabbitMQ        booking.confirmed | booking.failed  (async, for notification-service)

Synchronous HTTP is used where the client needs the result right away (are there seats,
did the payment pass); the broker is used for side effects nobody waits for.
"""

import logging
import os

import httpx
from fastapi import Depends, FastAPI, HTTPException, status
from pydantic import BaseModel, Field

from eventpass_common import http
from eventpass_common.app import build_app
from eventpass_common.broker import Broker
from eventpass_common.db import Database, row, rows
from eventpass_common.health import Health, retry_until_success
from eventpass_common.security import Principal, current_user
from eventpass_common.settings import env

log = logging.getLogger("bookings")

SCHEMA = """
CREATE TABLE IF NOT EXISTS bookings (
    id             BIGSERIAL PRIMARY KEY,
    user_id        BIGINT NOT NULL,
    user_email     TEXT NOT NULL,
    event_id       BIGINT NOT NULL,
    event_title    TEXT NOT NULL,
    quantity       INTEGER NOT NULL CHECK (quantity > 0),
    unit_price     INTEGER NOT NULL,
    total          INTEGER NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('pending', 'confirmed', 'failed', 'cancelled')),
    failure_reason TEXT,
    payment_id     BIGINT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS bookings_user_idx ON bookings (user_id);
"""

EVENT_URL = env("EVENT_SERVICE_URL", "http://event-service:8000")
PAYMENT_URL = env("PAYMENT_SERVICE_URL", "http://payment-service:8000")

health = Health()
db = Database(SCHEMA, lock_id=1003)
broker = Broker()
health.add_check("postgres", db.ping)
health.add_check("rabbitmq", broker.ping)
# event-service and payment-service are deliberately NOT readiness checks: if payment-service is
# down, this service still lists and cancels bookings, and new bookings fail gracefully.
# Chaining readiness would take the whole system out of rotation because of one dependency.


async def startup(app: FastAPI) -> None:
    app.state.http = http.build_client()
    await retry_until_success("postgres", db.connect)
    await retry_until_success("rabbitmq", broker.connect)


async def shutdown(app: FastAPI) -> None:
    await app.state.http.aclose()
    await broker.close()
    await db.close()


app = build_app("EventPass booking-service", "Ticket bookings (saga over event and payment services).",
                health, startup, shutdown)


class BookingCreate(BaseModel):
    event_id: int = Field(gt=0)
    quantity: int = Field(gt=0, le=10)


def _detail(response: httpx.Response) -> str:
    try:
        return response.json().get("detail", response.text)
    except ValueError:
        return response.text


async def _update(booking_id: int, **fields) -> dict:
    assignments = ", ".join(f"{name} = ${i}" for i, name in enumerate(fields, start=2))
    return row(await db.pool.fetchrow(
        f"UPDATE bookings SET {assignments}, updated_at = now() WHERE id = $1 RETURNING *",
        booking_id, *fields.values()))


async def _release_seats(event_id: int, quantity: int) -> None:
    try:
        r = await http.request(app.state.http, "POST", f"{EVENT_URL}/internal/events/{event_id}/release",
                               json={"quantity": quantity})
        r.raise_for_status()
    except httpx.HTTPError as exc:
        # Seats stay reserved; a reconciliation job would fix this in a real system (see README).
        log.error("COMPENSATION FAILED: could not release %d seat(s) of event %s: %s", quantity, event_id, exc)


async def _charge(booking: dict) -> tuple[bool, str | None, int | None]:
    try:
        r = await http.request(app.state.http, "POST", f"{PAYMENT_URL}/internal/payments", json={
            "booking_id": booking["id"], "user_id": booking["user_id"], "amount": booking["total"]})
    except httpx.TransportError as exc:
        log.warning("payment-service unreachable: %s", exc)
        return False, "payment-service is unavailable, try again later", None
    if r.status_code != 200:
        return False, f"payment-service error {r.status_code}: {_detail(r)}", None
    payment = r.json()
    return payment["status"] == "succeeded", payment.get("reason"), payment["id"]


def _event_payload(booking: dict) -> dict:
    keys = ("id", "user_id", "user_email", "event_id", "event_title", "quantity", "total", "status",
            "failure_reason")
    return {k: booking[k] for k in keys}


@app.post("/api/bookings", status_code=status.HTTP_201_CREATED, tags=["bookings"])
async def create_booking(body: BookingCreate, user: Principal = Depends(current_user)) -> dict:
    # 1. reserve seats
    try:
        r = await http.request(app.state.http, "POST", f"{EVENT_URL}/internal/events/{body.event_id}/reserve",
                               json={"quantity": body.quantity})
    except httpx.TransportError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "event-service is unavailable") from exc
    if r.status_code in (404, 409):
        raise HTTPException(r.status_code, _detail(r))
    if r.status_code != 200:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"event-service error {r.status_code}")
    seats = r.json()

    # 2. pending booking
    booking = row(await db.pool.fetchrow(
        "INSERT INTO bookings (user_id, user_email, event_id, event_title, quantity, unit_price, total, status) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, 'pending') RETURNING *",
        user.user_id, user.email, body.event_id, seats["title"], body.quantity, seats["unit_price"],
        seats["total"]))

    # 3. payment, with compensation on failure
    paid, reason, payment_id = await _charge(booking)
    if paid:
        booking = await _update(booking["id"], status="confirmed", payment_id=payment_id)
    else:
        await _release_seats(body.event_id, body.quantity)
        booking = await _update(booking["id"], status="failed", failure_reason=reason, payment_id=payment_id)
    log.info("booking %s %s (event %s x%d, %d MDL)", booking["id"], booking["status"], body.event_id,
             body.quantity, booking["total"])

    # 4. event for notification-service
    await broker.publish(f"booking.{booking['status']}", _event_payload(booking))
    return booking


@app.get("/api/bookings", tags=["bookings"])
async def list_bookings(all: bool = False, user: Principal = Depends(current_user)) -> list[dict]:
    if all and user.is_admin:
        return rows(await db.pool.fetch("SELECT * FROM bookings ORDER BY id DESC LIMIT 200"))
    return rows(await db.pool.fetch("SELECT * FROM bookings WHERE user_id = $1 ORDER BY id DESC", user.user_id))


async def _get_owned(booking_id: int, user: Principal) -> dict:
    booking = row(await db.pool.fetchrow("SELECT * FROM bookings WHERE id = $1", booking_id))
    if booking is None or (booking["user_id"] != user.user_id and not user.is_admin):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Booking not found")
    return booking


@app.get("/api/bookings/{booking_id}", tags=["bookings"])
async def get_booking(booking_id: int, user: Principal = Depends(current_user)) -> dict:
    return await _get_owned(booking_id, user)


@app.post("/api/bookings/{booking_id}/cancel", tags=["bookings"])
async def cancel_booking(booking_id: int, user: Principal = Depends(current_user)) -> dict:
    booking = await _get_owned(booking_id, user)
    if booking["status"] != "confirmed":
        raise HTTPException(status.HTTP_409_CONFLICT, f"Only confirmed bookings can be cancelled "
                                                      f"(this one is {booking['status']})")
    try:
        r = await http.request(app.state.http, "POST",
                               f"{PAYMENT_URL}/internal/payments/by-booking/{booking_id}/refund")
    except httpx.TransportError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "payment-service is unavailable, the booking was not cancelled") from exc
    if r.status_code != 200:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"refund failed: {_detail(r)}")
    await _release_seats(booking["event_id"], booking["quantity"])
    booking = await _update(booking_id, status="cancelled")
    log.info("booking %s cancelled and refunded", booking_id)
    await broker.publish("booking.cancelled", _event_payload(booking))
    return booking


@app.get("/", include_in_schema=False)
async def root() -> dict:
    return {"service": "booking-service", "pod": os.getenv("HOSTNAME", "local"), "docs": "/docs"}
