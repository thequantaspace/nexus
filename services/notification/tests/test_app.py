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

import json

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from notification.app import SERVICE, Readiness, create_admin_app, create_app
from notification.claims import MemoryClaimStore
from notification.config import Config, ConfigError, redis_password
from notification.peer import ClientCert
from notification.telemetry import Telemetry


@pytest.fixture
def exporter():
    return InMemorySpanExporter()


@pytest.fixture
def readiness():
    return Readiness()


@pytest.fixture
def telemetry(exporter):
    return Telemetry(SERVICE, "t1", "http://127.0.0.1:1", span_exporter=exporter)


@pytest.fixture
def service(telemetry, readiness):
    return TestClient(
        create_app(Config(tenant_name="t1"), telemetry, readiness, MemoryClaimStore())
    )


@pytest.fixture
def admin(telemetry, readiness):
    return TestClient(create_admin_app(readiness, telemetry))


def test_admin_healthz_ok(admin):
    response = admin.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readyz_follows_readiness(admin, readiness):
    assert admin.get("/readyz").status_code == 503
    readiness.ready = True
    response = admin.get("/readyz")
    assert (response.status_code, response.json()) == (200, {"status": "ready"})
    readiness.ready = False
    assert admin.get("/readyz").status_code == 503


def test_service_port_serves_health_too(service, readiness):
    assert service.get("/healthz").status_code == 200
    assert service.get("/readyz").status_code == 503
    readiness.ready = True
    assert service.get("/readyz").status_code == 200


def test_metrics_carry_tenant_and_route_template(service, admin):
    admin.get("/healthz")
    assert service.get("/welcome").status_code == 405
    assert service.post("/welcome").status_code == 403
    assert service.get("/nope").status_code == 404
    body = admin.get("/metrics").text
    samples = [line for line in body.splitlines() if line and not line.startswith("#")]
    assert samples
    assert all('tenant="t1"' in line for line in samples)
    counted = [line for line in samples if line.startswith("http_requests_total{")]
    assert len(counted) == 3  # 405, 403 and 404; /healthz on the admin port is not counted
    expected = 'http_requests_total{code="403",method="POST",'
    expected += 'route="/welcome",tenant="t1"} 1.0'
    assert expected in counted
    assert 'route="unmatched"' in body
    assert "/nope" not in body
    assert 'route="/healthz"' not in body  # the admin port is not measured
    families = {line.split()[2] for line in body.splitlines() if line.startswith("# TYPE")}
    assert families == {
        "http_requests_total",
        "http_request_duration_seconds",
        "nexus_notification_emails_total",
    }
    assert "service=" not in body


def test_one_span_per_request_with_resource(service, exporter):
    traceparent = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    service.post("/welcome", headers={"traceparent": traceparent})
    (span,) = [s for s in exporter.get_finished_spans() if s.name == "POST /welcome"]
    assert span.resource.attributes["tenant"] == "t1"
    assert span.resource.attributes["service.name"] == SERVICE
    assert span.attributes["http.request.method"] == "POST"
    assert span.attributes["http.route"] == "/welcome"
    assert span.attributes["http.response.status_code"] == 403
    assert span.context.trace_id == int("0af7651916cd43dd8448eb211c80319c", 16)
    assert span.parent.span_id == int("b7ad6b7169203331", 16)


@pytest.mark.parametrize(
    ("method", "path", "code"),
    [
        ("POST", "/notify", 404),
        ("GET", "/notify", 404),
        ("PUT", "/welcome", 405),
        ("GET", "/nope", 404),
        ("POST", "/welcome", 403),
        ("GET", "/healthz", 200),
    ],
)
def test_every_service_answer_names_the_service(service, method, path, code):
    # POST /notify is removed (owner default QA3): it answers the framework's 404, never 501.
    response = service.request(method, path)
    assert response.status_code == code
    assert response.headers["x-nexus-service"] == SERVICE
    if code in (404, 405):
        assert response.json() == {"error": {404: "not_found", 405: "method_not_allowed"}[code]}


def test_admin_port_does_not_send_the_header(admin):
    assert "x-nexus-service" not in admin.get("/healthz").headers


def test_unknown_path_is_404_on_both_ports(service, admin):
    assert service.get("/nope").status_code == 404
    assert admin.get("/nope").status_code == 404
    assert admin.get("/notify").status_code == 404


def test_server_error_marks_span_and_metrics(telemetry, readiness, exporter):
    app = create_app(Config(tenant_name="t1"), telemetry, readiness, MemoryClaimStore())
    app.app.add_api_route("/boom", lambda: 1 / 0, methods=["GET"])
    client = TestClient(app, raise_server_exceptions=False)
    assert client.get("/boom").status_code == 500
    (span,) = exporter.get_finished_spans()
    assert span.status.status_code.name == "ERROR"
    assert span.attributes["http.route"] == "/boom"


