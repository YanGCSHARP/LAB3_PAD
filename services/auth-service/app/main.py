"""auth-service: registration, login, JWT access tokens.

Owns the `auth` database (users and password hashes). Nobody else reads it:
other services learn who the user is from the signed JWT.
Publishes `user.registered` so notification-service can greet the user.
"""

import asyncio
import hashlib
import hmac
import logging
import os
import secrets

import asyncpg
from fastapi import Depends, FastAPI, HTTPException, Request, status
from pydantic import BaseModel, Field

from eventpass_common.app import build_app
from eventpass_common.broker import Broker
from eventpass_common.db import Database, row
from eventpass_common.health import Health, retry_until_success
from eventpass_common.security import Principal, create_access_token, current_user
from eventpass_common.settings import env, env_int

log = logging.getLogger("auth")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            BIGSERIAL PRIMARY KEY,
    email         TEXT NOT NULL UNIQUE,
    full_name     TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user', 'admin')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

PBKDF2_ITERATIONS = 100_000


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, iterations, salt_hex, digest_hex = stored.split("$")
    except ValueError:
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), int(iterations))
    return hmac.compare_digest(digest.hex(), digest_hex)


async def seed_admin(conn: asyncpg.Connection) -> None:
    """Bootstrap administrator; credentials come from the Secret, never from the image."""
    email = env("ADMIN_EMAIL", "").strip().lower()
    password = env("ADMIN_PASSWORD", "")
    if not email or not password:
        return
    password_hash = await asyncio.to_thread(hash_password, password)
    await conn.execute(
        "INSERT INTO users (email, full_name, password_hash, role) VALUES ($1, 'Administrator', $2, 'admin') "
        "ON CONFLICT (email) DO NOTHING", email, password_hash)


health = Health()
db = Database(SCHEMA, lock_id=1001, seed=seed_admin)
broker = Broker()
health.add_check("postgres", db.ping)
health.add_check("rabbitmq", broker.ping)


async def startup(app: FastAPI) -> None:
    await retry_until_success("postgres", db.connect)
    await retry_until_success("rabbitmq", broker.connect)


async def shutdown(app: FastAPI) -> None:
    await broker.close()
    await db.close()


app = build_app("EventPass auth-service", "Registration, login and JWT access tokens.",
                health, startup, shutdown)

EMAIL_PATTERN = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


class RegisterRequest(BaseModel):
    email: str = Field(pattern=EMAIL_PATTERN, max_length=254)
    password: str = Field(min_length=8, max_length=128)
    full_name: str = Field(min_length=1, max_length=100)


class LoginRequest(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=128)


def public_user(record: dict) -> dict:
    return {k: record[k] for k in ("id", "email", "full_name", "role", "created_at")}


@app.post("/api/auth/register", status_code=status.HTTP_201_CREATED, tags=["auth"])
async def register(body: RegisterRequest) -> dict:
    password_hash = await asyncio.to_thread(hash_password, body.password)
    try:
        user = row(await db.pool.fetchrow(
            "INSERT INTO users (email, full_name, password_hash) VALUES ($1, $2, $3) RETURNING *",
            body.email.strip().lower(), body.full_name.strip(), password_hash))
    except asyncpg.UniqueViolationError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "Email is already registered") from exc
    log.info("registered user id=%s", user["id"])
    await broker.publish("user.registered", {"user_id": user["id"], "email": user["email"],
                                             "full_name": user["full_name"]})
    return public_user(user)


@app.post("/api/auth/login", tags=["auth"])
async def login(body: LoginRequest) -> dict:
    user = row(await db.pool.fetchrow("SELECT * FROM users WHERE email = $1", body.email.strip().lower()))
    valid = user is not None and await asyncio.to_thread(verify_password, body.password, user["password_hash"])
    if not valid:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Wrong email or password")
    ttl = env_int("ACCESS_TOKEN_TTL_SECONDS", 3600)
    token = create_access_token(user["id"], user["email"], user["role"], ttl)
    return {"access_token": token, "token_type": "bearer", "expires_in": ttl, "user": public_user(user)}


@app.get("/api/auth/me", tags=["auth"])
async def me(request: Request, user: Principal = Depends(current_user)) -> dict:
    record = row(await db.pool.fetchrow("SELECT * FROM users WHERE id = $1", user.user_id))
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    return public_user(record)


@app.get("/", include_in_schema=False)
async def root() -> dict:
    return {"service": "auth-service", "pod": os.getenv("HOSTNAME", "local"), "docs": "/docs"}
