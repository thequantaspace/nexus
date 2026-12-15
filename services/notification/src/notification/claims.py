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
"""The welcome claims in the tenant's Redis, shared by every notification replica.

A key holds `in-flight` while one replica sends, and `sent` once the mail server accepted the
message. Redis is the only record: a replica that can't reach it never sends.
"""

import contextlib
import enum
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Protocol

import redis.asyncio as redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

KEY_PREFIX = "notification:welcome:"
IN_FLIGHT = "in-flight"
SENT = "sent"
# Longer than the 72 h life of a setup link, so a replay within the link's life never resends.
SENT_TTL_SECONDS = 7 * 24 * 60 * 60
# Short, so a replica that dies mid-send blocks retries for two minutes, not for days. It still
# outlasts the slowest send: each SMTP socket operation has a 5 s timeout.
IN_FLIGHT_TTL_SECONDS = 120
# Each Redis call, the connect included, gives up after 1 s, and a broken pooled connection gets
# one retry. A Redis that is down costs a request about 2 s of the operator's 10 s.
REDIS_TIMEOUT_SECONDS = 1.0
REDIS_RETRIES = 1


class StoreUnavailable(Exception):
    """Redis didn't answer. The message never holds a key or a Redis error."""


class Claim(enum.Enum):
    CLAIMED = "claimed"  # We hold the key and may send.
    IN_FLIGHT = "in-flight"  # Another request holds the key and is sending.
    SENT = "sent"  # The key was sent.


def redis_key(idempotency_key: str) -> str:
    return KEY_PREFIX + idempotency_key


class ClaimStore(Protocol):
    """Where the welcome claims live. Redis in a tenant, memory in unit tests."""

    async def claim(self, key: str) -> Claim:
        """Take the key as in-flight if nobody holds it, or report who does."""
        ...

    async def state(self, key: str) -> Claim | None:
        """The key's state, or None when nobody holds it."""
        ...

    async def mark_sent(self, key: str) -> None:
        """Record that the mail server accepted the message, for SENT_TTL_SECONDS."""
        ...

    async def release(self, key: str) -> None:
        """Drop our in-flight claim after a failed send, so a retry can send."""
        ...


class MemoryClaimStore:
    """One process's claims, for unit tests and STORE_BACKEND=memory. The clock is monotonic
    and injectable."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._values: dict[str, tuple[str, float]] = {}

    def _get(self, key: str) -> str | None:
        entry = self._values.get(key)
        if entry is None:
            return None
        value, expires = entry
        if self.clock() >= expires:
            del self._values[key]
            return None
        return value

    def _set(self, key: str, value: str, ttl: float) -> None:
        self._values[key] = (value, self.clock() + ttl)

    async def claim(self, key: str) -> Claim:
        value = self._get(key)
        if value is None:
            self._set(key, IN_FLIGHT, IN_FLIGHT_TTL_SECONDS)
            return Claim.CLAIMED
        return _claim_of(value)

    async def state(self, key: str) -> Claim | None:
        value = self._get(key)
        return None if value is None else _claim_of(value)

    async def mark_sent(self, key: str) -> None:
        self._set(key, SENT, SENT_TTL_SECONDS)

    async def release(self, key: str) -> None:
        self._values.pop(key, None)


class RedisClaimStore:
    """The claims in the tenant's Redis, under notification:welcome:<Idempotency-Key>."""

    def __init__(self, client: redis.Redis) -> None:
        self.client = client

    async def claim(self, key: str) -> Claim:
        name = redis_key(key)
        async with _unavailable():
            if await self.client.set(name, IN_FLIGHT, ex=IN_FLIGHT_TTL_SECONDS, nx=True):
                return Claim.CLAIMED
            value = await self.client.get(name)
        if value is None:
            # The holder released, or its claim expired, between our two calls: try again.
            return await self.claim(key)
        return _claim_of(_text(value))

    async def state(self, key: str) -> Claim | None:
        async with _unavailable():
            value = await self.client.get(redis_key(key))
        return None if value is None else _claim_of(_text(value))

    async def mark_sent(self, key: str) -> None:
        async with _unavailable():
            await self.client.set(redis_key(key), SENT, ex=SENT_TTL_SECONDS)

    async def release(self, key: str) -> None:
        async with _unavailable():
            await self.client.delete(redis_key(key))


@contextlib.asynccontextmanager
async def _unavailable() -> AsyncIterator[None]:
    """Any Redis or socket failure becomes StoreUnavailable, which holds neither key nor error."""
    try:
        yield
    except redis.RedisError, OSError, TimeoutError:
        raise StoreUnavailable("redis unavailable") from None


def _claim_of(value: str) -> Claim:
    return Claim.SENT if value == SENT else Claim.IN_FLIGHT


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value


def connect_redis(host: str, port: int, password: str, tls_dir: str) -> RedisClaimStore:
    """A store on the tenant's Redis. The redis chart serves TLS only and requires a client
    certificate that chains to the tenant CA, so we show our own service certificate. Nothing
    connects until the first command."""
    tls = Path(tls_dir)
    client = redis.Redis(
        host=host,
        port=port,
        password=password,
        ssl=True,
        ssl_certfile=str(tls / "tls.crt"),
        ssl_keyfile=str(tls / "tls.key"),
        ssl_ca_certs=str(tls / "ca.crt"),
        ssl_check_hostname=True,
        socket_timeout=REDIS_TIMEOUT_SECONDS,
        socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
        retry=Retry(NoBackoff(), REDIS_RETRIES),
    )
    return RedisClaimStore(client)
