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
import email
import email.policy
import hashlib
import json
import logging
import re
import smtplib
import socket
import socketserver
import threading
import time
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from notification import app as app_module
from notification import mailer as mailer_module
from notification.__main__ import JsonFormatter
from notification.app import SERVICE, Readiness, create_app
from notification.claims import (
    IN_FLIGHT_TTL_SECONDS,
    SENT_TTL_SECONDS,
    Claim,
    MemoryClaimStore,
    StoreUnavailable,
    connect_redis,
)
from notification.config import Config
from notification.mailer import SMTP_TIMEOUT_SECONDS, SmtpMailer
from notification.peer import ClientCert
from notification.telemetry import Telemetry
from notification.welcome import (
    KeyLocks,
    WelcomeRequest,
    build_message,
    message_id,
)

OPERATOR = "tlm-tenant-operator.tlm-system.svc"
KEY = "tlm-invite-0b6c1f2e-0000-4000-8000-000000000001-0123456789abcdef"
TOKEN = "s3cr3tT0kenValue-9f8e7d6c"
EMAIL = "jane.admin@example.com"
FIRST = "Janelle"
LAST = "Doerington"
TENANT_URL = "https://t1.example.com"
SETUP_URL = f"https://t1.example.com/setup?token={TOKEN}"
BODY = {
    "email": EMAIL,
    "firstName": FIRST,
    "lastName": LAST,
    "tenantURL": TENANT_URL,
    "setupURL": SETUP_URL,
    "expiresAt": "2026-12-14T10:30:00Z",
}
SECRETS = (EMAIL, FIRST, LAST, SETUP_URL, TOKEN, KEY)


class FakeMailer:
    def __init__(self) -> None:
        self.sent: list[email.message.EmailMessage] = []
        self.fail = False
        self.delay = 0.0

    async def send(self, message) -> None:
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            # A real refusal names the recipient; the app must not surface it anywhere.
            raise smtplib.SMTPRecipientsRefused({EMAIL: (550, b"no such user " + EMAIL.encode())})
        self.sent.append(message)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def with_san(app, san):
    """Stands in for PeerCertProtocol: a verified client certificate with clientAuth and one SAN."""

    async def wrapped(scope, receive, send):
        if san is not None and scope["type"] == "http":
            cert = san if isinstance(san, ClientCert) else ClientCert((("DNS", san),), True)
            scope["tls_client"] = cert
        await app(scope, receive, send)

    return wrapped


def make_config(**overrides):
    return Config(tenant_name="t1", internal_clients=(OPERATOR,), **overrides)


@pytest.fixture
def exporter():
    return InMemorySpanExporter()


@pytest.fixture
def telemetry(exporter):
    return Telemetry(SERVICE, "t1", "http://127.0.0.1:1", span_exporter=exporter)


@pytest.fixture
def mailer():
    return FakeMailer()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(clock):
    return MemoryClaimStore(clock=clock)


@pytest.fixture
def make_client(telemetry, mailer, store):
    def make(san=OPERATOR, config=None, mail=mailer, claims=None):
        app = create_app(
            config or make_config(),
            telemetry,
            Readiness(),
            claims or store,
            mailer=mail,
        )
        return TestClient(with_san(app, san))

    return make


@pytest.fixture
def client(make_client):
    return make_client()


def post(client, body=BODY, key=KEY, headers=None):
    all_headers = {} if key is None else {"Idempotency-Key": key}
    all_headers.update(headers or {})
    return client.post("/welcome", content=json.dumps(body), headers=all_headers)


def email_counts(telemetry):
    text = telemetry.metrics_text().decode()
    found = re.findall(r"nexus_notification_emails_total\{([^}]*)\} (\S+)", text)
    return {dict(re.findall(r'(\w+)="([^"]*)"', labels))["result"]: float(v) for labels, v in found}


def request_spans(exporter):
    return [s for s in exporter.get_finished_spans() if s.name == "POST /welcome"]


# Sent, duplicate and failure.


def test_sent_then_duplicate(client, mailer, exporter):
    first = post(client)
    assert (first.status_code, first.json()) == (202, {"status": "sent"})
    second = post(client)
    assert (second.status_code, second.json()) == (200, {"status": "duplicate"})
    assert len(mailer.sent) == 1
    assert [s.attributes["outcome"] for s in request_spans(exporter)] == ["sent", "duplicate"]


