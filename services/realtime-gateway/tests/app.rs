// Copyright 2026 The Nexus Authors
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use axum::Router;
use axum::body::Body;
use axum::http::{HeaderMap, Request, StatusCode};
use axum_server::tls::TlsInfo;
use futures_util::StreamExt;
use http_body_util::BodyExt;
use opentelemetry::trace::{Status, TracerProvider as _};
use opentelemetry::{Key, Value};
use opentelemetry_sdk::Resource;
use opentelemetry_sdk::error::OTelSdkResult;
use opentelemetry_sdk::trace::{InMemorySpanExporter, SdkTracerProvider, SpanData, SpanExporter};
use realtime_gateway::app::{self, AppState, SERVICE};
use realtime_gateway::config::{Backend, Config};
use realtime_gateway::jwt::{self, Claims, Verifier};
use realtime_gateway::pubsub::{BoxFuture, Hub, MemoryPubSub, PubSub};
use realtime_gateway::resp;
use realtime_gateway::telemetry::{self, Metrics};
use rustls::pki_types::CertificateDer;
use rustls::pki_types::pem::PemObject;
use tower::ServiceExt;

const SECRET: &str = "unit-test-secret-for-realtime-gateway-only";
const TENANT: &str = "t1";

/// An in-memory exporter that also keeps the resource the provider hands it.
#[derive(Debug, Clone, Default)]
struct Capture {
    spans: InMemorySpanExporter,
    resource: Arc<Mutex<Option<Resource>>>,
}

impl SpanExporter for Capture {
    async fn export(&self, batch: Vec<SpanData>) -> OTelSdkResult {
        self.spans.export(batch).await
    }

    fn set_resource(&mut self, resource: &Resource) {
        *self.resource.lock().unwrap() = Some(resource.clone());
    }
}

struct Fixture {
    state: AppState,
    service: Router,
    admin: Router,
    capture: Capture,
}

fn fixture() -> Fixture {
    let capture = Capture::default();
    let provider = SdkTracerProvider::builder()
        .with_simple_exporter(capture.clone())
        .with_resource(telemetry::resource(SERVICE, TENANT))
        .build();
    let hub = Hub::new();
    let state = AppState::new(
        Metrics::new(TENANT).unwrap(),
        provider.tracer(SERVICE),
        Verifier::new(SECRET, TENANT),
        Arc::new(MemoryPubSub::new(hub.clone())),
        hub,
        vec!["messaging".to_owned()],
    );
    Fixture {
        service: app::service_router(state.clone()),
        admin: app::admin_router(state.clone()),
        state,
        capture,
    }
}

fn now() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64
}

fn token_for(tenant: &str, secret: &str, exp: i64) -> String {
    jwt::sign(
        secret,
        &Claims {
            iss: jwt::ISSUER.into(),
            aud: jwt::AUDIENCE.into(),
            sub: "6f1c2b0e-8a4d-4c3e-9b7a-2d5e1f0a9c41".into(),
            tenant: tenant.into(),
            role: "member".into(),
            iat: now(),
            exp,
        },
    )
}

fn token() -> String {
    token_for(TENANT, SECRET, now() + 3600)
}

fn tls(cert: &str) -> Arc<TlsInfo> {
    let path = format!("{}/tests/fixtures/{cert}.crt", env!("CARGO_MANIFEST_DIR"));
    let der = CertificateDer::from_pem_file(path).unwrap();
    let mut info = TlsInfo::default();
    info.peer_certificates = vec![der.to_vec()];
    Arc::new(info)
}

struct Reply {
    status: StatusCode,
    headers: HeaderMap,
    body: String,
}

async fn send(router: &Router, req: Request<Body>) -> Reply {
    let resp = router.clone().oneshot(req).await.unwrap();
    let status = resp.status();
    let headers = resp.headers().clone();
    let body = resp.into_body().collect().await.unwrap().to_bytes();
    Reply {
        status,
        headers,
        body: String::from_utf8(body.to_vec()).unwrap(),
    }
}

