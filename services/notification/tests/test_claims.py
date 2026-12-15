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
"""The ClaimStore contract, run against the memory store, the Redis store on a fake client, and
the Redis store on a real Redis when NOTIFICATION_TEST_REDIS_URL names one (a plain redis://
URL; the TLS settings are the chart's business)."""

import asyncio
import os
import uuid

import pytest
import redis.asyncio as redis

from notification.claims import (
    IN_FLIGHT_TTL_SECONDS,
    SENT_TTL_SECONDS,
    Claim,
    MemoryClaimStore,
    RedisClaimStore,
    redis_key,
)

REDIS_URL = os.environ.get("NOTIFICATION_TEST_REDIS_URL", "")


class FakeRedis:
    """The four redis.asyncio commands RedisClaimStore uses, with Redis's SET NX EX semantics.
    It records each key's TTL instead of expiring it."""

    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}
        self.ttls: dict[str, int] = {}

    async def set(self, name, value, ex=None, nx=False):
        if nx and name in self.values:
            return None
        self.values[name] = value.encode()
        self.ttls[name] = ex
        return True

    async def get(self, name):
        return self.values.get(name)

    async def delete(self, *names):
        found = [n for n in names if self.values.pop(n, None) is not None]
        return len(found)

    async def ttl(self, name):
        return self.ttls.get(name, -2)

    async def aclose(self):
        pass


BACKENDS = [
    "memory",
    "fake-redis",
    pytest.param(
        "redis",
        marks=pytest.mark.skipif(not REDIS_URL, reason="NOTIFICATION_TEST_REDIS_URL is not set"),
    ),
]


def run_with(backend, check):
    async def go():
        if backend == "memory":
            await check(MemoryClaimStore(), None)
            return
        client = FakeRedis() if backend == "fake-redis" else redis.from_url(REDIS_URL)
        try:
            await check(RedisClaimStore(client), client)
        finally:
            await client.aclose()

    asyncio.run(go())


def fresh_key():
    return f"tlm-invite-{uuid.uuid4()}-0123456789abcdef"


@pytest.mark.parametrize("backend", BACKENDS)
def test_first_claim_wins_and_others_see_in_flight(backend):
    async def check(store, _client):
        key = fresh_key()
        assert await store.state(key) is None
        assert await store.claim(key) is Claim.CLAIMED
        assert await store.claim(key) is Claim.IN_FLIGHT
        assert await store.state(key) is Claim.IN_FLIGHT

    run_with(backend, check)


@pytest.mark.parametrize("backend", BACKENDS)
def test_concurrent_claims_have_one_winner(backend):
    async def check(store, _client):
        key = fresh_key()
        claims = await asyncio.gather(*(store.claim(key) for _ in range(10)))
        assert claims.count(Claim.CLAIMED) == 1
        assert claims.count(Claim.IN_FLIGHT) == 9

    run_with(backend, check)


@pytest.mark.parametrize("backend", BACKENDS)
def test_sent_is_reported_to_every_later_claim(backend):
    async def check(store, _client):
        key = fresh_key()
        await store.claim(key)
        await store.mark_sent(key)
        assert await store.claim(key) is Claim.SENT
        assert await store.state(key) is Claim.SENT

    run_with(backend, check)


@pytest.mark.parametrize("backend", BACKENDS)
def test_release_lets_the_next_claim_win(backend):
    async def check(store, _client):
        key = fresh_key()
        await store.claim(key)
        await store.release(key)
        assert await store.state(key) is None
        assert await store.claim(key) is Claim.CLAIMED

    run_with(backend, check)


@pytest.mark.parametrize("backend", ["fake-redis", BACKENDS[2]])
def test_redis_keys_and_ttls(backend):
    async def check(store, client):
        key = fresh_key()
        await store.claim(key)
        assert 0 < await client.ttl(redis_key(key)) <= IN_FLIGHT_TTL_SECONDS
        await store.mark_sent(key)
        assert IN_FLIGHT_TTL_SECONDS < await client.ttl(redis_key(key)) <= SENT_TTL_SECONDS
        assert await client.get(f"notification:welcome:{key}") == b"sent"

    run_with(backend, check)
