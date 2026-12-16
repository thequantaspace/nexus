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

//! The two routers: the mTLS service port (the rooms API, docs/video.md) and the plain admin port.
//!
//! Every rooms route verifies the caller's HS256 JWT first, then works through the RoomStore trait.

use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use axum::body::Bytes;
use axum::extract::{MatchedPath, Path, Request, State};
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
use ring::rand::{SecureRandom, SystemRandom};
use serde_json::{Value, json};
use x509_parser::extensions::GeneralName;

use crate::jwt::{self, Verifier};
use crate::rooms::{JoinError, Room, RoomStore};
use crate::telemetry::Metrics;

pub const SERVICE: &str = "video-calls";
pub const SERVICE_HEADER: &str = "x-nexus-service";
pub const MAX_ROOM_NAME: usize = 80;
const READY_PING: Duration = Duration::from_secs(1);

const UNMATCHED: &str = "unmatched";

#[derive(Clone)]
pub struct AppState {
    metrics: Metrics,
    tracer: SdkTracer,
    ready: Arc<AtomicBool>,
    store: Arc<dyn RoomStore>,
    verifier: Verifier,
    max_participants: u32,
}

impl AppState {
    pub fn new(
        metrics: Metrics,
        tracer: SdkTracer,
        store: Arc<dyn RoomStore>,
        verifier: Verifier,
        max_participants: u32,
    ) -> Self {
        Self {
            metrics,
            tracer,
            ready: Arc::new(AtomicBool::new(false)),
            store,
            verifier,
            max_participants,
        }
    }

    pub fn set_ready(&self, ready: bool) {
        self.ready.store(ready, Ordering::SeqCst);
    }
}

