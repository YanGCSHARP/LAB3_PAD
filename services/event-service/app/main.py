"""event-service: the catalogue of events and their seat inventory.

Owns the `events` database. Seats are reserved/released only through the internal
API that booking-service calls; the reservation is a single atomic UPDATE, so two
concurrent bookings can never oversell the last seats.
"""

import logging
import os
from datetime import datetime, timedelta, timezone

import asyncpg
from fastapi import Depends, FastAPI, HTTPException, Query, status
from pydantic import BaseModel, Field

from eventpass_common.app import build_app
from eventpass_common.db import Database, row, rows
from eventpass_common.health import Health, retry_until_success
from eventpass_common.security import Principal, admin_user, internal_caller
from eventpass_common.settings import env_bool

log = logging.getLogger("events")

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id         BIGSERIAL PRIMARY KEY,
    title      TEXT NOT NULL,
    venue      TEXT NOT NULL,
    city       TEXT NOT NULL,
    starts_at  TIMESTAMPTZ NOT NULL,
    price      INTEGER NOT NULL CHECK (price >= 0),
    capacity   INTEGER NOT NULL CHECK (capacity > 0),
    available  INTEGER NOT NULL CHECK (available >= 0 AND available <= capacity),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS events_city_idx ON events (city);
"""

DEMO_EVENTS = [
    # title, venue, city, days from now, price (MDL), capacity
    ("The Hardware Meetup: Kubernetes in Production", "Tekwill", "Chișinău", 12, 0, 120),
    ("Symphony Under the Stars", "Organ Hall", "Chișinău", 20, 350, 300),
    ("Dota 2 Major — Watch Party", "Arena Chișinău", "Chișinău", 27, 150, 500),
    ("Stand-up Night", "Black Box Club", "Bălți", 9, 200, 80),
    ("Jazz in the Old Town", "Cricova Cellars", "Cricova", 35, 600, 60),
    ("Startup Pitch Day", "Moldexpo", "Chișinău", 44, 100, 200),
    ("VIP Wine Gala", "Castel Mimi", "Bulboaca", 50, 4500, 40),
]


async def seed_demo_events(conn: asyncpg.Connection) -> None:
    if not env_bool("SEED_DEMO_DATA", True) or await conn.fetchval("SELECT count(*) FROM events"):
        return
    today = datetime.now(timezone.utc).replace(hour=19, minute=0, second=0, microsecond=0)
    await conn.executemany(
        "INSERT INTO events (title, venue, city, starts_at, price, capacity, available) "
        "VALUES ($1, $2, $3, $4, $5, $6, $6)",
        [(t, v, c, today + timedelta(days=d), p, cap) for t, v, c, d, p, cap in DEMO_EVENTS])
    log.info("seeded %d demo events", len(DEMO_EVENTS))


health = Health()
db = Database(SCHEMA, lock_id=1002, seed=seed_demo_events)
health.add_check("postgres", db.ping)


async def startup(app: FastAPI) -> None:
    await retry_until_success("postgres", db.connect)


async def shutdown(app: FastAPI) -> None:
    await db.close()


app = build_app("EventPass event-service", "Event catalogue and seat inventory.", health, startup, shutdown)


class EventCreate(BaseModel):
    title: str = Field(min_length=3, max_length=200)
    venue: str = Field(min_length=2, max_length=200)
    city: str = Field(min_length=2, max_length=100)
    starts_at: datetime
    price: int = Field(ge=0, le=100_000)
    capacity: int = Field(gt=0, le=100_000)


class SeatsRequest(BaseModel):
    quantity: int = Field(gt=0, le=10)


# ------------------------------------------------------------------ public API

@app.get("/api/events", tags=["events"])
async def list_events(city: str | None = None, q: str | None = Query(default=None, max_length=100),
                      only_available: bool = False) -> list[dict]:
    sql = "SELECT * FROM events WHERE starts_at > now() - interval '1 day'"
    args: list = []
    if city:
        args.append(city)
        sql += f" AND city = ${len(args)}"
    if q:
        args.append(f"%{q}%")
        sql += f" AND title ILIKE ${len(args)}"
    if only_available:
        sql += " AND available > 0"
    return rows(await db.pool.fetch(sql + " ORDER BY starts_at", *args))


@app.get("/api/events/{event_id}", tags=["events"])
async def get_event(event_id: int) -> dict:
    event = row(await db.pool.fetchrow("SELECT * FROM events WHERE id = $1", event_id))
    if event is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Event not found")
    return event


@app.post("/api/events", status_code=status.HTTP_201_CREATED, tags=["events"])
async def create_event(body: EventCreate, admin: Principal = Depends(admin_user)) -> dict:
    event = row(await db.pool.fetchrow(
        "INSERT INTO events (title, venue, city, starts_at, price, capacity, available) "
        "VALUES ($1, $2, $3, $4, $5, $6, $6) RETURNING *",
        body.title, body.venue, body.city, body.starts_at, body.price, body.capacity))
    log.info("admin %s created event id=%s", admin.user_id, event["id"])
    return event


# ------------------------------------------------------------------ internal API (booking-service)

@app.post("/internal/events/{event_id}/reserve", dependencies=[Depends(internal_caller)], tags=["internal"])
async def reserve_seats(event_id: int, body: SeatsRequest) -> dict:
    event = row(await db.pool.fetchrow(
        "UPDATE events SET available = available - $2 "
        "WHERE id = $1 AND available >= $2 AND starts_at > now() RETURNING *",
        event_id, body.quantity))
    if event is None:
        existing = row(await db.pool.fetchrow("SELECT available FROM events WHERE id = $1", event_id))
        if existing is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Event not found")
        raise HTTPException(status.HTTP_409_CONFLICT, f"Not enough seats: {existing['available']} left")
    log.info("reserved %d seat(s) for event %s, %d left", body.quantity, event_id, event["available"])
    return {"event_id": event_id, "title": event["title"], "unit_price": event["price"],
            "quantity": body.quantity, "total": event["price"] * body.quantity,
            "available": event["available"]}


@app.post("/internal/events/{event_id}/release", dependencies=[Depends(internal_caller)], tags=["internal"])
async def release_seats(event_id: int, body: SeatsRequest) -> dict:
    """Compensation step of the booking saga (payment failed or booking cancelled)."""
    event = row(await db.pool.fetchrow(
        "UPDATE events SET available = LEAST(capacity, available + $2) WHERE id = $1 RETURNING *",
        event_id, body.quantity))
    if event is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Event not found")
    log.info("released %d seat(s) for event %s, %d left", body.quantity, event_id, event["available"])
    return {"event_id": event_id, "available": event["available"]}


@app.get("/", include_in_schema=False)
async def root() -> dict:
    return {"service": "event-service", "pod": os.getenv("HOSTNAME", "local"), "docs": "/docs"}
