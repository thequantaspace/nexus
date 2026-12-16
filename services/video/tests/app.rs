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

use axum::Router;
use axum::body::Body;
use axum::http::{HeaderMap, Request, StatusCode};
use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use http_body_util::BodyExt;
use opentelemetry::trace::{Status, TracerProvider as _};
use opentelemetry::{Key, Value};
use opentelemetry_sdk::Resource;
use opentelemetry_sdk::error::OTelSdkResult;
use opentelemetry_sdk::trace::{InMemorySpanExporter, SdkTracerProvider, SpanData, SpanExporter};
use ring::hmac;
use serde_json::json;
use tower::ServiceExt;
use video::app::{self, AppState, SERVICE};
use video::config::{Backend, Config};
use video::jwt::Verifier;
use video::rooms::MemoryRooms;
use video::telemetry::{self, Metrics};

const KEY: &str = "test-only-jwt-key";
const ALICE: &str = "6f1c2b0e-8a4d-4c3e-9b7a-2d5e1f0a9c41";

fn now() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64
}

/// A test-only HS256 token, signed as auth signs.
fn mint(key: &str, alg: &str, claims: serde_json::Value) -> String {
    let head = URL_SAFE_NO_PAD.encode(json!({"alg": alg, "typ": "JWT"}).to_string());
    let body = URL_SAFE_NO_PAD.encode(claims.to_string());
    let tag = hmac::sign(
        &hmac::Key::new(hmac::HMAC_SHA256, key.as_bytes()),
        format!("{head}.{body}").as_bytes(),
    );
    format!("{head}.{body}.{}", URL_SAFE_NO_PAD.encode(tag.as_ref()))
}

fn claims() -> serde_json::Value {
    json!({"iss": "nexus-auth", "aud": "nexus", "sub": ALICE, "tenant": "t1",
           "role": "member", "iat": now(), "exp": now() + 3600})
}

fn token() -> String {
    mint(KEY, "HS256", claims())
}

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
        .with_resource(telemetry::resource(SERVICE, "t1"))
        .build();
    let state = AppState::new(
        Metrics::new("t1").unwrap(),
        provider.tracer(SERVICE),
        Arc::new(MemoryRooms::default()),
        Verifier::new(KEY, "t1"),
        2,
    );
    Fixture {
        service: app::service_router(state.clone()),
        admin: app::admin_router(state.clone()),
        state,
        capture,
    }
}

struct Answer {
    status: StatusCode,
    headers: HeaderMap,
    body: String,
}

impl Answer {
    fn json(&self) -> serde_json::Value {
        serde_json::from_str(&self.body).unwrap()
    }
}

async fn send(
    router: &Router,
    method: &str,
    path: &str,
    token: Option<&str>,
    body: &str,
) -> Answer {
    let mut req = Request::builder().method(method).uri(path);
    if let Some(t) = token {
        req = req.header("authorization", format!("Bearer {t}"));
    }
    let resp = router
        .clone()
        .oneshot(req.body(Body::from(body.to_owned())).unwrap())
        .await
        .unwrap();
    let status = resp.status();
    let headers = resp.headers().clone();
    let body = resp.into_body().collect().await.unwrap().to_bytes();
    Answer {
        status,
        headers,
        body: String::from_utf8(body.to_vec()).unwrap(),
    }
}

async fn call(router: &Router, method: &str, path: &str) -> (StatusCode, String) {
    let a = send(router, method, path, None, "").await;
    (a.status, a.body)
}

#[tokio::test]
async fn admin_healthz_is_ok() {
    let f = fixture();
    let (status, body) = call(&f.admin, "GET", "/healthz").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body, r#"{"status":"ok"}"#);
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
        call(&f.admin, "GET", "/readyz").await.0,
        StatusCode::SERVICE_UNAVAILABLE
    );
    assert_eq!(
        call(&f.service, "GET", "/readyz").await.0,
        StatusCode::SERVICE_UNAVAILABLE
    );
}

