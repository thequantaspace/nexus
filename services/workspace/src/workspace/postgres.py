# Copyright 2026 The Nexus Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""PostgresStore: the WorkspaceStore on the tenant's pg-workspace-app database, through asyncpg.

Migrations follow auth's pattern: embedded SQL files, a schema_migrations table, and a
pg_advisory_lock so that only one replica migrates at a time. Errors leave this module as
StoreUnavailable carrying the SQLSTATE or the error class, never a query, value or password.
"""

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator
from importlib import resources

import asyncpg

from workspace.config import Database
from workspace.store import GENERAL, Channel, ChannelNotFound, Member, NameTaken, StoreUnavailable

# The advisory lock key that serialises migrations across replicas: "nexuwksp".
MIGRATION_LOCK = 0x6E657875_776B7370
QUERY_TIMEOUT_SECONDS = 5
CHANNEL_COLUMNS = "id, name, topic, created_by, created_at"


def _unavailable(op: str, err: BaseException) -> StoreUnavailable:
    code = getattr(err, "sqlstate", None)
    reason = f"sqlstate {code}" if code else type(err).__name__
    return StoreUnavailable(f"postgres: {op}: {reason}")


@contextlib.asynccontextmanager
async def _errors(op: str) -> AsyncIterator[None]:
    try:
        yield
    except NameTaken, ChannelNotFound:
        raise
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as err:
        raise _unavailable(op, err) from None


async def migrate(conn: asyncpg.Connection) -> list[str]:
    """Applies the embedded migrations not yet recorded. Returns the versions it applied."""
    await conn.execute("SELECT pg_advisory_lock($1)", MIGRATION_LOCK)
    try:
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        files = resources.files("workspace") / "migrations"
        applied = []
        for entry in sorted(files.iterdir(), key=lambda e: e.name):
            if not entry.name.endswith(".sql"):
                continue
            version = entry.name.removesuffix(".sql")
            done = await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE version = $1)", version
            )
            if done:
                continue
            async with conn.transaction():
                await conn.execute(entry.read_text())
                await conn.execute("INSERT INTO schema_migrations (version) VALUES ($1)", version)
            applied.append(version)
        return applied
    finally:
        await conn.execute("SELECT pg_advisory_unlock($1)", MIGRATION_LOCK)


class PostgresStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool

    @classmethod
    async def open(cls, db: Database) -> PostgresStore:
        """Connects, migrates, and returns the store. Raises StoreUnavailable."""
        async with _errors("open"):
            pool = await asyncpg.create_pool(
                host=db.host,
                port=db.port,
                database=db.name,
                user=db.user,
                password=db.password,
                ssl=db.sslmode,
                min_size=1,
                max_size=4,
                command_timeout=QUERY_TIMEOUT_SECONDS,
                timeout=QUERY_TIMEOUT_SECONDS,
            )
        try:
            async with _errors("migrate"), pool.acquire() as conn:
                await migrate(conn)
        except BaseException:
            pool.terminate()
            raise
        return cls(pool)

    async def create_channel(self, name: str, topic: str | None, created_by: uuid.UUID) -> Channel:
        async with _errors("create channel"), self.pool.acquire() as conn, conn.transaction():
            try:
                row = await conn.fetchrow(
                    f"INSERT INTO channels (name, topic, created_by) VALUES ($1, $2, $3) "
                    f"RETURNING {CHANNEL_COLUMNS}",
                    name,
                    topic,
                    created_by,
                )
            except asyncpg.UniqueViolationError:
                raise NameTaken(name) from None
            await conn.execute(
                "INSERT INTO channel_members (channel_id, user_id, joined_at) VALUES ($1, $2, $3)",
                row["id"],
                created_by,
                row["created_at"],
            )
        return Channel(**row)

    async def list_channels(self) -> list[Channel]:
        async with _errors("list channels"):
            rows = await self.pool.fetch(f"SELECT {CHANNEL_COLUMNS} FROM channels ORDER BY name")
        return [Channel(**r) for r in rows]

    async def join(self, channel_id: uuid.UUID, user_id: uuid.UUID) -> tuple[Member, bool]:
        async with _errors("join"), self.pool.acquire() as conn:
            try:
                joined = await conn.fetchval(
                    "INSERT INTO channel_members (channel_id, user_id) VALUES ($1, $2) "
                    "ON CONFLICT DO NOTHING RETURNING joined_at",
                    channel_id,
                    user_id,
                )
            except asyncpg.ForeignKeyViolationError:
                raise ChannelNotFound(str(channel_id)) from None
            created = joined is not None
            if not created:
                joined = await conn.fetchval(
                    "SELECT joined_at FROM channel_members WHERE channel_id = $1 AND user_id = $2",
                    channel_id,
                    user_id,
                )
        return Member(user_id, channel_id, joined), created

    async def members(self, channel_id: uuid.UUID | None) -> list[Member]:
        async with _errors("members"), self.pool.acquire() as conn:
            if channel_id is None:
                rows = await conn.fetch(
                    "SELECT user_id, min(joined_at) AS joined_at FROM channel_members "
                    "GROUP BY user_id ORDER BY 2, 1"
                )
                return [Member(r["user_id"], None, r["joined_at"]) for r in rows]
            exists = "SELECT EXISTS (SELECT 1 FROM channels WHERE id = $1)"
            if not await conn.fetchval(exists, channel_id):
                raise ChannelNotFound(str(channel_id))
            rows = await conn.fetch(
                "SELECT user_id, joined_at FROM channel_members WHERE channel_id = $1 "
                "ORDER BY joined_at, user_id",
                channel_id,
            )
        return [Member(r["user_id"], channel_id, r["joined_at"]) for r in rows]

    async def join_general(self, user_id: uuid.UUID) -> None:
        async with _errors("join general"):
            await self.pool.execute(
                "INSERT INTO channel_members (channel_id, user_id) "
                "SELECT id, $1 FROM channels WHERE name = $2 ON CONFLICT DO NOTHING",
                user_id,
                GENERAL,
            )

    async def ping(self) -> None:
        async with _errors("ping"):
            await self.pool.fetchval("SELECT 1")

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.pool.close(), QUERY_TIMEOUT_SECONDS)