def test_other_key_sends_again(client, mailer):
    assert post(client).status_code == 202
    assert post(client, key=KEY + "-2").status_code == 202
    assert len(mailer.sent) == 2


def test_smtp_failure_is_502_and_releases_the_claim(client, mailer, telemetry, store):
    mailer.fail = True
    response = post(client)
    assert (response.status_code, response.json()) == (502, {"error": "smtp_unavailable"})
    assert mailer.sent == []
    assert asyncio.run(store.state(KEY)) is None
    mailer.fail = False
    assert post(client).status_code == 202
    assert len(mailer.sent) == 1
    assert post(client).status_code == 200
    assert email_counts(telemetry) == {"failed": 1.0, "sent": 1.0, "duplicate": 1.0}


def test_notify_still_501(client):
    assert client.post("/notify").status_code == 501


# Caller check.


@pytest.mark.parametrize(
    "client_cert",
    [
        ClientCert(sans=(("URI", OPERATOR),), client_auth=True),
        ClientCert(sans=(("email", OPERATOR),), client_auth=True),
        ClientCert(sans=(("IP Address", OPERATOR),), client_auth=True),
        ClientCert(sans=(("DNS", OPERATOR),), client_auth=False),
        ClientCert(sans=(), client_auth=True),
    ],
    ids=["uri", "email", "ip", "no-client-auth", "no-sans"],
)
def test_operator_value_outside_a_dns_san_is_403(make_client, mailer, client_cert):
    response = post(make_client(san=client_cert))
    assert (response.status_code, response.json()) == (403, {"error": "forbidden_client"})
    assert mailer.sent == []


def test_operator_as_a_later_dns_san_is_allowed(make_client):
    sans = (("URI", "spiffe://x"), ("DNS", "probe"), ("DNS", OPERATOR))
    assert post(make_client(san=ClientCert(sans, True))).status_code == 202


@pytest.mark.parametrize("san", ["auth", "tlm-gateway", "tlm-tenant-operator", None])
def test_wrong_or_missing_san_is_403(make_client, mailer, san):
    response = post(make_client(san=san))
    assert (response.status_code, response.json()) == (403, {"error": "forbidden_client"})
    assert mailer.sent == []


def test_empty_internal_clients_allows_nobody(make_client):
    client = make_client(config=Config(tenant_name="t1"))
    assert post(client).status_code == 403


def test_caller_check_comes_before_validation(make_client):
    response = post(make_client(san="auth"), body={"nope": 1}, key=None)
    assert response.status_code == 403


# Validation.


def _without(field):
    return {k: v for k, v in BODY.items() if k != field}


def _with(**changes):
    return {**BODY, **changes}


BAD_BODIES = {
    "array": [BODY],
    "string": "hello",
    "null": None,
    **{f"missing {f}": _without(f) for f in BODY},
    **{f"empty {f}": _with(**{f: ""}) for f in BODY},
    **{f"number {f}": _with(**{f: 7}) for f in BODY},
    "email no at": _with(email="jane.example.com"),
    "email two at": _with(email="jane@admin@example.com"),
    "email two addresses": _with(email="a,b@example.com"),
    "email list": _with(email="a@example.com,b@example.com"),
    "email display name": _with(email="Jane<jane@example.com>"),
    "email group": _with(email="g:a@example.com;"),
    "email comment": _with(email="jane(x)@example.com"),
    "email empty local": _with(email="@example.com"),
    "email empty domain": _with(email="jane@"),
    "email space": _with(email="jane admin@example.com"),
    "email crlf": _with(email="jane@example.com\r\nBcc: x@example.com"),
    "email tab": _with(email="jane@example.com\t"),
    "email too long": _with(email="a" * 243 + "@example.com"),
    "first name cr": _with(firstName="Jane\rX"),
    "first name lf": _with(firstName="Jane\nX"),
    "first name too long": _with(firstName="J" * 101),
    "last name lf": _with(lastName="Doe\nX"),
    "last name too long": _with(lastName="D" * 101),
    "tenant url http": _with(tenantURL="http://t1.example.com"),
    "tenant url no host": _with(tenantURL="https://"),
    "setup url javascript": _with(setupURL="javascript:alert(1)"),
    "setup url space": _with(setupURL="https://t1.example.com/setup?token=a b"),
    "setup url too long": _with(setupURL="https://t1.example.com/?t=" + "a" * 2030),
    "expires garbage": _with(expiresAt="tomorrow"),
    "expires no offset": _with(expiresAt="2026-12-14T10:30:00"),
}