#[tokio::test]
async fn metrics_carry_tenant_and_count_service_requests_only() {
    let f = fixture();
    call(&f.admin, "GET", "/healthz").await;
    call(&f.service, "GET", "/rooms/r1").await;
    let (status, text) = call(&f.admin, "GET", "/metrics").await;
    assert_eq!(status, StatusCode::OK);

    let counter = text
        .lines()
        .find(|l| l.starts_with("http_requests_total{"))
        .expect("counter series");
    for part in [
        r#"tenant="t1""#,
        r#"route="/rooms/{id}""#,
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
    for line in text
        .lines()
        .filter(|l| !l.starts_with('#') && !l.is_empty())
    {
        assert!(line.contains(r#"tenant="t1""#), "{line}");
    }
}

#[tokio::test]
async fn one_request_yields_one_span_with_resource() {
    let f = fixture();
    let req = Request::builder()
        .uri("/rooms/r1")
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
    assert_eq!(span.name, "GET /rooms/{id}");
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
    assert_eq!(attr("http.route"), Some(Value::from("/rooms/{id}")));
    assert_eq!(attr("http.response.status_code"), Some(Value::I64(401)));
    assert_eq!(attr("auth_outcome"), Some(Value::from("missing")));
    assert_eq!(attr("tls.client.san"), None);
    assert_eq!(span.status, Status::Unset);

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
async fn every_service_answer_names_the_service() {
    let f = fixture();
    for (method, path, code) in [
        ("POST", "/rooms", 401),
        ("GET", "/rooms/r1", 401),
        ("POST", "/rooms/r1/join", 401),
        ("DELETE", "/rooms", 405),
        ("GET", "/rooms/r1/join", 405),
        ("GET", "/nope", 404),
        ("GET", "/healthz", 200),
        ("GET", "/readyz", 503),
    ] {
        let a = send(&f.service, method, path, None, "").await;
        assert_eq!(a.status.as_u16(), code, "{method} {path}");
        assert_eq!(a.headers["x-nexus-service"], SERVICE, "{method} {path}");
        match code {
            401 => {
                assert_eq!(a.body, r#"{"error":"unauthorized"}"#);
                assert_eq!(a.headers["www-authenticate"], "Bearer");
            }
            404 => assert_eq!(a.body, r#"{"error":"not_found"}"#),
            405 => assert_eq!(a.body, r#"{"error":"method_not_allowed"}"#),
            _ => {}
        }
    }
    let a = send(&f.admin, "GET", "/healthz", None, "").await;
    assert!(!a.headers.contains_key("x-nexus-service"));
    assert_eq!(
        call(&f.admin, "GET", "/rooms/r1").await.0,
        StatusCode::NOT_FOUND
    );
    let (_, text) = call(&f.admin, "GET", "/metrics").await;
    assert!(text.contains(r#"route="unmatched""#) && text.contains(r#"code="404""#));
}

#[tokio::test]
async fn create_get_and_join_until_full() {
    let f = fixture();
    let t = token();
    let created = send(
        &f.service,
        "POST",
        "/rooms",
        Some(&t),
        r#"{"name":"Standup"}"#,
    )
    .await;
    assert_eq!(created.status, StatusCode::CREATED);
    let room = created.json();
    assert_eq!(room["name"], "Standup");
    assert_eq!(room["maxParticipants"], 2);
    assert_eq!(room["participants"], 0);
    assert!(room["createdAt"].as_str().unwrap().ends_with('Z'));
    let id = room["id"].as_str().unwrap().to_owned();
    assert!(video::jwt::is_uuid(&id));

    let got = send(&f.service, "GET", &format!("/rooms/{id}"), Some(&t), "").await;
    assert_eq!((got.status, got.json()), (StatusCode::OK, room.clone()));

    let mut participants = Vec::new();
    for n in 1..=2 {
        let j = send(
            &f.service,
            "POST",
            &format!("/rooms/{id}/join"),
            Some(&t),
            "",
        )
        .await;
        assert_eq!(j.status, StatusCode::CREATED);
        let body = j.json();
        assert_eq!(
            (body["roomId"].as_str(), body["participants"].as_u64()),
            (Some(id.as_str()), Some(n))
        );
        participants.push(body["participantId"].as_str().unwrap().to_owned());
    }
    assert_ne!(
        participants[0], participants[1],
        "each join is a new participant"
    );
    let full = send(
        &f.service,
        "POST",
        &format!("/rooms/{id}/join"),
        Some(&t),
        "",
    )
    .await;
    assert_eq!(
        (full.status, full.body.as_str()),
        (StatusCode::CONFLICT, r#"{"error":"room_full"}"#)
    );
    let got = send(&f.service, "GET", &format!("/rooms/{id}"), Some(&t), "").await;
    assert_eq!(got.json()["participants"], 2);
}

#[tokio::test]
async fn unknown_rooms_are_404() {
    let f = fixture();
    let t = token();
    for id in ["4c1b9f5e-1f53-4c34-a4b8-50ab2a0f6b8e", "r1"] {
        for (method, path) in [
            ("GET", format!("/rooms/{id}")),
            ("POST", format!("/rooms/{id}/join")),
        ] {
            let a = send(&f.service, method, &path, Some(&t), "").await;
            assert_eq!(
                (a.status, a.body.as_str()),
                (StatusCode::NOT_FOUND, r#"{"error":"room_not_found"}"#)
            );
        }
    }
}

#[tokio::test]
async fn bad_room_bodies_are_400() {
    let f = fixture();
    let t = token();
    let long = format!(r#"{{"name":"{}"}}"#, "a".repeat(81));
    for body in [
        "",
        "not json",
        "[]",
        "{}",
        r#"{"name":""}"#,
        r#"{"name":"  "}"#,
        r#"{"name":7}"#,
        r#"{"name":"a\nb"}"#,
        long.as_str(),
    ] {
        let a = send(&f.service, "POST", "/rooms", Some(&t), body).await;
        assert_eq!(
            (a.status, a.body.as_str()),
            (StatusCode::BAD_REQUEST, r#"{"error":"invalid_request"}"#),
            "{body}"
        );
    }
    // The token is checked before the body.
    assert_eq!(
        send(&f.service, "POST", "/rooms", None, "not json")
            .await
            .status,
        StatusCode::UNAUTHORIZED
    );
}

#[tokio::test]
async fn bad_tokens_are_401_on_every_route() {
    let f = fixture();
    let with = |k: &str, v: serde_json::Value| {
        let mut c = claims();
        c[k] = v;
        mint(KEY, "HS256", c)
    };
    let cases = [
        (
            "bad_signature",
            mint("another-tenants-key", "HS256", claims()),
        ),
        ("other_tenant", with("tenant", json!("t2"))),
        ("expired", with("exp", json!(now() - 31))),
        ("alg_none", mint(KEY, "none", claims())),
        ("iss", with("iss", json!("someone-else"))),
        ("aud", with("aud", json!("other"))),
        ("sub", with("sub", json!("not-a-uuid"))),
        ("garbage", "not.a.jwt".to_owned()),
    ];
    for (name, t) in cases {
        for (method, path) in [
            ("POST", "/rooms"),
            ("GET", "/rooms/r1"),
            ("POST", "/rooms/r1/join"),
        ] {
            let a = send(&f.service, method, path, Some(&t), r#"{"name":"x"}"#).await;
            assert_eq!(a.status, StatusCode::UNAUTHORIZED, "{name} {method} {path}");
        }
    }
    let leeway = with("exp", json!(now() - 10));
    assert_eq!(
        send(&f.service, "GET", "/rooms/r1", Some(&leeway), "")
            .await
            .status,
        StatusCode::NOT_FOUND
    );
}

#[test]
fn rfc3339_formats_unix_seconds() {
    assert_eq!(app::rfc3339(0), "1970-01-01T00:00:00Z");
    assert_eq!(app::rfc3339(1_797_336_000), "2026-12-15T12:00:00Z");
    assert_eq!(app::rfc3339(951_782_400), "2000-02-29T00:00:00Z");
}

fn parse(vars: &[(&str, &str)]) -> Result<Config, video::config::ConfigError> {
    Config::from_lookup(|name| {
        vars.iter()
            .find(|(k, _)| *k == name)
            .map(|(_, v)| (*v).to_owned())
    })
}

#[test]
fn config_defaults_hold() {
    let c = parse(&[("TENANT_NAME", "t1"), ("JWT_SECRET", "k")]).unwrap();
    assert_eq!(c.tenant, "t1");
    assert_eq!(c.port, 8443);
    assert_eq!(c.admin_port, 9090);
    assert_eq!(c.tls_dir.to_str(), Some("/etc/nexus/tls"));
    assert_eq!(c.otlp_endpoint, "http://otel-collector:4318");
    assert_eq!(c.max_participants, 50);
    assert_eq!(c.backend, Backend::Memory);
}

#[test]
fn config_rejects_bad_tenant_and_bad_values() {
    let base = [("TENANT_NAME", "t1"), ("JWT_SECRET", "k")];
    let with = |k: &'static str, v: &'static str| {
        let mut vars = base.to_vec();
        vars.retain(|(name, _)| *name != k);
        vars.push((k, v));
        parse(&vars)
    };
    assert!(parse(&[("JWT_SECRET", "k")]).is_err());
    assert!(
        parse(&[("TENANT_NAME", "t1")]).is_err(),
        "JWT_SECRET is required"
    );
    for bad in ["Upper", "-lead", "trail-", "has.dot", "under_score"] {
        assert!(with("TENANT_NAME", bad).is_err(), "{bad}");
    }
    assert!(with("PORT", "0").is_err());
    assert!(with("ADMIN_PORT", "x").is_err());
    assert!(with("STORE_BACKEND", "postgres").is_err());
    assert!(
        with("STORE_BACKEND", "redis").is_err(),
        "redis needs REDIS_HOST and REDIS_PASSWORD"
    );
    for bad in ["1", "0", "-3", "x", "2.5"] {
        assert!(with("MAX_PARTICIPANTS", bad).is_err(), "{bad}");
    }
    assert_eq!(with("MAX_PARTICIPANTS", "2").unwrap().max_participants, 2);
}

#[test]
fn redis_config_never_logs_or_prints_secrets() {
    let c = parse(&[
        ("TENANT_NAME", "t1"),
        ("JWT_SECRET", "jwt-key-value"),
        ("STORE_BACKEND", "redis"),
        ("REDIS_HOST", "redis"),
        ("REDIS_PORT", "6379"),
        ("REDIS_PASSWORD", "redis-password-value"),
    ])
    .unwrap();
    assert!(matches!(&c.backend, Backend::Redis { host, port: 6379, .. } if host == "redis"));
    for text in [c.log_line(), format!("{c:?}")] {
        assert!(
            !text.contains("jwt-key-value") && !text.contains("redis-password-value"),
            "{text}"
        );
    }
    assert!(c.log_line().contains(r#""store":"redis redis:6379""#));
}
