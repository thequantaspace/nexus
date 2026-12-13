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

import time
from dataclasses import dataclass

from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse
from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from prometheus_client import CONTENT_TYPE_LATEST
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from workspace.config import Config
from workspace.telemetry import Telemetry

SERVICE = "workspace"
UNMATCHED = "unmatched"
ROUTES = (
    ("GET", "/channels"),
    ("POST", "/channels"),
    ("POST", "/channels/{id}/members"),
    ("GET", "/members"),
)
_propagator = TraceContextTextMapPropagator()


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
        if readiness.ready:
            return JSONResponse({"status": "ready"})
        return JSONResponse({"status": "not ready"}, status_code=503)


def create_app(config: Config, telemetry: Telemetry, readiness: Readiness) -> ASGIApp:
    """The service app on the mTLS port: health, readiness and the doc routes (501)."""
    app = _bare_app()
    _add_health(app, readiness)

    async def not_implemented() -> Response:
        return JSONResponse({"error": "not implemented", "service": SERVICE}, status_code=501)

    for method, path in ROUTES:
        app.add_api_route(path, not_implemented, methods=[method], include_in_schema=False)
    return Instrumentation(app, telemetry, config.tenant_name)


def create_admin_app(readiness: Readiness, telemetry: Telemetry) -> FastAPI:
    """The plain admin app: /healthz, /readyz, /metrics, uninstrumented."""
    app = _bare_app()
    _add_health(app, readiness)

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(telemetry.metrics_text(), media_type=CONTENT_TYPE_LATEST)

    return app