@pytest.mark.parametrize("body", BAD_BODIES.values(), ids=BAD_BODIES.keys())
def test_bad_body_is_400_without_echo(client, mailer, body):
    response = post(client, body=body)
    assert (response.status_code, response.json()) == (400, {"error": "invalid_request"})
    assert mailer.sent == []


def test_body_not_json_is_400(client):
    response = client.post("/welcome", content=b"{nope", headers={"Idempotency-Key": KEY})
    assert response.status_code == 400


def test_huge_body_is_400(client):
    body = _with(extra="x" * 70_000)
    assert post(client, body=body).status_code == 400


BAD_KEYS = {
    "empty": "",
    "too long": "k" * 201,
    "control": "key\x01",
    "non ascii": "kéy".encode().decode("latin-1"),
}


@pytest.mark.parametrize("key", BAD_KEYS.values(), ids=BAD_KEYS.keys())
def test_bad_idempotency_key_is_400(client, mailer, key):
    response = client.post(
        "/welcome", content=json.dumps(BODY), headers=[(b"Idempotency-Key", key.encode("latin-1"))]
    )
    assert (response.status_code, response.json()) == (400, {"error": "invalid_request"})
    assert mailer.sent == []


def test_missing_idempotency_key_is_400(client):
    assert post(client, key=None).status_code == 400


def test_two_idempotency_keys_are_400(client):
    headers = [("Idempotency-Key", "a"), ("Idempotency-Key", "b")]
    assert client.post("/welcome", content=json.dumps(BODY), headers=headers).status_code == 400


def test_longest_key_and_unknown_fields_are_accepted(client, mailer):
    response = post(client, body=_with(extra={"ignored": True}), key="k" * 200)
    assert response.status_code == 202
    assert len(mailer.sent) == 1


@pytest.mark.parametrize(
    "expires", ["2026-12-14T10:30:00Z", "2026-12-14T10:30:00.123+02:00", "2026-12-14t10:30:00z"]
)
def test_rfc3339_variants_are_accepted(client, expires):
    assert post(client, body=_with(expiresAt=expires)).status_code == 202


# Concurrency, the shared store and its TTLs.


def _app(telemetry, mailer, store):
    """One replica: its own app, and so its own per-key locks, on the shared store."""
    return with_san(
        create_app(make_config(), telemetry, Readiness(), store, mailer=mailer), OPERATOR
    )


async def _post_concurrently(apps, key=KEY):
    clients = [
        httpx.AsyncClient(transport=httpx.ASGITransport(app=a), base_url="https://notification")
        for a in apps
    ]
    try:
        return await asyncio.gather(
            *(c.post("/welcome", json=BODY, headers={"Idempotency-Key": key}) for c in clients)
        )
    finally:
        for c in clients:
            await c.aclose()


def test_concurrent_same_key_sends_once(telemetry, mailer, store):
    mailer.delay = 0.05
    app = _app(telemetry, mailer, store)
    responses = asyncio.run(_post_concurrently([app] * 5))
    assert sorted(r.status_code for r in responses) == [200, 200, 200, 200, 202]
    assert len(mailer.sent) == 1


def test_two_replicas_sharing_a_store_send_once(telemetry, mailer, store):
    mailer.delay = 0.3  # longer than one poll, so the second replica sees the key in flight
    replicas = [_app(telemetry, mailer, store), _app(telemetry, mailer, store)]
    responses = asyncio.run(_post_concurrently(replicas))
    assert sorted((r.status_code, r.json()["status"]) for r in responses) == [
        (200, "duplicate"),
        (202, "sent"),
    ]
    assert len(mailer.sent) == 1
    assert asyncio.run(store.state(KEY)) is Claim.SENT


def test_a_key_another_replica_sent_is_a_duplicate(client, mailer, store):
    asyncio.run(store.claim(KEY))
    asyncio.run(store.mark_sent(KEY))
    response = post(client)
    assert (response.status_code, response.json()) == (200, {"status": "duplicate"})
    assert mailer.sent == []


