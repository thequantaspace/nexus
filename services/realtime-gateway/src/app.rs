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

use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use axum::body::Bytes;
use axum::extract::ws::rejection::WebSocketUpgradeRejection;
use axum::extract::ws::{CloseFrame, Message, WebSocket, WebSocketUpgrade, close_code};
use axum::extract::{MatchedPath, Request, State};
use axum::http::{HeaderMap, HeaderValue, StatusCode, header};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use axum_server::tls::TlsInfo;
use opentelemetry::KeyValue;
use opentelemetry::propagation::{Extractor, TextMapPropagator};
use opentelemetry::trace::{Span, SpanKind, Status, Tracer};
use opentelemetry_sdk::propagation::TraceContextPropagator;
use opentelemetry_sdk::trace::SdkTracer;
use serde_json::json;
use tokio::sync::broadcast::{self, error::RecvError};
use x509_parser::extensions::GeneralName;

use crate::jwt::{self, Verifier};
use crate::pubsub::{Hub, PubSub};
use crate::telemetry::{Metrics, log};

pub const SERVICE: &str = "realtime-gateway";
/// The header on every service-port response that names the service that answered.
pub const SERVICE_HEADER: &str = "x-nexus-service";
/// The frame type for a new message.
pub const MESSAGE_CREATED: &str = "message.created";

const UNMATCHED: &str = "unmatched";
const READINESS_TIMEOUT: Duration = Duration::from_secs(1);

/// The result of the token check, for the request span. Never the token itself.
#[derive(Clone, Copy)]
struct AuthOutcome(&'static str);

#[derive(Clone)]
pub struct AppState {
    metrics: Metrics,
    tracer: SdkTracer,
    ready: Arc<AtomicBool>,
    verifier: Arc<Verifier>,
    pubsub: Arc<dyn PubSub>,
    hub: Hub,
    internal_clients: Arc<[String]>,
}

impl AppState {
    pub fn new(
        metrics: Metrics,
        tracer: SdkTracer,
        verifier: Verifier,
        pubsub: Arc<dyn PubSub>,
        hub: Hub,
        internal_clients: Vec<String>,
    ) -> Self {
        Self {
            metrics,
            tracer,
            ready: Arc::new(AtomicBool::new(false)),
            verifier: Arc::new(verifier),
            pubsub,
            hub,
            internal_clients: internal_clients.into(),
        }
    }

    pub fn set_ready(&self, ready: bool) {
        self.ready.store(ready, Ordering::SeqCst);
    }

    /// This replica's hub, which every socket listens on.
    pub fn hub(&self) -> &Hub {
        &self.hub
    }
}

/// The router for the mTLS port. Every request is measured and traced, and every response
/// names the service.
pub fn service_router(state: AppState) -> Router {
    Router::new()
        .route("/healthz", get(healthz))
        .route("/readyz", get(readyz))
        // CONNECT is the HTTP/2 form of the WebSocket handshake (RFC 8441).
        .route("/ws", get(ws).connect(ws))
        .route("/publish", post(publish))
        .fallback(not_found)
        .layer(middleware::from_fn_with_state(state.clone(), observe))
        .with_state(state)
}

/// The router for the plain admin port. It is not measured or traced.
pub fn admin_router(state: AppState) -> Router {
    Router::new()
        .route("/healthz", get(healthz))
        .route("/readyz", get(readyz))
        .route("/metrics", get(metrics))
        .fallback(not_found)
        .with_state(state)
}

async fn healthz() -> Json<serde_json::Value> {
    Json(json!({"status": "ok"}))
}

async fn readyz(State(state): State<AppState>) -> Response {
    let ready = state.ready.load(Ordering::SeqCst)
        && state.pubsub.subscribed()
        && matches!(
            tokio::time::timeout(READINESS_TIMEOUT, state.pubsub.ping()).await,
            Ok(Ok(()))
        );
    if ready {
        Json(json!({"status": "ready"})).into_response()
    } else {
        (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({"status": "not ready"})),
        )
            .into_response()
    }
}

async fn metrics(State(state): State<AppState>) -> Response {
    (
        [(
            header::CONTENT_TYPE,
            "text/plain; version=0.0.4; charset=utf-8",
        )],
        state.metrics.render(),
    )
        .into_response()
}

