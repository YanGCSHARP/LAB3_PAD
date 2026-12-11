"""notification-service: turns domain events from RabbitMQ into user notifications.

Nobody calls it synchronously, so it can be down without breaking bookings:
events wait in its durable queue and are processed when it comes back.
Processing is idempotent (UNIQUE message_id), because RabbitMQ delivers
at least once: a message can be redelivered after a crash before the ack.
"""

import logging
import os

from fastapi import Depends, FastAPI

from eventpass_common.app import build_app
from eventpass_common.broker import Broker
from eventpass_common.db import Database, rows
from eventpass_common.health import Health, retry_until_success
from eventpass_common.security import Principal, current_user

log = logging.getLogger("notifications")

SCHEMA = """
CREATE TABLE IF NOT EXISTS notifications (
    id         BIGSERIAL PRIMARY KEY,
    message_id TEXT NOT NULL UNIQUE,
    user_id    BIGINT NOT NULL,
    kind       TEXT NOT NULL,
    message    TEXT NOT NULL,
    payload    JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS notifications_user_idx ON notifications (user_id);
"""

QUEUE = "notification-service"
BINDINGS = ["user.*", "booking.*"]

health = Health()
db = Database(SCHEMA, lock_id=1005)
broker = Broker()
health.add_check("postgres", db.ping)
health.add_check("rabbitmq", broker.ping)


def render(kind: str, p: dict) -> str | None:
    """Text of the e-mail / push we would send (sending itself is simulated by the log)."""
    match kind:
        case "user.registered":
            return f"Добро пожаловать в EventPass, {p['full_name']}!"
        case "booking.confirmed":
            return (f"Бронь #{p['id']} подтверждена: {p['quantity']} бил. на «{p['event_title']}», "
                    f"оплачено {p['total']} MDL.")
        case "booking.failed":
            return f"Бронь #{p['id']} на «{p['event_title']}» не оформлена: {p['failure_reason']}."
        case "booking.cancelled":
            return f"Бронь #{p['id']} на «{p['event_title']}» отменена, {p['total']} MDL возвращены."
    return None


async def handle_event(routing_key: str, payload: dict, message_id: str) -> None:
    text = render(routing_key, payload)
    if text is None:
        log.info("ignoring %s", routing_key)
        return
    inserted = await db.pool.fetchval(
        "INSERT INTO notifications (message_id, user_id, kind, message, payload) VALUES ($1, $2, $3, $4, $5) "
        "ON CONFLICT (message_id) DO NOTHING RETURNING id",
        message_id, int(payload["user_id"]), routing_key, text, payload)
    if inserted:
        log.info("notify user %s [%s]: %s", payload["user_id"], routing_key, text)
    else:
        log.info("duplicate message %s skipped", message_id)


async def startup(app: FastAPI) -> None:
    await retry_until_success("postgres", db.connect)
    await retry_until_success("rabbitmq", broker.connect)
    await broker.consume(QUEUE, BINDINGS, handle_event)


async def shutdown(app: FastAPI) -> None:
    await broker.close()
    await db.close()


app = build_app("EventPass notification-service", "Notifications built from RabbitMQ events.",
                health, startup, shutdown)


@app.get("/api/notifications", tags=["notifications"])
async def my_notifications(user: Principal = Depends(current_user)) -> list[dict]:
    return rows(await db.pool.fetch(
        "SELECT id, kind, message, created_at FROM notifications WHERE user_id = $1 ORDER BY id DESC LIMIT 100",
        user.user_id))


@app.get("/", include_in_schema=False)
async def root() -> dict:
    return {"service": "notification-service", "pod": os.getenv("HOSTNAME", "local"), "docs": "/docs"}
