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

import asyncio
import json
import logging
import uuid

import pytest
from conftest import TEST_KEY, mint
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from workspace.__main__ import JsonFormatter
from workspace.app import SERVICE, Readiness, create_admin_app, create_app
from workspace.config import Config, ConfigError, Database
from workspace.store import MemoryStore, StoreUnavailable
from workspace.telemetry import Telemetry

CONFIG = Config(tenant_name="t1", jwt_secret=TEST_KEY)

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
def store():
    return MemoryStore()


@pytest.fixture
def service(telemetry, readiness, store):
    return TestClient(create_app(CONFIG, telemetry, readiness, store))


@pytest.fixture
def alice():
    return uuid.uuid4()


@pytest.fixture
def auth(alice):
    return {"Authorization": f"Bearer {mint(alice)}"}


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
    assert service.post("/channels/c1/members").status_code == 401
    assert service.get("/nope").status_code == 404
    body = admin.get("/metrics").text
    samples = [line for line in body.splitlines() if line and not line.startswith("#")]
    assert samples
    assert all('tenant="t1"' in line for line in samples)
    counted = [line for line in samples if line.startswith("http_requests_total{")]
    assert len(counted) == 3  # 405, 401 and 404; /healthz on the admin port is not counted
    expected = 'http_requests_total{code="401",method="POST",'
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
    assert span.attributes["http.response.status_code"] == 401
    assert span.attributes["auth_outcome"] == "missing"
    assert span.context.trace_id == int("0af7651916cd43dd8448eb211c80319c", 16)
    assert span.parent.span_id == int("b7ad6b7169203331", 16)


@pytest.mark.parametrize(("method", "path", "template"), DOC_ROUTES)
def test_doc_routes_refuse_anonymous_callers(service, method, path, template):
    response = service.request(method, path)
    assert response.status_code == 401
    assert response.json() == {"error": "unauthorized"}
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.headers["x-nexus-service"] == SERVICE


@pytest.mark.parametrize(
    ("method", "path", "code"),
    [
        ("DELETE", "/channels", 405),
        ("PUT", "/members", 405),
        ("GET", "/nope", 404),
        ("GET", "/healthz", 200),
        ("GET", "/readyz", 503),
    ],
)
def test_every_service_answer_names_the_service(service, method, path, code):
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
    assert admin.get("/channels").status_code == 404


def test_server_error_marks_span_and_metrics(telemetry, readiness, exporter, store):
    app = create_app(CONFIG, telemetry, readiness, store)
    app.app.add_api_route("/boom", lambda: 1 / 0, methods=["GET"])
    client = TestClient(app, raise_server_exceptions=False)
    assert client.get("/boom").status_code == 500
    (span,) = exporter.get_finished_spans()
    assert span.status.status_code.name == "ERROR"
    assert span.attributes["http.route"] == "/boom"


def test_client_san_is_recorded_when_the_transport_provides_it(
    telemetry, readiness, exporter, store
):
    app = create_app(CONFIG, telemetry, readiness, store)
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


def test_config_defaults():
    config = Config.from_env({"TENANT_NAME": "t1", "JWT_SECRET": "k"})
    assert config == Config(tenant_name="t1", jwt_secret="k")
    assert (config.port, config.admin_port, config.tls_dir) == (8443, 9090, "/etc/nexus/tls")
    assert config.otlp_endpoint == "http://otel-collector:4318"
    assert (config.store_backend, config.database) == ("memory", None)
    json.dumps(config.loggable())


@pytest.mark.parametrize("tenant", [None, "", "T1", "-a", "a-", "a_b", "a.b", "x" * 57])
def test_invalid_tenant_is_an_error(tenant):
    env = {"JWT_SECRET": "k"} if tenant is None else {"TENANT_NAME": tenant, "JWT_SECRET": "k"}
    with pytest.raises(ConfigError):
        Config.from_env(env)


def test_max_length_tenant_and_overrides():
    config = Config.from_env(
        {
            "TENANT_NAME": "x" * 56,
            "JWT_SECRET": "k",
            "PORT": "1234",
            "ADMIN_PORT": "5678",
            "TLS_DIR": "/tls",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318",
        }
    )
    assert (config.port, config.admin_port, config.tls_dir) == (1234, 5678, "/tls")