fn error(status: StatusCode, code: &str) -> Response {
    (status, Json(json!({"error": code}))).into_response()
}

async fn not_found() -> Response {
    error(StatusCode::NOT_FOUND, "not_found")
}

fn unauthorized(outcome: &'static str) -> Response {
    let mut r = error(StatusCode::UNAUTHORIZED, "unauthorized");
    r.headers_mut()
        .insert(header::WWW_AUTHENTICATE, HeaderValue::from_static("Bearer"));
    r.extensions_mut().insert(AuthOutcome(outcome));
    r
}

fn now() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| i64::try_from(d.as_secs()).unwrap_or(i64::MAX))
}

/// The bearer token from `Authorization`. We take no query-string token: URLs end up in the
/// gateway's access logs.
fn token(headers: &HeaderMap) -> Option<&str> {
    let value = headers.get(header::AUTHORIZATION)?.to_str().ok()?;
    let (scheme, token) = value.split_once(' ')?;
    scheme
        .eq_ignore_ascii_case("bearer")
        .then_some(token.trim())
}

/// GET /ws: the token is checked before the upgrade, so an anonymous caller gets 401 whether or
/// not it asked to upgrade, and an authenticated plain request gets 426.
async fn ws(
    State(state): State<AppState>,
    headers: HeaderMap,
    upgrade: Result<WebSocketUpgrade, WebSocketUpgradeRejection>,
) -> Response {
    let Some(token) = token(&headers) else {
        return unauthorized("missing");
    };
    let claims = match state.verifier.verify(token, now()) {
        Ok(c) => c,
        Err(_) => return unauthorized("invalid"),
    };
    let mut response = match upgrade {
        Ok(upgrade) => {
            // Subscribed before the 101 goes out, so no event published after it is missed.
            let events = state.hub.subscribe();
            upgrade
                .on_upgrade(move |socket| serve_socket(state, socket, events, claims.exp))
                .into_response()
        }
        Err(_) => error(StatusCode::UPGRADE_REQUIRED, "upgrade_required"),
    };
    response.extensions_mut().insert(AuthOutcome("ok"));
    response
}

/// Decrements the connection gauge however the socket task ends.
struct Connected(Metrics);

impl Drop for Connected {
    fn drop(&mut self) {
        self.0.connections.dec();
    }
}

/// Sends every event to the socket until the client leaves or its token expires. Channels are
/// public inside a tenant, so every socket gets every event. Client frames are ignored.
async fn serve_socket(
    state: AppState,
    mut socket: WebSocket,
    mut events: broadcast::Receiver<Arc<str>>,
    exp: i64,
) {
    state.metrics.connections.inc();
    let _connected = Connected(state.metrics.clone());
    let remaining = (exp + jwt::LEEWAY_SECS - now()).max(0);
    let expiry = tokio::time::sleep(Duration::from_secs(remaining.unsigned_abs()));
    tokio::pin!(expiry);
    loop {
        tokio::select! {
            event = events.recv() => match event {
                Ok(frame) => {
                    if socket.send(Message::Text(frame.as_ref().into())).await.is_err() {
                        return;
                    }
                }
                Err(RecvError::Lagged(_)) => {}
                Err(RecvError::Closed) => return,
            },
            incoming = socket.recv() => match incoming {
                Some(Ok(Message::Close(_)) | Err(_)) | None => return,
                Some(Ok(_)) => {}
            },
            () = &mut expiry => {
                let _ = socket
                    .send(Message::Close(Some(CloseFrame {
                        code: close_code::POLICY,
                        reason: "token expired".into(),
                    })))
                    .await;
                return;
            }
        }
    }
}

