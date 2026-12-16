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
"""The WorkspaceStore contract, run against MemoryStore and, when configured, a real Postgres.

Set WORKSPACE_TEST_PG_HOST, _PORT, _DATABASE, _USER, _PASSWORD (and _SSLMODE, default disable)
to run it against a throwaway database; WORKSPACE_TEST_PG_REQUIRED=1 makes a missing one fail.
Each Postgres run drops and recreates the schema, so never point it at a tenant's database.
"""

import asyncio
import os
import uuid

import pytest

from workspace.config import Database
from workspace.store import GENERAL, ChannelNotFound, MemoryStore, NameTaken

PG = {k: os.environ.get(f"WORKSPACE_TEST_PG_{k}") for k in ("HOST", "PORT", "DATABASE", "USER")}


async def _postgres():
    from workspace.postgres import PostgresStore, migrate

    db = Database(
        host=PG["HOST"],
        port=int(PG["PORT"] or 5432),
        name=PG["DATABASE"],
        user=PG["USER"],
        password=os.environ.get("WORKSPACE_TEST_PG_PASSWORD", ""),
        sslmode=os.environ.get("WORKSPACE_TEST_PG_SSLMODE", "disable"),
    )
    store = await PostgresStore.open(db)
    async with store.pool.acquire() as conn:
        await conn.execute("DROP TABLE IF EXISTS channel_members, channels, schema_migrations")
        assert await migrate(conn) == ["0001_channels"]
        assert await migrate(conn) == [], "a second run applies nothing"
    return store


def _backends():
    yield "memory"
    if all(PG.values()):
        yield "postgres"
    elif os.environ.get("WORKSPACE_TEST_PG_REQUIRED") == "1":
        pytest.fail("WORKSPACE_TEST_PG_REQUIRED=1 but WORKSPACE_TEST_PG_* is incomplete")


@pytest.fixture(params=list(_backends()))
def run(request):
    """Runs one coroutine function against a fresh store on its own event loop."""

    def go(test):
        async def body():
            store = MemoryStore() if request.param == "memory" else await _postgres()
            try:
                await test(store)
            finally:
                await store.close()

        asyncio.run(body())

    return go


def test_general_is_seeded(run):
    async def test(store):
        (general,) = await store.list_channels()
        assert general.name == GENERAL and general.created_by is None

    run(test)


def test_create_joins_creator_and_names_are_unique(run):
    async def test(store):
        alice = uuid.uuid4()
        launch = await store.create_channel("launch", None, alice)
        assert (launch.name, launch.topic, launch.created_by) == ("launch", None, alice)
        with pytest.raises(NameTaken):
            await store.create_channel("launch", "again", uuid.uuid4())
        assert [c.name for c in await store.list_channels()] == ["general", "launch"]
        (member,) = await store.members(launch.id)
        assert (member.user_id, member.channel_id) == (alice, launch.id)

    run(test)


def test_join_is_idempotent(run):
    async def test(store):
        launch = await store.create_channel("launch", "Ship it", uuid.uuid4())
        bob = uuid.uuid4()
        first, created = await store.join(launch.id, bob)
        again, created_again = await store.join(launch.id, bob)
        assert (created, created_again) == (True, False)
        assert first.joined_at == again.joined_at
        assert len(await store.members(launch.id)) == 2

    run(test)


def test_unknown_channel(run):
    async def test(store):
        with pytest.raises(ChannelNotFound):
            await store.join(uuid.uuid4(), uuid.uuid4())
        with pytest.raises(ChannelNotFound):
            await store.members(uuid.uuid4())

    run(test)


def test_join_general_and_workspace_members(run):
    async def test(store):
        alice, bob = uuid.uuid4(), uuid.uuid4()
        await store.join_general(alice)
        await store.join_general(alice)
        launch = await store.create_channel("launch", None, bob)
        await store.join(launch.id, alice)
        everyone = await store.members(None)
        assert sorted(m.user_id for m in everyone) == sorted([alice, bob])
        assert all(m.channel_id is None for m in everyone)
        general = next(c for c in await store.list_channels() if c.name == GENERAL)
        assert [m.user_id for m in await store.members(general.id)] == [alice]
        await store.ping()

    run(test)
