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
"""The two ASGI apps: the mTLS service app and the plain admin app.

The service app holds the workspace API (docs/workspace.md). Every business route verifies the
caller's HS256 JWT first, then joins the caller to #general, then does its work through the
WorkspaceStore interface.
"""

import asyncio
import json
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from prometheus_client import CONTENT_TYPE_LATEST
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from workspace import jwt
from workspace.config import Config
from workspace.store import (
    Channel,
    ChannelNotFound,
    Member,
    NameTaken,
    StoreUnavailable,
    WorkspaceStore,
)
from workspace.telemetry import Telemetry

SERVICE = "workspace"
SERVICE_HEADER = (b"x-nexus-service", SERVICE.encode())
UNMATCHED = "unmatched"
CHANNEL_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,79}$")
MAX_TOPIC_LENGTH = 250
MAX_BODY_BYTES = 16 * 1024
READY_PING_SECONDS = 1.0
# Users already joined to #general by this process. Bounded, so a flood of new subjects costs
# only extra upserts, never memory.
MAX_JOINED_CACHE = 10_000
_propagator = TraceContextTextMapPropagator()


@dataclass
class Readiness:
    """Ready once the listeners are up; /readyz also pings the store, with a 1 s limit."""

    ready: bool = False
    store: WorkspaceStore | None = None

    async def check(self) -> bool:
        if not self.ready:
            return False
        if self.store is None:
            return True
        try:
            await asyncio.wait_for(self.store.ping(), READY_PING_SECONDS)
        except StoreUnavailable, TimeoutError:
            return False
        return True


