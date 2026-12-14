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
"""Prometheus registry and OpenTelemetry tracer provider, built once at startup."""

import prometheus_client
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter
from prometheus_client import CollectorRegistry, Counter, Histogram

BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5)
EXPORT_TIMEOUT_SECONDS = 3


class Telemetry:
    """Custom registry (no process/platform/gc collectors) plus a tracer provider.

    Pass `span_exporter` to export synchronously to it (tests); otherwise spans
    are batched to the OTLP/HTTP collector, which may be unreachable.
    """

    def __init__(
        self,
        service: str,
        tenant: str,
        otlp_endpoint: str,
        span_exporter: SpanExporter | None = None,
    ) -> None:
        # Keeps the exposition to the families we declare, with no _created series.
        prometheus_client.disable_created_metrics()
        self.registry = CollectorRegistry()
        self.requests = Counter(
            "http_requests",
            "HTTP requests served on the service port.",
            ["tenant", "method", "route", "code"],
            registry=self.registry,
        )
        self.duration = Histogram(
            "http_request_duration_seconds",
            "HTTP request duration on the service port.",
            ["tenant", "method", "route"],
            buckets=BUCKETS,
            registry=self.registry,
        )
        self.emails = Counter(
            "nexus_notification_emails",
            "Emails handled, by kind and result (sent, duplicate or failed).",
            ["tenant", "kind", "result"],
            registry=self.registry,
        )
        self.provider = TracerProvider(
            resource=Resource.create({"service.name": service, "tenant": tenant})
        )
        if span_exporter is None:
            exporter = OTLPSpanExporter(
                endpoint=f"{otlp_endpoint.rstrip('/')}/v1/traces",
                timeout=EXPORT_TIMEOUT_SECONDS,
            )
            self.provider.add_span_processor(BatchSpanProcessor(exporter))
        else:
            self.provider.add_span_processor(SimpleSpanProcessor(span_exporter))
        self.tracer = self.provider.get_tracer(service)

    def metrics_text(self) -> bytes:
        return prometheus_client.generate_latest(self.registry)

    def shutdown(self) -> None:
        """Flush pending spans. Export failures are logged by the SDK, never raised."""
        self.provider.shutdown()
