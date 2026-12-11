"""payment-service: a payment provider simulator.

Owns the `payments` database. Charging is idempotent per booking (UNIQUE booking_id):
a retried request returns the existing payment instead of charging twice.
Amounts above PAYMENT_DECLINE_ABOVE are declined, which lets the demo show
the compensation path (seats are released, booking becomes `failed`).
"""

import asyncio
import logging
import os

from fastapi import Depends, FastAPI, HTTPException, status
from pydantic import BaseModel, Field

from eventpass_common.app import build_app
from eventpass_common.db import Database, row, rows
from eventpass_common.health import Health, retry_until_success
from eventpass_common.security import Principal, current_user, internal_caller
from eventpass_common.settings import env_int

log = logging.getLogger("payments")

SCHEMA = """
CREATE TABLE IF NOT EXISTS payments (
    id         BIGSERIAL PRIMARY KEY,
    booking_id BIGINT NOT NULL UNIQUE,
    user_id    BIGINT NOT NULL,
    amount     INTEGER NOT NULL CHECK (amount >= 0),
    status     TEXT NOT NULL CHECK (status IN ('succeeded', 'declined', 'refunded')),
    reason     TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS payments_user_idx ON payments (user_id);
"""

health = Health()
db = Database(SCHEMA, lock_id=1004)
health.add_check("postgres", db.ping)


async def startup(app: FastAPI) -> None:
    await retry_until_success("postgres", db.connect)


async def shutdown(app: FastAPI) -> None:
    await db.close()


app = build_app("EventPass payment-service", "Payment provider simulator.", health, startup, shutdown)


class ChargeRequest(BaseModel):
    booking_id: int = Field(gt=0)
    user_id: int = Field(gt=0)
    amount: int = Field(ge=0)


@app.post("/internal/payments", dependencies=[Depends(internal_caller)], tags=["internal"])
async def charge(body: ChargeRequest) -> dict:
    existing = row(await db.pool.fetchrow("SELECT * FROM payments WHERE booking_id = $1", body.booking_id))
    if existing:
        return existing

    await asyncio.sleep(env_int("PAYMENT_LATENCY_MS", 300) / 1000)      # "talking to the bank"
    limit = env_int("PAYMENT_DECLINE_ABOVE", 5000)
    if body.amount > limit:
        status_, reason = "declined", f"Declined by bank: amount {body.amount} MDL exceeds the {limit} MDL limit"
    else:
        status_, reason = "succeeded", None

    payment = row(await db.pool.fetchrow(
        "INSERT INTO payments (booking_id, user_id, amount, status, reason) VALUES ($1, $2, $3, $4, $5) "
        "ON CONFLICT (booking_id) DO NOTHING RETURNING *",
        body.booking_id, body.user_id, body.amount, status_, reason))
    if payment is None:     # a concurrent retry won the race
        payment = row(await db.pool.fetchrow("SELECT * FROM payments WHERE booking_id = $1", body.booking_id))
    log.info("booking %s: payment %s %s (%s MDL)", body.booking_id, payment["id"], payment["status"], body.amount)
    return payment


@app.post("/internal/payments/by-booking/{booking_id}/refund", dependencies=[Depends(internal_caller)],
          tags=["internal"])
async def refund(booking_id: int) -> dict:
    payment = row(await db.pool.fetchrow(
        "UPDATE payments SET status = 'refunded', updated_at = now() "
        "WHERE booking_id = $1 AND status IN ('succeeded', 'refunded') RETURNING *", booking_id))
    if payment is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No successful payment for this booking")
    log.info("booking %s: payment %s refunded", booking_id, payment["id"])
    return payment


@app.get("/api/payments", tags=["payments"])
async def my_payments(all: bool = False, user: Principal = Depends(current_user)) -> list[dict]:
    if all and user.is_admin:
        return rows(await db.pool.fetch("SELECT * FROM payments ORDER BY id DESC LIMIT 200"))
    return rows(await db.pool.fetch("SELECT * FROM payments WHERE user_id = $1 ORDER BY id DESC", user.user_id))


@app.get("/", include_in_schema=False)
async def root() -> dict:
    return {"service": "payment-service", "pod": os.getenv("HOSTNAME", "local"), "docs": "/docs"}