async fn call(router: &Router, method: &str, path: &str) -> (StatusCode, String) {
    let req = Request::builder()
        .method(method)
        .uri(path)
        .body(Body::empty())
        .unwrap();
    let r = send(router, req).await;
    (r.status, r.body)
}

fn ws_request(auth: Option<&str>, upgrade: bool) -> Request<Body> {
    let mut b = Request::builder().method("GET").uri("/ws");
    if let Some(t) = auth {
        b = b.header("authorization", format!("Bearer {t}"));
    }
    if upgrade {
        b = b
            .header("connection", "upgrade")
            .header("upgrade", "websocket")
            .header("sec-websocket-version", "13")
            .header("sec-websocket-key", "dGhlIHNhbXBsZSBub25jZQ==");
    }
    b.body(Body::empty()).unwrap()
}

fn publish_request(cert: Option<&str>, body: &str) -> Request<Body> {
    let mut req = Request::builder()
        .method("POST")
        .uri("/publish")
        .header("content-type", "application/json")
        .body(Body::from(body.to_owned()))
        .unwrap();
    if let Some(c) = cert {
        req.extensions_mut().insert(tls(c));
    }
    req
}

#[tokio::test]
async fn admin_healthz_is_ok() {
    let f = fixture();
    let (status, body) = call(&f.admin, "GET", "/healthz").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body, r#"{"status":"ok"}"#);
}

/// A PubSub whose subscriber is down: publishing and pinging work, fan-out from others doesn't.
struct Unsubscribed;

impl PubSub for Unsubscribed {
    fn publish<'a>(&'a self, _: &'a str) -> BoxFuture<'a, Result<(), resp::Error>> {
        Box::pin(async { Ok(()) })
    }
    fn ping(&self) -> BoxFuture<'_, Result<(), resp::Error>> {
        Box::pin(async { Ok(()) })
    }
    fn subscribed(&self) -> bool {
        false
    }
}

#[tokio::test]
async fn readyz_requires_a_live_subscription() {
    let capture = Capture::default();
    let provider = SdkTracerProvider::builder()
        .with_simple_exporter(capture)
        .build();
    let hub = Hub::new();
    let state = AppState::new(
        Metrics::new(TENANT).unwrap(),
        provider.tracer(SERVICE),
        Verifier::new(SECRET, TENANT),
        Arc::new(Unsubscribed),
        hub,
        vec!["messaging".to_owned()],
    );
    state.set_ready(true);
    let admin = app::admin_router(state);
    assert_eq!(
        call(&admin, "GET", "/readyz").await.0,
        StatusCode::SERVICE_UNAVAILABLE
    );
}

#[tokio::test]
async fn readyz_follows_readiness() {
    let f = fixture();
    assert_eq!(
        call(&f.admin, "GET", "/readyz").await.0,
        StatusCode::SERVICE_UNAVAILABLE
    );
    f.state.set_ready(true);
    let (status, body) = call(&f.admin, "GET", "/readyz").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body, r#"{"status":"ready"}"#);
    assert_eq!(call(&f.service, "GET", "/readyz").await.0, StatusCode::OK);
    f.state.set_ready(false);
    assert_eq!(
        call(&f.service, "GET", "/readyz").await.0,
        StatusCode::SERVICE_UNAVAILABLE
    );
}