/// POST /publish (internal, messaging only): `{"message": {...}}` becomes a `message.created`
/// frame on every replica. We never log the message.
async fn publish(
    State(state): State<AppState>,
    tls: Option<axum::Extension<Arc<TlsInfo>>>,
    body: Bytes,
) -> Response {
    let allowed = tls
        .and_then(|axum::Extension(info)| info.peer_certificates.first().cloned())
        .is_some_and(|der| internal_client(&der, &state.internal_clients));
    if !allowed {
        return error(StatusCode::FORBIDDEN, "forbidden_client");
    }
    let message = match serde_json::from_slice::<serde_json::Value>(&body) {
        Ok(serde_json::Value::Object(mut body)) => match body.remove("message") {
            Some(m @ serde_json::Value::Object(_)) => m,
            _ => return error(StatusCode::BAD_REQUEST, "invalid_request"),
        },
        _ => return error(StatusCode::BAD_REQUEST, "invalid_request"),
    };
    let frame = json!({"type": MESSAGE_CREATED, "message": message}).to_string();
    match state.pubsub.publish(&frame).await {
        Ok(()) => (StatusCode::ACCEPTED, Json(json!({"status": "queued"}))).into_response(),
        Err(e) => {
            log("error", "publish failed", json!({"error": e.to_string()}));
            error(StatusCode::SERVICE_UNAVAILABLE, "unavailable")
        }
    }
}

/// The internal-client rule every Nexus service applies: the (already verified) client
/// certificate carries the clientAuth extended key usage and a DNS SAN equal to an allowed name.
pub fn internal_client(der: &[u8], allowed: &[String]) -> bool {
    let Ok((_, cert)) = x509_parser::parse_x509_certificate(der) else {
        return false;
    };
    let client_auth = matches!(cert.extended_key_usage(), Ok(Some(eku)) if eku.value.client_auth);
    let named = matches!(cert.subject_alternative_name(), Ok(Some(san))
        if san.value.general_names.iter().any(|n| matches!(n, GeneralName::DNSName(d) if allowed.iter().any(|a| a == d))));
    client_auth && named
}

struct HeaderExtractor<'a>(&'a HeaderMap);

impl Extractor for HeaderExtractor<'_> {
    fn get(&self, key: &str) -> Option<&str> {
        self.0.get(key).and_then(|v| v.to_str().ok())
    }

    fn keys(&self) -> Vec<&str> {
        self.0.keys().map(|k| k.as_str()).collect()
    }
}

/// The first subject alternative name of a DER certificate.
pub fn first_san(der: &[u8]) -> Option<String> {
    let (_, cert) = x509_parser::parse_x509_certificate(der).ok()?;
    let san = cert.subject_alternative_name().ok()??;
    san.value.general_names.iter().find_map(|name| match name {
        GeneralName::DNSName(s) | GeneralName::RFC822Name(s) | GeneralName::URI(s) => {
            Some((*s).to_owned())
        }
        _ => None,
    })
}

/// One server span, one counter increment and one histogram observation per request, and the
/// service header on every response.
async fn observe(State(state): State<AppState>, req: Request, next: Next) -> Response {
    let start = Instant::now();
    let method = req.method().as_str().to_owned();
    let route = req
        .extensions()
        .get::<MatchedPath>()
        .map_or_else(|| UNMATCHED.to_owned(), |m| m.as_str().to_owned());
    let san = req
        .extensions()
        .get::<Arc<TlsInfo>>()
        .and_then(|info| info.peer_certificates.first())
        .and_then(|der| first_san(der));
    let parent = TraceContextPropagator::new().extract(&HeaderExtractor(req.headers()));

    let mut span = state
        .tracer
        .span_builder(format!("{method} {route}"))
        .with_kind(SpanKind::Server)
        .with_attributes([
            KeyValue::new("http.request.method", method.clone()),
            KeyValue::new("http.route", route.clone()),
        ])
        .start_with_context(&state.tracer, &parent);
    if let Some(san) = san {
        span.set_attribute(KeyValue::new("tls.client.san", san));
    }

    let mut response = next.run(req).await;
    response
        .headers_mut()
        .insert(SERVICE_HEADER, HeaderValue::from_static(SERVICE));

    let code = response.status();
    span.set_attribute(KeyValue::new(
        "http.response.status_code",
        i64::from(code.as_u16()),
    ));
    if let Some(AuthOutcome(outcome)) = response.extensions().get::<AuthOutcome>() {
        span.set_attribute(KeyValue::new("auth_outcome", *outcome));
    }
    if code.is_server_error() {
        span.set_status(Status::error(code.to_string()));
    }
    span.end();

    state
        .metrics
        .requests
        .with_label_values(&[&method, &route, code.as_str()])
        .inc();
    state
        .metrics
        .duration
        .with_label_values(&[&method, &route])
        .observe(start.elapsed().as_secs_f64());
    response
}