def test_client_san_is_recorded_when_the_transport_provides_it(telemetry, readiness, exporter):
    import asyncio

    app = create_app(Config(tenant_name="t1"), telemetry, readiness, MemoryClaimStore())
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/welcome",
        "raw_path": b"/welcome",
        "query_string": b"",
        "headers": [],
        "scheme": "https",
        "tls_client": ClientCert(sans=(("DNS", "auth"), ("URI", "spiffe://x")), client_auth=True),
    }
    asyncio.run(app(scope, receive, send))
    (span,) = exporter.get_finished_spans()
    assert span.attributes["tls.client.san"] == "auth"


def test_config_defaults():
    config = Config.from_env({"TENANT_NAME": "t1"})
    assert config == Config(tenant_name="t1")
    assert (config.port, config.admin_port, config.tls_dir) == (8443, 9090, "/etc/nexus/tls")
    assert config.otlp_endpoint == "http://otel-collector:4318"
    assert config.smtp_host == "mailpit.platform-mail.svc.cluster.local."
    assert config.smtp_port == 1025
    # An absolute name never walks the pod's DNS search list (ndots:5).
    assert config.smtp_host.endswith(".")
    assert (config.product_name, config.mail_from) == ("Nexus", "no-reply@example.com")
    assert config.internal_clients == ()
    assert (config.store_backend, config.redis_host, config.redis_port) == ("memory", "redis", 6379)
    json.dumps(config.__dict__)


@pytest.mark.parametrize("tenant", [None, "", "T1", "-a", "a-", "a_b", "a.b", "x" * 57])
def test_invalid_tenant_is_an_error(tenant):
    env = {} if tenant is None else {"TENANT_NAME": tenant}
    with pytest.raises(ConfigError):
        Config.from_env(env)


def test_max_length_tenant_and_overrides():
    config = Config.from_env(
        {
            "TENANT_NAME": "x" * 56,
            "PORT": "1234",
            "ADMIN_PORT": "5678",
            "TLS_DIR": "/tls",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318",
            "SMTP_HOST": "mailpit",
            "SMTP_PORT": "2525",
            "PRODUCT_NAME": "Acme Chat",
            "MAIL_FROM": "hello@mail.example.com",
            "INTERNAL_CLIENTS": " tlm-tenant-operator.tlm-system.svc, ,probe ,",
            "STORE_BACKEND": "redis",
            "REDIS_HOST": "redis-alt",
            "REDIS_PORT": "6380",
        }
    )
    assert (config.store_backend, config.redis_host, config.redis_port) == (
        "redis",
        "redis-alt",
        6380,
    )
    assert (config.port, config.admin_port, config.tls_dir) == (1234, 5678, "/tls")
    assert (config.smtp_host, config.smtp_port) == ("mailpit", 2525)
    assert (config.product_name, config.mail_from) == ("Acme Chat", "hello@mail.example.com")
    assert config.internal_clients == ("tlm-tenant-operator.tlm-system.svc", "probe")


def test_unknown_store_backend_is_an_error():
    with pytest.raises(ConfigError):
        Config.from_env({"TENANT_NAME": "t1", "STORE_BACKEND": "postgres"})


def test_redis_password_is_required_and_never_in_config():
    with pytest.raises(ConfigError):
        redis_password({})
    env = {"TENANT_NAME": "t1", "STORE_BACKEND": "redis", "REDIS_PASSWORD": "pw-value-123"}
    assert redis_password(env) == "pw-value-123"
    assert "pw-value-123" not in json.dumps(Config.from_env(env).__dict__)


@pytest.mark.parametrize("name", ["PORT", "ADMIN_PORT", "SMTP_PORT", "REDIS_PORT"])
@pytest.mark.parametrize("value", ["abc", "0", "70000"])
def test_invalid_ports_are_errors(name, value):
    with pytest.raises(ConfigError):
        Config.from_env({"TENANT_NAME": "t1", name: value})


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MAIL_FROM", "no-at-sign"),
        ("MAIL_FROM", "a@b@c"),
        ("MAIL_FROM", "a b@example.com"),
        ("PRODUCT_NAME", "two\nlines"),
        ("PRODUCT_NAME", "x" * 65),
    ],
)
def test_invalid_mail_settings_are_errors(name, value):
    with pytest.raises(ConfigError):
        Config.from_env({"TENANT_NAME": "t1", name: value})