class ApiError(Exception):
    def __init__(self, status: int, code: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.headers = headers


def _error(status: int, code: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status, headers=headers)


class Instrumentation:
    """One span, both metrics and the X-Nexus-Service header per request. Service app only."""

    def __init__(self, app: ASGIApp, telemetry: Telemetry, tenant: str) -> None:
        self.app = app
        self.telemetry = telemetry
        self.tenant = tenant

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = scope["method"]
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        status = 500

        async def capture(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                # The routing proof (Addendum A.1): every answer on 8443 names its service,
                # the framework's own 404 and 405 included.
                message = {**message, "headers": [*message.get("headers", []), SERVICE_HEADER]}
            await send(message)

        start = time.perf_counter()
        with self.telemetry.tracer.start_as_current_span(
            method,
            context=_propagator.extract(headers),
            kind=SpanKind.SERVER,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            try:
                await self.app(scope, receive, capture)
            finally:
                route = getattr(scope.get("route"), "path", UNMATCHED)
                span.update_name(f"{method} {route}")
                span.set_attribute("http.request.method", method)
                span.set_attribute("http.route", route)
                span.set_attribute("http.response.status_code", status)
                san = scope.get("tls_client_san")
                if san:
                    span.set_attribute("tls.client.san", san)
                if status >= 500:
                    span.set_status(Status(StatusCode.ERROR))
                self.telemetry.requests.labels(self.tenant, method, route, str(status)).inc()
                self.telemetry.duration.labels(self.tenant, method, route).observe(
                    time.perf_counter() - start
                )


def _bare_app() -> FastAPI:
    return FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


def _add_health(app: FastAPI, readiness: Readiness) -> None:
    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> Response:
        if await readiness.check():
            return JSONResponse({"status": "ready"})
        return JSONResponse({"status": "not ready"}, status_code=503)


def _time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _channel(c: Channel) -> dict[str, object]:
    return {
        "id": str(c.id),
        "name": c.name,
        "topic": c.topic,
        "createdBy": None if c.created_by is None else str(c.created_by),
        "createdAt": _time(c.created_at),
    }


def _member(m: Member) -> dict[str, object]:
    out: dict[str, object] = {"userId": str(m.user_id)}
    if m.channel_id is not None:
        out["channelId"] = str(m.channel_id)
    out["joinedAt"] = _time(m.joined_at)
    return out


def _uuid(raw: object, missing: ApiError) -> uuid.UUID:
    if not isinstance(raw, str):
        raise missing
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise missing from None


async def _json_body(request: Request, *, optional: bool = False) -> dict:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise ApiError(400, "invalid_request")
    if not body.strip() and optional:
        return {}
    try:
        value = json.loads(body)
    except ValueError:
        raise ApiError(400, "invalid_request") from None
    if not isinstance(value, dict):
        raise ApiError(400, "invalid_request")
    return value


@dataclass
class Api:
    config: Config
    store: WorkspaceStore
    joined: set[uuid.UUID] = field(default_factory=set)

    async def caller(self, request: Request) -> jwt.Claims:
        """Verifies the bearer token and joins the caller to #general. Raises ApiError 401."""
        span = trace.get_current_span()
        try:
            token = jwt.bearer_token(request.headers.get("authorization"))
            claims = jwt.verify(token, self.config.jwt_secret, self.config.tenant_name)
        except jwt.InvalidToken as err:
            span.set_attribute("auth_outcome", err.reason)
            raise ApiError(401, "unauthorized", {"WWW-Authenticate": "Bearer"}) from None
        span.set_attribute("auth_outcome", "ok")
        if claims.sub not in self.joined:
            await self.store.join_general(claims.sub)
            if len(self.joined) >= MAX_JOINED_CACHE:
                self.joined.clear()
            self.joined.add(claims.sub)
        return claims

    async def create_channel(self, request: Request) -> Response:
        claims = await self.caller(request)
        body = await _json_body(request)
        name, topic = body.get("name"), body.get("topic")
        if not isinstance(name, str) or not CHANNEL_NAME.match(name):
            raise ApiError(400, "invalid_request")
        if topic is not None and (not isinstance(topic, str) or len(topic) > MAX_TOPIC_LENGTH):
            raise ApiError(400, "invalid_request")
        try:
            channel = await self.store.create_channel(name, topic, claims.sub)
        except NameTaken:
            raise ApiError(409, "name_taken") from None
        return JSONResponse(_channel(channel), status_code=201)

    async def list_channels(self, request: Request) -> Response:
        await self.caller(request)
        return JSONResponse({"channels": [_channel(c) for c in await self.store.list_channels()]})

    async def join(self, request: Request) -> Response:
        claims = await self.caller(request)
        not_found = ApiError(404, "channel_not_found")
        channel_id = _uuid(request.path_params["id"], not_found)
        body = await _json_body(request, optional=True)
        user_id = claims.sub
        if body.get("userId") is not None:
            user_id = _uuid(body["userId"], ApiError(400, "invalid_request"))
        try:
            member, created = await self.store.join(channel_id, user_id)
        except ChannelNotFound:
            raise not_found from None
        return JSONResponse(_member(member), status_code=201 if created else 200)

    async def members(self, request: Request) -> Response:
        await self.caller(request)
        raw = request.query_params.get("channelId")
        channel_id = None
        if raw is not None:
            channel_id = _uuid(raw, ApiError(404, "channel_not_found"))
        try:
            found = await self.store.members(channel_id)
        except ChannelNotFound:
            raise ApiError(404, "channel_not_found") from None
        return JSONResponse({"members": [_member(m) for m in found]})


Handler = Callable[[Request], Awaitable[Response]]


def create_app(
    config: Config, telemetry: Telemetry, readiness: Readiness, store: WorkspaceStore
) -> ASGIApp:
    """The service app on the mTLS port: health, readiness and the workspace API."""
    app = _bare_app()
    _add_health(app, readiness)
    api = Api(config, store)
    routes: tuple[tuple[str, str, Handler], ...] = (
        ("GET", "/channels", api.list_channels),
        ("POST", "/channels", api.create_channel),
        ("POST", "/channels/{id}/members", api.join),
        ("GET", "/members", api.members),
    )
    for method, path, handler in routes:
        app.add_api_route(path, handler, methods=[method], include_in_schema=False)

    @app.exception_handler(ApiError)
    async def api_error(_request: Request, err: ApiError) -> Response:
        return _error(err.status, err.code, err.headers)

    @app.exception_handler(StoreUnavailable)
    async def store_unavailable(_request: Request, err: StoreUnavailable) -> Response:
        # The message is an SQLSTATE or an error class, never data.
        trace.get_current_span().set_attribute("store.error", str(err))
        return _error(503, "unavailable")

    @app.exception_handler(HTTPException)
    async def http_error(_request: Request, err: HTTPException) -> Response:
        codes = {404: "not_found", 405: "method_not_allowed"}
        return _error(err.status_code, codes.get(err.status_code, "invalid_request"), err.headers)

    return Instrumentation(app, telemetry, config.tenant_name)


def create_admin_app(readiness: Readiness, telemetry: Telemetry) -> FastAPI:
    """The plain admin app: /healthz, /readyz, /metrics, uninstrumented."""
    app = _bare_app()
    _add_health(app, readiness)

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(telemetry.metrics_text(), media_type=CONTENT_TYPE_LATEST)

    return app
