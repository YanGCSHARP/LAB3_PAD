"""PostgreSQL access (asyncpg, no ORM: the services are small and SQL stays visible).

Schema creation runs under a PostgreSQL advisory lock: with several replicas
starting at once, only one creates tables / seeds data, the others wait and
then see the finished schema. This replaces a separate migration job for a lab-sized project.
"""

import json
from collections.abc import Awaitable, Callable

import asyncpg

from .settings import database_params, env_int

Seed = Callable[[asyncpg.Connection], Awaitable[None]]


async def _init_connection(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


class Database:
    def __init__(self, schema_sql: str, lock_id: int, seed: Seed | None = None) -> None:
        self.schema_sql = schema_sql
        self.lock_id = lock_id
        self.seed = seed
        self.pool: asyncpg.Pool | None = None

    async def connect(self) -> None:
        pool = await asyncpg.create_pool(
            **database_params(),
            min_size=1,
            max_size=env_int("DATABASE_POOL_SIZE", 5),
            command_timeout=10,
            init=_init_connection,
        )
        try:
            async with pool.acquire() as conn, conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock($1)", self.lock_id)
                await conn.execute(self.schema_sql)
                if self.seed:
                    await self.seed(conn)
        except BaseException:
            await pool.close()
            raise
        self.pool = pool

    async def ping(self) -> None:
        if self.pool is None:
            raise RuntimeError("not connected")
        await self.pool.fetchval("SELECT 1")

    async def close(self) -> None:
        if self.pool is not None:
            await self.pool.close()


def row(record: asyncpg.Record | None) -> dict | None:
    return dict(record) if record is not None else None


def rows(records: list[asyncpg.Record]) -> list[dict]:
    return [dict(r) for r in records]
