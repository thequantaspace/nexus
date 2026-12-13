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

from workspace.app import SERVICE, Readiness, create_admin_app, create_app
from workspace.config import Config, ConfigError
from workspace.telemetry import Telemetry

DOC_ROUTES = [
    ("GET", "/channels", "/channels"),
    ("POST", "/channels", "/channels"),
    ("POST", "/channels/c1/members", "/channels/{id}/members"),
    ("GET", "/members", "/members"),
]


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
    return TestClient(create_app(Config(tenant_name="t1"), telemetry, readiness))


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
    assert service.get("/channels/c1/members").status_code == 405
    assert service.post("/channels/c1/members").status_code == 501
    assert service.get("/nope").status_code == 404
    body = admin.get("/metrics").text
    samples = [line for line in body.splitlines() if line and not line.startswith("#")]
    assert samples
    assert all('tenant="t1"' in line for line in samples)
    counted = [line for line in samples if line.startswith("http_requests_total{")]
    assert len(counted) == 3  # 405, 501 and 404; /healthz on the admin port is not counted
    expected = 'http_requests_total{code="501",method="POST",'
    expected += 'route="/channels/{id}/members",tenant="t1"} 1.0'
    assert expected in counted
    assert 'route="unmatched"' in body
    assert "c1" not in body
    assert 'route="/healthz"' not in body  # the admin port is not measured
    families = {line.split()[2] for line in body.splitlines() if line.startswith("# TYPE")}
    assert families == {"http_requests_total", "http_request_duration_seconds"}
    assert "service=" not in body


def test_one_span_per_request_with_resource(service, exporter):
    traceparent = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    service.post("/channels", headers={"traceparent": traceparent})
    (span,) = exporter.get_finished_spans()
    assert span.name == "POST /channels"
    assert span.resource.attributes["tenant"] == "t1"
    assert span.resource.attributes["service.name"] == SERVICE
    assert span.attributes["http.request.method"] == "POST"
    assert span.attributes["http.route"] == "/channels"
    assert span.attributes["http.response.status_code"] == 501
    assert span.context.trace_id == int("0af7651916cd43dd8448eb211c80319c", 16)
    assert span.parent.span_id == int("b7ad6b7169203331", 16)


@pytest.mark.parametrize(("method", "path", "template"), DOC_ROUTES)
def test_doc_routes_answer_501(service, method, path, template):
    response = service.request(method, path)
    assert response.status_code == 501
    assert response.json() == {"error": "not implemented", "service": SERVICE}


@pytest.mark.parametrize(
    ("method", "path"), [("DELETE", "/channels"), ("PUT", "/members"), ("GET", "/nope")]
)
def test_wrong_method_or_unknown_path_is_not_501(service, method, path):
    assert service.request(method, path).status_code in (404, 405)


def test_unknown_path_is_404_on_both_ports(service, admin):
    assert service.get("/nope").status_code == 404
    assert admin.get("/nope").status_code == 404
    assert admin.get("/channels").status_code == 404


def test_server_error_marks_span_and_metrics(telemetry, readiness, exporter):
    app = create_app(Config(tenant_name="t1"), telemetry, readiness)
    app.app.add_api_route("/boom", lambda: 1 / 0, methods=["GET"])
    client = TestClient(app, raise_server_exceptions=False)
    assert client.get("/boom").status_code == 500
    (span,) = exporter.get_finished_spans()
    assert span.status.status_code.name == "ERROR"
    assert span.attributes["http.route"] == "/boom"


def test_client_san_is_recorded_when_the_transport_provides_it(telemetry, readiness, exporter):
    import asyncio

    app = create_app(Config(tenant_name="t1"), telemetry, readiness)
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/members",
        "raw_path": b"/members",
        "query_string": b"",
        "headers": [],
        "scheme": "https",
        "tls_client_san": "auth",
    }
    asyncio.run(app(scope, receive, send))
    (span,) = exporter.get_finished_spans()
    assert span.attributes["tls.client.san"] == "auth"


@pytest.fixture
def features_file(tmp_path):
    path = tmp_path / "features.json"
    path.write_text('{"crossTenantCommunication": false}\n')
    return str(path)


@pytest.mark.parametrize("raw", ["true", "false"])
def test_features_file_value_is_parsed(tmp_path, raw):
    path = tmp_path / "f.json"
    path.write_text(f'{{"crossTenantCommunication": {raw}}}\n')
    config = Config.from_env({"TENANT_NAME": "t1", "FEATURES_FILE": str(path)})
    assert config.cross_tenant_communication is (raw == "true")
    assert json.dumps(config.__dict__).count(f'"cross_tenant_communication": {raw}') == 1


@pytest.mark.parametrize(
    "content",
    [
        None,
        "{not json",
        '{"crossTenantCommunication": "true"}',
        '{"crossTenantCommunication": 1}',
        "{}",
        "[]",
    ],
)
def test_bad_features_file_is_an_error(tmp_path, content):
    path = tmp_path / "f.json"
    if content is not None:
        path.write_text(content)
    with pytest.raises(ConfigError, match="FEATURES_FILE"):
        Config.from_env({"TENANT_NAME": "t1", "FEATURES_FILE": str(path)})


def test_config_defaults(features_file):
    config = Config.from_env({"TENANT_NAME": "t1", "FEATURES_FILE": features_file})
    assert config == Config(tenant_name="t1", features_file=features_file)
    assert (config.port, config.admin_port, config.tls_dir) == (8443, 9090, "/etc/nexus/tls")
    assert config.otlp_endpoint == "http://otel-collector:4318"
    assert Config(tenant_name="t1").features_file == "/etc/nexus/config/features.json"
    assert config.auth_url is None
    json.dumps(config.__dict__)


@pytest.mark.parametrize("tenant", [None, "", "T1", "-a", "a-", "a_b", "a.b", "x" * 57])
def test_invalid_tenant_is_an_error(tenant):
    env = {} if tenant is None else {"TENANT_NAME": tenant}
    with pytest.raises(ConfigError):
        Config.from_env(env)


def test_max_length_tenant_and_overrides(features_file):
    config = Config.from_env(
        {
            "TENANT_NAME": "x" * 56,
            "PORT": "1234",
            "ADMIN_PORT": "5678",
            "TLS_DIR": "/tls",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318",
            "AUTH_URL": "https://auth:8443",
            "FEATURES_FILE": features_file,
        }
    )
    assert (config.port, config.admin_port, config.tls_dir) == (1234, 5678, "/tls")
    assert config.auth_url == "https://auth:8443"


@pytest.mark.parametrize("name", ["PORT", "ADMIN_PORT"])
@pytest.mark.parametrize("value", ["abc", "0", "70000"])
def test_invalid_ports_are_errors(name, value, features_file):
    with pytest.raises(ConfigError):
        Config.from_env({"TENANT_NAME": "t1", "FEATURES_FILE": features_file, name: value})