#[tokio::test]
async fn every_service_response_names_the_service() {
    let f = fixture();
    let cases = [
        ws_request(None, false),
        ws_request(Some(&token()), false),
        Request::builder().uri("/nope").body(Body::empty()).unwrap(),
        Request::builder()
            .method("DELETE")
            .uri("/ws")
            .body(Body::empty())
            .unwrap(),
        Request::builder()
            .uri("/healthz")
            .body(Body::empty())
            .unwrap(),
        publish_request(None, "{}"),
    ];
    for req in cases {
        let what = format!("{} {}", req.method(), req.uri());
        let r = send(&f.service, req).await;
        assert_eq!(
            r.headers
                .get("x-nexus-service")
                .map(|v| v.to_str().unwrap()),
            Some(SERVICE),
            "{what} -> {}",
            r.status
        );
    }
    let r = send(
        &f.admin,
        Request::builder()
            .uri("/healthz")
            .body(Body::empty())
            .unwrap(),
    )
    .await;
    assert!(r.headers.get("x-nexus-service").is_none());
    assert_eq!(
        call(&f.service, "GET", "/nope").await,
        (StatusCode::NOT_FOUND, r#"{"error":"not_found"}"#.to_owned())
    );
}

#[tokio::test]
async fn ws_checks_the_token_before_the_upgrade() {
    let f = fixture();
    for (name, auth, upgrade) in [
        ("no token", None, false),
        ("no token, upgrade", None, true),
        (
            "bad signature",
            Some(token_for(TENANT, "another-secret", now() + 60)),
            true,
        ),
        ("expired", Some(token_for(TENANT, SECRET, now() - 31)), true),
        (
            "other tenant",
            Some(token_for("t2", SECRET, now() + 60)),
            true,
        ),
        ("garbage", Some("not.a.jwt".to_owned()), true),
    ] {
        let r = send(&f.service, ws_request(auth.as_deref(), upgrade)).await;
        assert_eq!(r.status, StatusCode::UNAUTHORIZED, "{name}");
        assert_eq!(r.body, r#"{"error":"unauthorized"}"#, "{name}");
        assert_eq!(
            r.headers.get("www-authenticate").unwrap(),
            "Bearer",
            "{name}"
        );
    }

    let r = send(&f.service, ws_request(Some(&token()), false)).await;
    assert_eq!(r.status, StatusCode::UPGRADE_REQUIRED);
    assert_eq!(r.body, r#"{"error":"upgrade_required"}"#);

    // A token in the query string is not read: URLs end up in access logs.
    let query = Request::builder()
        .uri(format!("/ws?access_token={}", token()))
        .body(Body::empty())
        .unwrap();
    assert_eq!(
        send(&f.service, query).await.status,
        StatusCode::UNAUTHORIZED
    );
}

#[tokio::test]
async fn publish_admits_only_the_internal_client() {
    let f = fixture();
    let body = r#"{"message":{"id":"m1","channelId":"c1","text":"hi"}}"#;
    for cert in [None, Some("messaging-server"), Some("search-client")] {
        let r = send(&f.service, publish_request(cert, body)).await;
        assert_eq!(r.status, StatusCode::FORBIDDEN, "{cert:?}");
        assert_eq!(r.body, r#"{"error":"forbidden_client"}"#);
    }
    for bad in ["", "[]", r#"{"message":"x"}"#, r#"{"other":{}}"#, "{"] {
        let r = send(&f.service, publish_request(Some("messaging-client"), bad)).await;
        assert_eq!(r.status, StatusCode::BAD_REQUEST, "{bad}");
    }
    let mut events = f.state_hub_receiver();
    let r = send(&f.service, publish_request(Some("messaging-client"), body)).await;
    assert_eq!(r.status, StatusCode::ACCEPTED);
    assert_eq!(r.body, r#"{"status":"queued"}"#);
    let frame: serde_json::Value = serde_json::from_str(&events.recv().await.unwrap()).unwrap();
    assert_eq!(
        frame,
        serde_json::json!({"type":"message.created","message":{"id":"m1","channelId":"c1","text":"hi"}})
    );
}

impl Fixture {
    fn state_hub_receiver(&self) -> tokio::sync::broadcast::Receiver<Arc<str>> {
        self.state.hub().subscribe()
    }
}

#[tokio::test]
async fn a_websocket_client_receives_published_messages() {
    let f = fixture();
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let router = f.service.clone();
    tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });

    let mut req = tokio_tungstenite::tungstenite::client::IntoClientRequest::into_client_request(
        format!("ws://{addr}/ws"),
    )
    .unwrap();
    req.headers_mut().insert(
        "authorization",
        format!("Bearer {}", token()).parse().unwrap(),
    );
    let (mut client, resp) = tokio_tungstenite::connect_async(req).await.unwrap();
    assert_eq!(resp.status(), StatusCode::SWITCHING_PROTOCOLS);
    assert_eq!(resp.headers().get("x-nexus-service").unwrap(), SERVICE);

    // The socket subscribes to the hub after the handshake; wait until the gauge shows it.
    let mut gauge = String::new();
    for _ in 0..100 {
        gauge = call(&f.admin, "GET", "/metrics").await.1;
        if gauge.contains(r#"nexus_realtime_connections{tenant="t1"} 1"#) {
            break;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    assert!(
        gauge.contains(r#"nexus_realtime_connections{tenant="t1"} 1"#),
        "{gauge}"
    );

    let body = r#"{"message":{"id":"m2","text":"hello"}}"#;
    let r = send(&f.service, publish_request(Some("messaging-client"), body)).await;
    assert_eq!(r.status, StatusCode::ACCEPTED);
    let frame = tokio::time::timeout(Duration::from_secs(2), client.next())
        .await
        .expect("a frame within 2 s")
        .unwrap()
        .unwrap();
    let frame: serde_json::Value = serde_json::from_str(frame.to_text().unwrap()).unwrap();
    assert_eq!(frame["type"], "message.created");
    assert_eq!(frame["message"]["id"], "m2");

    drop(client);
    for _ in 0..100 {
        gauge = call(&f.admin, "GET", "/metrics").await.1;
        if gauge.contains(r#"nexus_realtime_connections{tenant="t1"} 0"#) {
            break;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    assert!(
        gauge.contains(r#"nexus_realtime_connections{tenant="t1"} 0"#),
        "{gauge}"
    );
}

#[tokio::test]
async fn metrics_carry_tenant_and_count_service_requests_only() {
    let f = fixture();
    call(&f.admin, "GET", "/healthz").await;
    call(&f.service, "GET", "/ws").await;
    let (status, text) = call(&f.admin, "GET", "/metrics").await;
    assert_eq!(status, StatusCode::OK);

    let counter = text
        .lines()
        .find(|l| l.starts_with("http_requests_total{"))
        .expect("counter series");
    for part in [
        r#"tenant="t1""#,
        r#"route="/ws""#,
        r#"code="401""#,
        r#"method="GET""#,
    ] {
        assert!(counter.contains(part), "{counter} lacks {part}");
    }
    assert!(counter.ends_with(" 1"), "{counter}");
    assert!(
        !text.contains("/healthz"),
        "admin port must not be measured"
    );
    let samples: Vec<_> = text
        .lines()
        .filter(|l| !l.starts_with('#') && !l.is_empty())
        .collect();
    assert!(
        samples
            .iter()
            .any(|l| l.starts_with("nexus_realtime_connections{"))
    );
    for line in samples {
        assert!(line.contains(r#"tenant="t1""#), "{line}");
    }
}

#[tokio::test]
async fn one_request_yields_one_span_with_resource_and_no_token() {
    let f = fixture();
    let t = token_for(TENANT, "another-secret", now() + 60);
    let req = Request::builder()
        .uri("/ws")
        .header("authorization", format!("Bearer {t}"))
        .header(
            "traceparent",
            "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
        )
        .body(Body::empty())
        .unwrap();
    f.service.clone().oneshot(req).await.unwrap();

    let spans = f.capture.spans.get_finished_spans().unwrap();
    assert_eq!(spans.len(), 1);
    let span = &spans[0];
    assert_eq!(span.name, "GET /ws");
    assert_eq!(
        span.span_context.trace_id().to_string(),
        "4bf92f3577b34da6a3ce929d0e0e4736"
    );
    let attr = |k: &str| {
        span.attributes
            .iter()
            .find(|kv| kv.key.as_str() == k)
            .map(|kv| kv.value.clone())
    };
    assert_eq!(attr("http.request.method"), Some(Value::from("GET")));
    assert_eq!(attr("http.route"), Some(Value::from("/ws")));
    assert_eq!(attr("http.response.status_code"), Some(Value::I64(401)));
    assert_eq!(attr("auth_outcome"), Some(Value::from("invalid")));
    assert_eq!(attr("tls.client.san"), None);
    assert_eq!(span.status, Status::Unset);
    assert!(!format!("{:?}", span.attributes).contains(&t[..20]));

    let resource = f
        .capture
        .resource
        .lock()
        .unwrap()
        .clone()
        .expect("resource set");
    assert_eq!(resource.get(&Key::new("tenant")), Some(Value::from("t1")));
    assert_eq!(
        resource.get(&Key::new("service.name")),
        Some(Value::from(SERVICE))
    );
}

#[tokio::test]
async fn no_route_answers_501() {
    let f = fixture();
    for (method, path) in [("GET", "/ws"), ("POST", "/publish")] {
        let (status, body) = call(&f.service, method, path).await;
        assert_ne!(status, StatusCode::NOT_IMPLEMENTED, "{method} {path}");
        assert!(!body.contains("not implemented"));
    }
    assert_eq!(call(&f.admin, "GET", "/ws").await.0, StatusCode::NOT_FOUND);
}

fn parse(vars: &[(&str, &str)]) -> Result<Config, realtime_gateway::config::ConfigError> {
    Config::from_lookup(|name| {
        vars.iter()
            .find(|(k, _)| *k == name)
            .map(|(_, v)| (*v).to_owned())
    })
}

#[test]
fn config_defaults_hold() {
    let c = parse(&[("TENANT_NAME", "t1"), ("JWT_SECRET", "s")]).unwrap();
    assert_eq!(c.tenant, "t1");
    assert_eq!(c.port, 8443);
    assert_eq!(c.admin_port, 9090);
    assert_eq!(c.tls_dir.to_str(), Some("/etc/nexus/tls"));
    assert_eq!(c.otlp_endpoint, "http://otel-collector:4318");
    assert_eq!(c.backend, Backend::Memory);
    assert!(c.redis.is_none());
    assert!(c.internal_clients.is_empty());
}

#[test]
fn config_reads_redis_and_internal_clients_and_hides_secrets() {
    let c = parse(&[
        ("TENANT_NAME", "t1"),
        ("JWT_SECRET", "jwt-secret-value"),
        ("STORE_BACKEND", "redis"),
        ("REDIS_HOST", "redis"),
        ("REDIS_PORT", "6380"),
        ("REDIS_PASSWORD", "redis-password-value"),
        ("INTERNAL_CLIENTS", "messaging, other.example.com"),
    ])
    .unwrap();
    assert_eq!(c.backend, Backend::Redis);
    let r = c.redis.as_ref().unwrap();
    assert_eq!((r.host.as_str(), r.port), ("redis", 6380));
    assert_eq!(c.internal_clients, ["messaging", "other.example.com"]);
    for text in [c.log_line(), format!("{c:?}")] {
        assert!(
            !text.contains("jwt-secret-value") && !text.contains("redis-password-value"),
            "{text}"
        );
    }
}

#[test]
fn config_rejects_bad_tenant_and_bad_values() {
    assert!(parse(&[]).is_err());
    assert!(
        parse(&[("TENANT_NAME", "t1")]).is_err(),
        "JWT_SECRET is required"
    );
    let ok = [("TENANT_NAME", "t1"), ("JWT_SECRET", "s")];
    for bad in [
        "Upper",
        "-lead",
        "trail-",
        "has.dot",
        "under_score",
        &"a".repeat(57),
    ] {
        assert!(parse(&[("TENANT_NAME", bad), ok[1]]).is_err(), "{bad}");
    }
    assert!(parse(&[("TENANT_NAME", &"a".repeat(56)), ok[1]]).is_ok());
    for extra in [
        ("PORT", "0"),
        ("ADMIN_PORT", "x"),
        ("STORE_BACKEND", "postgres"),
        ("STORE_BACKEND", "redis"),
        ("INTERNAL_CLIENTS", "Not_A_Name"),
    ] {
        assert!(parse(&[ok[0], ok[1], extra]).is_err(), "{extra:?}");
    }
    assert!(
        parse(&[
            ok[0],
            ok[1],
            ("STORE_BACKEND", "redis"),
            ("REDIS_HOST", "redis")
        ])
        .is_err(),
        "REDIS_PASSWORD is required with redis"
    );
}