/// The router for the mTLS port. Every request is measured and traced.
pub fn service_router(state: AppState) -> Router {
    Router::new()
        .route("/healthz", get(healthz))
        .route("/readyz", get(readyz))
        .route("/rooms", post(create_room))
        .route("/rooms/{id}/join", post(join_room))
        .route("/rooms/{id}", get(get_room))
        .fallback(not_found)
        .method_not_allowed_fallback(method_not_allowed)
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

/// Ready once the listeners are up and the store answers a ping within 1 s.
async fn readyz(State(state): State<AppState>) -> Response {
    let ready = state.ready.load(Ordering::SeqCst)
        && matches!(
            tokio::time::timeout(READY_PING, state.store.ping()).await,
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

async fn method_not_allowed() -> Response {
    error(StatusCode::METHOD_NOT_ALLOWED, "method_not_allowed")
}

/// The outcome of the JWT check, carried to the span on the response.
#[derive(Clone, Copy)]
struct AuthOutcome(&'static str);

fn unix_now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| d.as_secs())
}

/// Verifies the bearer token, or answers 401 with `WWW-Authenticate: Bearer`.
fn authenticate(state: &AppState, headers: &HeaderMap) -> Result<jwt::Claims, Response> {
    let header = headers
        .get(header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok());
    let verified = Verifier::bearer(header).and_then(|token| {
        state
            .verifier
            .verify(token, i64::try_from(unix_now()).unwrap_or(i64::MAX))
    });
    verified.map_err(|invalid| {
        let mut resp = error(StatusCode::UNAUTHORIZED, "unauthorized");
        resp.headers_mut()
            .insert(header::WWW_AUTHENTICATE, HeaderValue::from_static("Bearer"));
        resp.extensions_mut().insert(AuthOutcome(invalid.code()));
        resp
    })
}

fn ok(status: StatusCode, body: Value) -> Response {
    let mut resp = (status, Json(body)).into_response();
    resp.extensions_mut().insert(AuthOutcome("ok"));
    resp
}

fn failed(status: StatusCode, code: &str) -> Response {
    let mut resp = error(status, code);
    resp.extensions_mut().insert(AuthOutcome("ok"));
    resp
}

fn unavailable() -> Response {
    failed(StatusCode::SERVICE_UNAVAILABLE, "unavailable")
}

fn room_json(room: &Room) -> Value {
    json!({
        "id": room.id,
        "name": room.name,
        "maxParticipants": room.max_participants,
        "participants": room.participants,
        "createdAt": rfc3339(room.created_at),
    })
}

/// `{name}`: 1 to 80 characters, none of them control characters.
fn room_name(body: &[u8]) -> Option<String> {
    let value: Value = serde_json::from_slice(body).ok()?;
    let name = value.as_object()?.get("name")?.as_str()?;
    let valid = !name.trim().is_empty()
        && name.chars().count() <= MAX_ROOM_NAME
        && !name.chars().any(char::is_control);
    valid.then(|| name.to_owned())
}

async fn create_room(State(state): State<AppState>, headers: HeaderMap, body: Bytes) -> Response {
    if let Err(resp) = authenticate(&state, &headers) {
        return resp;
    }
    let Some(name) = room_name(&body) else {
        return failed(StatusCode::BAD_REQUEST, "invalid_request");
    };
    let Some(id) = new_uuid() else {
        return unavailable();
    };
    let room = Room {
        id,
        name,
        max_participants: state.max_participants,
        participants: 0,
        created_at: unix_now(),
    };
    match state.store.create(room.clone()).await {
        Ok(()) => ok(StatusCode::CREATED, room_json(&room)),
        Err(_) => unavailable(),
    }
}

async fn get_room(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> Response {
    if let Err(resp) = authenticate(&state, &headers) {
        return resp;
    }
    if !jwt::is_uuid(&id) {
        return failed(StatusCode::NOT_FOUND, "room_not_found");
    }
    match state.store.get(&id.to_ascii_lowercase()).await {
        Ok(Some(room)) => ok(StatusCode::OK, room_json(&room)),
        Ok(None) => failed(StatusCode::NOT_FOUND, "room_not_found"),
        Err(_) => unavailable(),
    }
}

async fn join_room(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> Response {
    if let Err(resp) = authenticate(&state, &headers) {
        return resp;
    }
    if !jwt::is_uuid(&id) {
        return failed(StatusCode::NOT_FOUND, "room_not_found");
    }
    let id = id.to_ascii_lowercase();
    let Some(participant) = new_uuid() else {
        return unavailable();
    };
    match state.store.join(&id).await {
        Ok(n) => ok(
            StatusCode::CREATED,
            json!({"roomId": id, "participantId": participant, "participants": n}),
        ),
        Err(JoinError::NotFound) => failed(StatusCode::NOT_FOUND, "room_not_found"),
        Err(JoinError::Full) => failed(StatusCode::CONFLICT, "room_full"),
        Err(JoinError::Unavailable(_)) => unavailable(),
    }
}

/// A random (version 4) UUID from the system's secure random source.
pub fn new_uuid() -> Option<String> {
    let mut b = [0u8; 16];
    SystemRandom::new().fill(&mut b).ok()?;
    b[6] = (b[6] & 0x0f) | 0x40;
    b[8] = (b[8] & 0x3f) | 0x80;
    let hex: String = b.iter().map(|x| format!("{x:02x}")).collect();
    Some(format!(
        "{}-{}-{}-{}-{}",
        &hex[..8],
        &hex[8..12],
        &hex[12..16],
        &hex[16..20],
        &hex[20..]
    ))
}

/// Unix seconds as RFC 3339 UTC, such as `2026-12-15T10:00:00Z`.
pub fn rfc3339(secs: u64) -> String {
    let days = i64::try_from(secs / 86_400).unwrap_or(0);
    let rem = secs % 86_400;
    // Howard Hinnant's civil_from_days.
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}Z",
        rem / 3600,
        rem % 3600 / 60,
        rem % 60
    )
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

/// One server span, one counter increment, one histogram observation and the X-Nexus-Service
/// header per request.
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
    // The routing proof (Addendum A.1): every answer on 8443 names its service, the router's own
    // 404 and 405 included.
    response
        .headers_mut()
        .insert(SERVICE_HEADER, HeaderValue::from_static(SERVICE));
    if let Some(AuthOutcome(outcome)) = response.extensions().get::<AuthOutcome>() {
        span.set_attribute(KeyValue::new("auth_outcome", *outcome));
    }

    let code = response.status();
    span.set_attribute(KeyValue::new(
        "http.response.status_code",
        i64::from(code.as_u16()),
    ));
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
