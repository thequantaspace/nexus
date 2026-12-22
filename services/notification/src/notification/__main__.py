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
"""Entry point: two uvicorn servers (mTLS service, plain admin) in one asyncio loop."""

import asyncio
import contextlib
import dataclasses
import functools
import json
import logging
import os
import signal
import ssl
import sys
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

import uvicorn
from starlette.types import ASGIApp, Receive, Scope, Send
from uvicorn.protocols.http.h11_impl import H11Protocol

from notification.app import SERVICE, Readiness, create_admin_app, create_app
from notification.claims import ClaimStore, MemoryClaimStore, RedisClaimStore, connect_redis
from notification.config import BACKEND_REDIS, Config, ConfigError, redis_password
from notification.peer import from_ssl_object
from notification.telemetry import Telemetry

DRAIN_SECONDS = 5
GRACE_SECONDS = 10

log = logging.getLogger(SERVICE)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        entry.update(getattr(record, "fields", {}))
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry)


def configure_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)


class PeerCertProtocol(H11Protocol):
    """Exposes the verified client certificate to the app as scope["tls_client"] (a ClientCert).

    We need this because uvicorn 0.56 puts no peer certificate in the ASGI scope, and the
    the platform wants `tls.client.san` on every span. It relies on uvicorn internals: the
    `H11Protocol.app` attribute and `connection_made`, where the transport's SSL object exists.
    Recheck both whenever we bump uvicorn.
    """

    def connection_made(self, transport) -> None:  # type: ignore[no-untyped-def]
        super().connection_made(transport)
        client = from_ssl_object(transport.get_extra_info("ssl_object"))
        inner = self.app

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            if client:
                scope["tls_client"] = client
            await inner(scope, receive, send)

        self.app = app


class Server(uvicorn.Server):
    """A server that leaves signal handling to the process-level handler."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def _tls_1_3(_config: uvicorn.Config, default: functools.partial) -> ssl.SSLContext:
    context = default()
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    return context


def build_servers(config: Config, service_app: ASGIApp, admin_app: ASGIApp) -> list[Server]:
    common = {"host": "0.0.0.0", "log_config": None, "access_log": False, "lifespan": "off"}  # noqa: S104
    tls_dir = Path(config.tls_dir)
    service = uvicorn.Config(
        service_app,
        port=config.port,
        http=PeerCertProtocol,
        ssl_certfile=str(tls_dir / "tls.crt"),
        ssl_keyfile=str(tls_dir / "tls.key"),
        ssl_ca_certs=str(tls_dir / "ca.crt"),
        ssl_cert_reqs=ssl.CERT_REQUIRED,
        ssl_context_factory=_tls_1_3,
        timeout_graceful_shutdown=GRACE_SECONDS,
        **common,
    )
    admin = uvicorn.Config(
        admin_app, port=config.admin_port, timeout_graceful_shutdown=GRACE_SECONDS, **common
    )
    return [Server(service), Server(admin)]


def store_factory(config: Config, env: Mapping[str, str]) -> Callable[[], ClaimStore]:
    """Checks the store's config now. The store itself is built in the event loop it serves."""
    if config.store_backend == BACKEND_REDIS:
        password = redis_password(env)
        return lambda: connect_redis(config.redis_host, config.redis_port, password, config.tls_dir)
    return MemoryClaimStore


async def run(config: Config, telemetry: Telemetry, new_store: Callable[[], ClaimStore]) -> None:
    readiness = Readiness()
    store = new_store()
    servers = build_servers(
        config,
        create_app(config, telemetry, readiness, store),
        create_admin_app(readiness, telemetry),
    )
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    tasks = [asyncio.create_task(s.serve()) for s in servers]
    while not all(s.started for s in servers):
        if any(t.done() for t in tasks):
            raise RuntimeError("a listener failed to start")
        await asyncio.sleep(0.05)
    readiness.ready = True
    log.info(
        "listening",
        extra={
            "fields": {"service_addr": f":{config.port}", "admin_addr": f":{config.admin_port}"}
        },
    )

    stopper = asyncio.create_task(stop.wait())
    await asyncio.wait([stopper, *tasks], return_when=asyncio.FIRST_COMPLETED)
    readiness.ready = False
    if stop.is_set():
        log.info("shutting down")
        await asyncio.sleep(DRAIN_SECONDS)
    for server in servers:
        server.should_exit = True
    await asyncio.gather(*tasks)
    if isinstance(store, RedisClaimStore):
        await store.client.aclose()
    await asyncio.to_thread(telemetry.shutdown)
    log.info("stopped")


def main() -> int:
    configure_logging()
    try:
        config = Config.from_env(os.environ)
        new_store = store_factory(config, os.environ)
    except ConfigError as err:
        log.error("invalid configuration", extra={"fields": {"error": str(err)}})
        return 1
    log.info("startup config", extra={"fields": {"config": dataclasses.asdict(config)}})
    telemetry = Telemetry(SERVICE, config.tenant_name, config.otlp_endpoint)
    try:
        asyncio.run(run(config, telemetry, new_store))
    except Exception:
        log.exception("fatal")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
