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
use axum::http::{Request, StatusCode};
use http_body_util::BodyExt;
use opentelemetry::trace::{Status, TracerProvider as _};
use opentelemetry::{Key, Value};
use opentelemetry_sdk::Resource;
use opentelemetry_sdk::error::OTelSdkResult;
use opentelemetry_sdk::trace::{InMemorySpanExporter, SdkTracerProvider, SpanData, SpanExporter};
use tower::ServiceExt;
use video::app::{self, AppState, SERVICE};
use video::config::Config;
use video::telemetry::{self, Metrics};

const ROUTES: [(&str, &str); 3] = [
    ("POST", "/rooms"),
    ("POST", "/rooms/{id}/join"),
    ("GET", "/rooms/{id}"),
];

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
    let state = AppState::new(Metrics::new("t1").unwrap(), provider.tracer(SERVICE));
    Fixture {
        service: app::service_router(state.clone()),
        admin: app::admin_router(state.clone()),
        state,
        capture,
    }
}

async fn call(router: &Router, method: &str, path: &str) -> (StatusCode, String) {
    let req = Request::builder()
        .method(method)
        .uri(path)
        .body(Body::empty())
        .unwrap();
    let resp = router.clone().oneshot(req).await.unwrap();
    let status = resp.status();
    let body = resp.into_body().collect().await.unwrap().to_bytes();
    (status, String::from_utf8(body.to_vec()).unwrap())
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
        r#"code="501""#,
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
            .any(|l| l.starts_with("http_request_duration_seconds_bucket{"))
    );
    for line in samples {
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
    assert_eq!(attr("http.response.status_code"), Some(Value::I64(501)));
    assert_eq!(attr("tls.client.san"), None);
    assert_eq!(span.status, Status::error("501 Not Implemented"));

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
async fn doc_routes_answer_501_and_nothing_else_does() {
    let f = fixture();
    for (method, path) in ROUTES {
        let concrete = path.replace("{id}", "r1");
        let (status, body) = call(&f.service, method, &concrete).await;
        assert_eq!(status, StatusCode::NOT_IMPLEMENTED, "{method} {path}");
        assert_eq!(
            body,
            format!(r#"{{"error":"not implemented","service":"{SERVICE}"}}"#)
        );

        let wrong = if method == "GET" { "DELETE" } else { "GET" };
        let (status, _) = call(&f.service, wrong, &concrete).await;
        assert_ne!(status, StatusCode::NOT_IMPLEMENTED, "{wrong} {path}");
    }
    assert_eq!(
        call(&f.service, "GET", "/nope").await.0,
        StatusCode::NOT_FOUND
    );
    assert_eq!(
        call(&f.admin, "GET", "/nope").await.0,
        StatusCode::NOT_FOUND
    );
    assert_eq!(
        call(&f.admin, "GET", "/rooms/r1").await.0,
        StatusCode::NOT_FOUND
    );

    let (_, text) = call(&f.admin, "GET", "/metrics").await;
    assert!(text.contains(r#"route="unmatched""#) && text.contains(r#"code="404""#));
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
    let c = parse(&[("TENANT_NAME", "t1")]).unwrap();
    assert_eq!(c.tenant, "t1");
    assert_eq!(c.port, 8443);
    assert_eq!(c.admin_port, 9090);
    assert_eq!(c.tls_dir.to_str(), Some("/etc/nexus/tls"));
    assert_eq!(c.otlp_endpoint, "http://otel-collector:4318");
    assert_eq!(c.auth_url, None);
    assert_eq!(c.max_participants, 50);
}

#[test]
fn config_rejects_bad_tenant_and_bad_values() {
    assert!(parse(&[]).is_err());
    assert!(parse(&[("TENANT_NAME", "")]).is_err());
    for bad in [
        "Upper",
        "-lead",
        "trail-",
        "has.dot",
        "under_score",
        &"a".repeat(57),
    ] {
        assert!(parse(&[("TENANT_NAME", bad)]).is_err(), "{bad}");
    }
    assert!(parse(&[("TENANT_NAME", &"a".repeat(56))]).is_ok());
    assert!(parse(&[("TENANT_NAME", "t1"), ("PORT", "0")]).is_err());
    assert!(parse(&[("TENANT_NAME", "t1"), ("ADMIN_PORT", "x")]).is_err());
    assert!(parse(&[("TENANT_NAME", "t1"), ("AUTH_URL", "auth:8443")]).is_err());
    for bad in ["1", "0", "-3", "x", "2.5"] {
        assert!(
            parse(&[("TENANT_NAME", "t1"), ("MAX_PARTICIPANTS", bad)]).is_err(),
            "{bad}"
        );
    }
    let c = parse(&[("TENANT_NAME", "t1"), ("MAX_PARTICIPANTS", "2")]).unwrap();
    assert_eq!(c.max_participants, 2);
    let c = parse(&[("TENANT_NAME", "t1"), ("AUTH_URL", "https://auth:8443")]).unwrap();
    assert_eq!(c.auth_url.as_deref(), Some("https://auth:8443"));
}