@pytest.mark.parametrize("name", ["PORT", "ADMIN_PORT"])
@pytest.mark.parametrize("value", ["abc", "0", "70000"])
def test_invalid_ports_are_errors(name, value):
    with pytest.raises(ConfigError):
        Config.from_env({"TENANT_NAME": "t1", "JWT_SECRET": "k", name: value})


PG_ENV = {
    "TENANT_NAME": "t1",
    "JWT_SECRET": "jwt-key-value",
    "STORE_BACKEND": "postgres",
    "DB_HOST": "postgres-db-rw",
    "DB_NAME": "workspace",
    "DB_USER": "workspace",
    "DB_PASSWORD": "db-password-value",
}


def test_postgres_config_and_safe_logging():
    config = Config.from_env(PG_ENV)
    assert config.database == Database(
        "postgres-db-rw", "workspace", "workspace", "db-password-value", 5432, "require"
    )
    record = logging.LogRecord("w", logging.INFO, "", 0, "startup config", None, None)
    record.fields = {"config": config.loggable()}
    line = JsonFormatter().format(record)
    assert "postgres-db-rw:5432/workspace (require)" in line
    assert "db-password-value" not in line and "jwt-key-value" not in line
    assert "db-password-value" not in repr(config) and "jwt-key-value" not in repr(config)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("JWT_SECRET", ""),
        ("STORE_BACKEND", "redis"),
        ("DB_HOST", ""),
        ("DB_PASSWORD", ""),
        ("DB_SSLMODE", "disable"),
        ("DB_PORT", "x"),
    ],
)
def test_invalid_backend_config_is_an_error(name, value):
    with pytest.raises(ConfigError):
        Config.from_env({**PG_ENV, name: value})


# The workspace API (docs/workspace.md).


def test_create_and_list_channels(service, auth, alice):
    created = service.post("/channels", json={"name": "launch", "topic": "Ship it"}, headers=auth)
    assert created.status_code == 201
    body = created.json()
    assert set(body) == {"id", "name", "topic", "createdBy", "createdAt"}
    assert (body["name"], body["topic"], body["createdBy"]) == ("launch", "Ship it", str(alice))
    assert body["createdAt"].endswith("Z")
    assert created.headers["x-nexus-service"] == SERVICE

    listed = service.get("/channels", headers=auth)
    assert listed.status_code == 200
    assert [c["name"] for c in listed.json()["channels"]] == ["general", "launch"]
    members = service.get("/members", params={"channelId": body["id"]}, headers=auth).json()
    assert [m["userId"] for m in members["members"]] == [str(alice)]


def test_duplicate_name_is_409(service, auth):
    assert service.post("/channels", json={"name": "launch"}, headers=auth).status_code == 201
    again = service.post("/channels", json={"name": "launch"}, headers=auth)
    assert (again.status_code, again.json()) == (409, {"error": "name_taken"})
    general = service.post("/channels", json={"name": "general"}, headers=auth)
    assert general.status_code == 409


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b"[]",
        b'{"name": ""}',
        b'{"name": "Launch"}',
        b'{"name": "-x"}',
        b'{"name": "a b"}',
        ('{"name": "' + "a" * 81 + '"}').encode(),
        b'{"name": 7}',
        b'{"name": "ok", "topic": 5}',
        ('{"name": "ok", "topic": "' + "t" * 251 + '"}').encode(),
    ],
)
def test_bad_channel_bodies_are_400(service, auth, body):
    response = service.post("/channels", content=body, headers=auth)
    assert (response.status_code, response.json()) == (400, {"error": "invalid_request"})


def test_auth_is_checked_before_the_body(service):
    assert service.post("/channels", content=b"not json").status_code == 401


def test_join_defaults_to_the_caller_and_is_idempotent(service, auth, alice):
    channel = service.post("/channels", json={"name": "launch"}, headers=auth).json()
    bob = uuid.uuid4()
    bob_auth = {"Authorization": f"Bearer {mint(bob)}"}
    first = service.post(f"/channels/{channel['id']}/members", headers=bob_auth)
    assert first.status_code == 201
    assert set(first.json()) == {"channelId", "userId", "joinedAt"}
    assert first.json()["userId"] == str(bob)
    again = service.post(f"/channels/{channel['id']}/members", json={}, headers=bob_auth)
    assert (again.status_code, again.json()) == (200, first.json())
    carol = str(uuid.uuid4())
    added = service.post(f"/channels/{channel['id']}/members", json={"userId": carol}, headers=auth)
    assert (added.status_code, added.json()["userId"]) == (201, carol)


