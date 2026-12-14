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
"""The two ASGI apps: the mTLS service app and the plain admin app."""

import logging
import time
from dataclasses import dataclass
from email.message import EmailMessage

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from prometheus_client import CONTENT_TYPE_LATEST
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from notification.config import Config
from notification.mailer import SEND_ERRORS, Mailer, SmtpMailer
from notification.telemetry import Telemetry
from notification.welcome import (
    InvalidRequest,
    KeyLocks,
    SentKeys,
    build_message,
    key_hash,
    parse_idempotency_key,
    parse_welcome,
)

SERVICE = "notification"
UNMATCHED = "unmatched"
# A valid welcome body is under 5 KiB; this only bounds what we read before parsing.
MAX_BODY_BYTES = 64 * 1024
_propagator = TraceContextTextMapPropagator()
log = logging.getLogger(SERVICE)


@dataclass
class Readiness:
    ready: bool = False


class Instrumentation:
    """One server span and both metrics per request. Wraps the service app only."""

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
                client = scope.get("tls_client")
                san = client.first_san if client else None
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
        if readiness.ready:
            return JSONResponse({"status": "ready"})
        return JSONResponse({"status": "not ready"}, status_code=503)


async def _read_body(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise InvalidRequest("body too large")
    return bytes(body)


class Welcome:
    """POST /welcome, the inviteAdmin hook of the onboarding contract (version 1).

    Outcomes: 202 sent, 200 duplicate, 502 smtp_unavailable, 403 forbidden_client and
    400 invalid_request. A key is recorded only after SMTP accepts the message, and requests
    with the same key run one at a time, so a retry after a failure sends again and a
    concurrent retry of a success doesn't.
    """

    def __init__(
        self, config: Config, telemetry: Telemetry, mailer: Mailer, sent_keys: SentKeys
    ) -> None:
        self.config = config
        self.telemetry = telemetry
        self.mailer = mailer
        self.sent_keys = sent_keys
        self.locks = KeyLocks()

    async def __call__(self, request: Request) -> Response:
        raw_key = request.headers.get("idempotency-key")
        outcome, response = await self._handle(request)
        tenant = self.config.tenant_name
        span = trace.get_current_span()
        span.set_attribute("tenant", tenant)
        span.set_attribute("outcome", outcome)
        log.info(
            "welcome",
            extra={
                "fields": {
                    "tenant": tenant,
                    "key_hash": key_hash(raw_key) if raw_key is not None else None,
                    "result": outcome,
                }
            },
        )
        return response

    async def _handle(self, request: Request) -> tuple[str, Response]:
        client = request.scope.get("tls_client")
        if client is None or not client.internal(self.config.internal_clients):
            return "forbidden_client", JSONResponse({"error": "forbidden_client"}, 403)
        try:
            key = parse_idempotency_key(request.headers.getlist("idempotency-key"))
            welcome = parse_welcome(await _read_body(request))
            message = build_message(welcome, key, self.config.product_name, self.config.mail_from)
        except ValueError:  # InvalidRequest, or a header EmailMessage refuses
            return "invalid_request", JSONResponse({"error": "invalid_request"}, 400)

        async with self.locks.hold(key):
            if self.sent_keys.contains(key):
                self._count("duplicate")
                return "duplicate", JSONResponse({"status": "duplicate"}, 200)
            if not await self._send(message):
                self._count("failed")
                return "smtp_unavailable", JSONResponse({"error": "smtp_unavailable"}, 502)
            self.sent_keys.add(key)
            self._count("sent")
            return "sent", JSONResponse({"status": "sent"}, 202)

    async def _send(self, message: EmailMessage) -> bool:
        # The SMTP error may name the recipient, so it is neither recorded nor logged.
        with self.telemetry.tracer.start_as_current_span(
            "smtp.send", record_exception=False, set_status_on_exception=False
        ) as span:
            span.set_attribute("tenant", self.config.tenant_name)
            try:
                await self.mailer.send(message)
            except SEND_ERRORS:
                span.set_attribute("result", "failed")
                span.set_status(Status(StatusCode.ERROR))
                return False
            span.set_attribute("result", "sent")
            return True

    def _count(self, result: str) -> None:
        self.telemetry.emails.labels(self.config.tenant_name, "welcome", result).inc()


def create_app(
    config: Config,
    telemetry: Telemetry,
    readiness: Readiness,
    mailer: Mailer | None = None,
    sent_keys: SentKeys | None = None,
) -> ASGIApp:
    """The service app on the mTLS port: health, readiness, /welcome and /notify (501)."""
    app = _bare_app()
    _add_health(app, readiness)

    async def not_implemented() -> Response:
        return JSONResponse({"error": "not implemented", "service": SERVICE}, status_code=501)

    welcome = Welcome(
        config,
        telemetry,
        mailer if mailer is not None else SmtpMailer(config.smtp_host, config.smtp_port),
        sent_keys if sent_keys is not None else SentKeys(),
    )
    app.add_api_route("/notify", not_implemented, methods=["POST"], include_in_schema=False)

    async def welcome_route(request: Request) -> Response:
        return await welcome(request)

    app.add_api_route("/welcome", welcome_route, methods=["POST"], include_in_schema=False)
    return Instrumentation(app, telemetry, config.tenant_name)


def create_admin_app(readiness: Readiness, telemetry: Telemetry) -> FastAPI:
    """The plain admin app: /healthz, /readyz, /metrics, uninstrumented."""
    app = _bare_app()
    _add_health(app, readiness)

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(telemetry.metrics_text(), media_type=CONTENT_TYPE_LATEST)

    return app