def test_a_key_still_in_flight_after_the_wait_is_a_retryable_503(
    client, mailer, store, telemetry, monkeypatch
):
    monkeypatch.setattr(app_module, "IN_FLIGHT_WAIT_SECONDS", 0.2)
    asyncio.run(store.claim(KEY))
    response = post(client)
    assert (response.status_code, response.json()) == (503, {"error": "in_flight"})
    assert mailer.sent == []
    assert email_counts(telemetry) == {"in_flight": 1.0}


def test_in_flight_wait_fits_inside_the_operator_hook_budget():
    assert app_module.IN_FLIGHT_WAIT_SECONDS <= 5


def test_a_released_claim_lets_the_waiting_request_send(telemetry, mailer, store):
    async def run():
        assert await store.claim(KEY) is Claim.CLAIMED  # another replica, about to fail
        app = _app(telemetry, mailer, store)
        waiting = asyncio.create_task(_post_concurrently([app]))
        await asyncio.sleep(0.25)
        await store.release(KEY)
        return await waiting

    [response] = asyncio.run(run())
    assert (response.status_code, response.json()) == (202, {"status": "sent"})
    assert len(mailer.sent) == 1


class DownStore:
    async def claim(self, key):
        raise StoreUnavailable("redis unavailable")

    state = mark_sent = release = claim


def test_store_down_is_503_and_nothing_is_sent(make_client, mailer, telemetry):
    response = post(make_client(claims=DownStore()))
    assert (response.status_code, response.json()) == (503, {"error": "store_unavailable"})
    assert mailer.sent == []
    assert email_counts(telemetry) == {"store_unavailable": 1.0}


def test_unreachable_redis_is_a_fast_503(make_client, mailer, tmp_path):
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()
    redis_store = connect_redis("127.0.0.1", port, "unused", str(tmp_path))
    start = time.monotonic()
    response = post(make_client(claims=redis_store))
    assert (response.status_code, response.json()) == (503, {"error": "store_unavailable"})
    assert time.monotonic() - start < 3
    assert mailer.sent == []


def test_mark_sent_failure_still_answers_sent(make_client, mailer, store):
    class LosesTheWrite(MemoryClaimStore):
        async def mark_sent(self, key):
            raise StoreUnavailable("redis unavailable")

    response = post(make_client(claims=LosesTheWrite()))
    assert (response.status_code, response.json()) == (202, {"status": "sent"})
    assert len(mailer.sent) == 1


def test_key_locks_are_dropped_after_use():
    locks = KeyLocks()
    order = []

    async def worker(name):
        async with locks.hold("k"):
            order.append(f"{name} in")
            await asyncio.sleep(0.01)
            order.append(f"{name} out")

    async def run():
        await asyncio.gather(worker("a"), worker("b"))
        assert len(locks) == 0

    asyncio.run(run())
    assert order == ["a in", "a out", "b in", "b out"]


def test_sent_key_outlives_the_72_hour_setup_link(client, mailer, clock):
    assert SENT_TTL_SECONDS >= 72 * 3600
    assert post(client).status_code == 202
    clock.now += SENT_TTL_SECONDS - 1
    assert post(client).status_code == 200
    clock.now += 1
    assert post(client).status_code == 202
    assert len(mailer.sent) == 2


def test_an_abandoned_claim_expires(client, mailer, clock, store):
    asyncio.run(store.claim(KEY))  # a replica that died mid-send
    clock.now += IN_FLIGHT_TTL_SECONDS
    assert post(client).status_code == 202
    assert len(mailer.sent) == 1


# The message.


def _request(**changes):
    values = {
        "email": EMAIL,
        "first_name": FIRST,
        "last_name": LAST,
        "tenant_url": TENANT_URL,
        "setup_url": SETUP_URL,
        "expires_at": datetime(2026, 12, 14, 10, 30, tzinfo=UTC),
        **changes,
    }
    return WelcomeRequest(**values)