@pytest.mark.parametrize("channel", [str(uuid.uuid4()), "not-a-uuid"])
def test_join_unknown_channel_is_404(service, auth, channel):
    response = service.post(f"/channels/{channel}/members", headers=auth)
    assert (response.status_code, response.json()) == (404, {"error": "channel_not_found"})
    response = service.get("/members", params={"channelId": channel}, headers=auth)
    assert (response.status_code, response.json()) == (404, {"error": "channel_not_found"})


def test_join_rejects_a_bad_user_id(service, auth):
    channel = service.post("/channels", json={"name": "launch"}, headers=auth).json()
    response = service.post(
        f"/channels/{channel['id']}/members", json={"userId": "bob"}, headers=auth
    )
    assert response.status_code == 400


def test_every_caller_joins_general(service, auth, alice):
    bob = uuid.uuid4()
    service.get("/channels", headers={"Authorization": f"Bearer {mint(bob)}"})
    service.get("/channels", headers=auth)
    channels = service.get("/channels", headers=auth).json()["channels"]
    general = next(c for c in channels if c["name"] == "general")
    members = service.get("/members", params={"channelId": general["id"]}, headers=auth).json()
    assert {m["userId"] for m in members["members"]} == {str(alice), str(bob)}
    everyone = service.get("/members", headers=auth).json()["members"]
    assert {m["userId"] for m in everyone} == {str(alice), str(bob)}
    assert all(set(m) == {"userId", "joinedAt"} for m in everyone)


@pytest.mark.parametrize(
    "token",
    [
        mint(key="another-tenants-key"),
        mint(tenant="t2"),
        mint(ttl=-31),
        mint(alg="none"),
        mint(iss="someone-else"),
        mint(aud="other"),
        mint(sub="not-a-uuid"),
        "not.a.jwt",
    ],
    ids=["bad_signature", "other_tenant", "expired", "alg_none", "iss", "aud", "sub", "garbage"],
)
def test_bad_tokens_are_401_on_every_route(service, token):
    headers = {"Authorization": f"Bearer {token}"}
    for method, path, _ in DOC_ROUTES:
        response = service.request(method, path, headers=headers)
        assert response.status_code == 401, (method, path)
        assert response.headers["www-authenticate"] == "Bearer"


def test_store_failure_is_503_without_details(telemetry, readiness, exporter, auth):
    class Broken(MemoryStore):
        async def list_channels(self):
            raise StoreUnavailable("postgres: list channels: sqlstate 57P01")

    client = TestClient(create_app(CONFIG, telemetry, readiness, Broken()))
    response = client.get("/channels", headers=auth)
    assert (response.status_code, response.json()) == (503, {"error": "unavailable"})
    span = exporter.get_finished_spans()[-1]
    assert span.attributes["store.error"].endswith("sqlstate 57P01")


def test_readyz_pings_the_store(telemetry, exporter):
    class Down(MemoryStore):
        async def ping(self):
            raise StoreUnavailable("postgres: ping: ConnectionRefusedError")

    class Slow(MemoryStore):
        async def ping(self):
            await asyncio.sleep(5)

    for store in (Down(), Slow()):
        readiness = Readiness(ready=True, store=store)
        admin = TestClient(create_admin_app(readiness, telemetry))
        assert admin.get("/readyz").status_code == 503
    readiness = Readiness(ready=True, store=MemoryStore())
    assert TestClient(create_admin_app(readiness, telemetry)).get("/readyz").status_code == 200


def test_spans_carry_no_token(service, exporter, auth):
    service.get("/channels", headers=auth)
    token = auth["Authorization"].split()[1]
    for span in exporter.get_finished_spans():
        assert token not in json.dumps(dict(span.attributes))
        assert span.attributes.get("auth_outcome") == "ok"