def test_message_headers_and_body(make_client, mailer):
    client = make_client(config=make_config(product_name="Acme Chat"))
    assert post(client).status_code == 202
    (message,) = mailer.sent
    assert message["From"] == "no-reply@example.com"
    assert message["To"] == EMAIL
    assert message["Subject"] == "Welcome to Acme Chat"
    assert message["Date"]
    expected_id = hashlib.sha256(KEY.encode()).hexdigest()[:32]
    assert message["Message-ID"] == f"<{expected_id}@example.com>"
    text = message.get_body(("plain",)).get_content()
    for value in (FIRST, TENANT_URL, SETUP_URL, "2026-12-14 10:30 UTC", "works once"):
        assert value in text
    assert "never send passwords" in text
    assert not re.search(r"password\s*[:=]", message.as_string(), re.IGNORECASE)
    page = message.get_body(("html",)).get_content()
    assert SETUP_URL.replace("&", "&amp;") in page


def test_message_html_escapes_every_value():
    request = _request(
        first_name="<b>Jo</b>",
        setup_url='https://t1.example.com/setup?token=a&x="><script>',
    )
    message = build_message(request, KEY, "Nexus <dev>", "no-reply@example.com")
    page = message.get_body(("html",)).get_content()
    assert "<b>Jo</b>" not in page and "&lt;b&gt;Jo&lt;/b&gt;" in page
    assert "<script>" not in page and "Nexus &lt;dev&gt;" in page


def test_message_id_is_deterministic_per_key():
    first = build_message(_request(), KEY, "Nexus", "no-reply@mail.example.com")
    again = build_message(_request(first_name="Other"), KEY, "Nexus", "no-reply@mail.example.com")
    other = build_message(_request(), KEY + "x", "Nexus", "no-reply@mail.example.com")
    assert first["Message-ID"] == again["Message-ID"]
    assert first["Message-ID"] != other["Message-ID"]
    assert re.fullmatch(r"<[0-9a-f]{32}@mail\.example\.com>", first["Message-ID"])
    assert message_id(KEY, "a@example.com") == first["Message-ID"].replace(
        "mail.example.com", "example.com"
    )


# Telemetry and leakage.


def test_spans_carry_outcome_and_a_child_smtp_span(client, mailer, exporter):
    post(client)
    mailer.fail = True
    post(client, key=KEY + "-2")
    smtp = [s for s in exporter.get_finished_spans() if s.name == "smtp.send"]
    requests = request_spans(exporter)
    assert [s.attributes["outcome"] for s in requests] == ["sent", "smtp_unavailable"]
    assert all(s.attributes["tenant"] == "t1" for s in requests)
    assert [dict(s.attributes) for s in smtp] == [
        {"tenant": "t1", "result": "sent"},
        {"tenant": "t1", "result": "failed"},
    ]
    for child, parent in zip(smtp, requests, strict=True):
        assert child.parent.span_id == parent.context.span_id
        assert child.events == ()


@pytest.mark.parametrize(
    ("san", "body", "key", "outcome"),
    [
        ("auth", BODY, KEY, "forbidden_client"),
        (OPERATOR, _with(firstName="x\n"), KEY, "invalid_request"),
        (OPERATOR, BODY, None, "invalid_request"),
    ],
)
def test_rejections_carry_outcome(make_client, exporter, san, body, key, outcome):
    post(make_client(san=san), body=body, key=key)
    (span,) = request_spans(exporter)
    assert span.attributes["outcome"] == outcome
    assert span.attributes["tenant"] == "t1"
    assert not [s for s in exporter.get_finished_spans() if s.name == "smtp.send"]


def test_emails_counter(client, mailer, telemetry):
    post(client)
    post(client)
    mailer.fail = True
    post(client, key=KEY + "-2")
    post(client, body={"bad": 1})
    text = telemetry.metrics_text().decode()
    assert 'nexus_notification_emails_total{kind="welcome",result="sent",tenant="t1"} 1.0' in text
    assert email_counts(telemetry) == {"sent": 1.0, "duplicate": 1.0, "failed": 1.0}


def test_personal_data_and_token_never_reach_logs_or_spans(
    make_client, mailer, exporter, caplog, capsys
):
    caplog.set_level(logging.DEBUG)
    client = make_client()
    post(client)  # sent
    post(client)  # duplicate
    mailer.fail = True
    post(client, key=KEY + "-2")  # failed
    post(client, body=_with(lastName=LAST + "\n"))  # invalid
    post(make_client(san="auth"))  # forbidden

    welcome = [r for r in caplog.records if r.getMessage() == "welcome"]
    assert [r.fields["result"] for r in welcome] == [
        "sent",
        "duplicate",
        "smtp_unavailable",
        "invalid_request",
        "forbidden_client",
    ]
    assert set(welcome[0].fields) == {"tenant", "key_hash", "result"}
    assert welcome[0].fields["key_hash"] == hashlib.sha256(KEY.encode()).hexdigest()[:12]
    formatted = "\n".join(JsonFormatter().format(r) for r in caplog.records)
    logged = caplog.text + formatted + capsys.readouterr().out
    span_text = repr(
        [
            (s.name, dict(s.attributes), s.events, s.status.description)
            for s in exporter.get_finished_spans()
        ]
    )
    for secret in SECRETS:
        assert secret not in logged
        assert secret not in span_text


# A real SMTP conversation on localhost.


class StubSmtpHandler(socketserver.StreamRequestHandler):
    """Just enough SMTP for smtplib: EHLO or HELO, MAIL, RCPT, DATA, RSET, NOOP, QUIT."""

    def reply(self, line: bytes) -> None:
        self.wfile.write(line + b"\r\n")

    def handle(self) -> None:
        envelope = {"from": None, "to": []}
        self.reply(b"220 stub.example.com ESMTP")
        while line := self.rfile.readline():
            verb = line[:4].upper()
            if verb == b"EHLO":
                self.reply(b"250-stub.example.com")
                self.reply(b"250 8BITMIME")
            elif verb == b"HELO":
                self.reply(b"250 stub.example.com")
            elif verb == b"MAIL":
                envelope["from"] = line[10:].strip()
                self.reply(b"250 OK")
            elif verb == b"RCPT":
                envelope["to"].append(line[8:].strip())
                self.reply(b"250 OK")
            elif verb == b"DATA":
                self.reply(b"354 End data with <CR><LF>.<CR><LF>")
                lines = []
                while (data := self.rfile.readline()) not in (b".\r\n", b""):
                    lines.append(data[1:] if data.startswith(b"..") else data)
                self.server.received.append((envelope, b"".join(lines)))
                self.reply(b"250 OK queued")
            elif verb == b"QUIT":
                self.reply(b"221 Bye")
                return
            else:
                self.reply(b"250 OK")


@pytest.fixture
def smtp_server():
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), StubSmtpHandler)
    server.daemon_threads = True
    server.received = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def test_smtp_mailer_talks_to_a_real_server(make_client, smtp_server):
    host, port = smtp_server.server_address
    client = make_client(mail=SmtpMailer(host, port))
    assert post(client).status_code == 202
    ((envelope, data),) = smtp_server.received
    assert envelope["from"] == b"<no-reply@example.com>"
    assert envelope["to"] == [f"<{EMAIL}>".encode()]
    message = email.message_from_bytes(data, policy=email.policy.default)
    assert message["Subject"] == "Welcome to Nexus"
    assert SETUP_URL in message.get_body(("plain",)).get_content()
    assert post(client).status_code == 200
    assert len(smtp_server.received) == 1


def test_smtp_mailer_closed_port_is_502(make_client):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    client = make_client(mail=SmtpMailer("127.0.0.1", port))
    response = post(client)
    assert (response.status_code, response.json()) == (502, {"error": "smtp_unavailable"})


def test_smtp_timeout_fits_inside_the_operator_hook_budget():
    # TLM's operator gives a hook call 10 s in total, dial and TLS included.
    assert SMTP_TIMEOUT_SECONDS <= 5


def test_smtp_mailer_silent_server_is_a_fast_502(make_client, monkeypatch):
    # A server that accepts and never sends its banner stands in for dropped packets: the send must
    # give up after SMTP_TIMEOUT_SECONDS and answer 502, not hang.
    monkeypatch.setattr(mailer_module, "SMTP_TIMEOUT_SECONDS", 0.3)
    with socket.socket() as silent:
        silent.bind(("127.0.0.1", 0))
        silent.listen()
        client = make_client(mail=SmtpMailer("127.0.0.1", silent.getsockname()[1]))
        started = time.monotonic()
        response = post(client)
        elapsed = time.monotonic() - started
    assert (response.status_code, response.json()) == (502, {"error": "smtp_unavailable"})
    assert elapsed < 3
