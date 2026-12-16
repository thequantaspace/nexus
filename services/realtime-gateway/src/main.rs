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

use std::io;
use std::net::SocketAddr;
use std::process::ExitCode;
use std::sync::Arc;
use std::time::Duration;

use axum_server::Handle;
use axum_server::tls_rustls::RustlsConfig;
use opentelemetry::trace::TracerProvider as _;
use realtime_gateway::app::{self, AppState, SERVICE};
use realtime_gateway::config::{Backend, Config};
use realtime_gateway::jwt::Verifier;
use realtime_gateway::pubsub::{self, Hub, MemoryPubSub, PubSub, RedisPubSub};
use realtime_gateway::resp;
use realtime_gateway::telemetry::{self, Metrics, log};
use rustls::RootCertStore;
use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{CertificateDer, PrivateKeyDer};
use rustls::server::WebPkiClientVerifier;
use serde_json::json;
use tokio::signal::unix::{SignalKind, signal};

const DRAIN: Duration = Duration::from_secs(5);
const GRACE: Duration = Duration::from_secs(10);

fn tls_config(dir: &std::path::Path) -> Result<RustlsConfig, Box<dyn std::error::Error>> {
    // We use ring because aws-lc-rs compiles aws-lc with cmake, which the slim builder lacks.
    // rustls 0.23.48 deprecated the ring provider (no post-quantum key exchange). Dropping this
    // #[allow(deprecated)] means switching to aws-lc-rs and adding cmake to the builder image.
    #[allow(deprecated)]
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let chain =
        CertificateDer::pem_file_iter(dir.join("tls.crt"))?.collect::<Result<Vec<_>, _>>()?;
    let key = PrivateKeyDer::from_pem_file(dir.join("tls.key"))?;
    let mut roots = RootCertStore::empty();
    for ca in CertificateDer::pem_file_iter(dir.join("ca.crt"))? {
        roots.add(ca?)?;
    }
    let verifier =
        WebPkiClientVerifier::builder_with_provider(roots.into(), provider.clone()).build()?;
    let mut config = rustls::ServerConfig::builder_with_provider(provider)
        .with_protocol_versions(&[&rustls::version::TLS13])?
        .with_client_cert_verifier(verifier)
        .with_single_cert(chain, key)?;
    config.alpn_protocols = vec![b"h2".to_vec(), b"http/1.1".to_vec()];
    Ok(RustlsConfig::from_config(Arc::new(config)))
}

async fn run() -> Result<(), Box<dyn std::error::Error>> {
    let config = Config::from_env()?;
    println!("{}", config.log_line());

    let tls = tls_config(&config.tls_dir)?;
    let provider = telemetry::otlp_provider(SERVICE, &config.tenant, &config.otlp_endpoint)?;
    let hub = Hub::new();
    let pubsub: Arc<dyn PubSub> = match (&config.backend, &config.redis) {
        (Backend::Redis, Some(redis)) => {
            let opts = resp::Options {
                host: redis.host.clone(),
                port: redis.port,
                password: redis.password.clone(),
                tls_dir: config.tls_dir.clone(),
            };
            let redis = RedisPubSub::new(opts.clone());
            tokio::spawn(pubsub::run_subscriber(
                opts,
                hub.clone(),
                redis.subscribed_flag(),
                |msg, e| {
                    log("warn", msg, json!({"error": e.to_string()}));
                },
            ));
            Arc::new(redis)
        }
        _ => Arc::new(MemoryPubSub::new(hub.clone())),
    };
    let state = AppState::new(
        Metrics::new(&config.tenant)?,
        provider.tracer(SERVICE),
        Verifier::new(&config.jwt_secret, &config.tenant),
        pubsub,
        hub,
        config.internal_clients.clone(),
    );

    let mut sigterm = signal(SignalKind::terminate())?;
    let mut sigint = signal(SignalKind::interrupt())?;

    let service_handle = Handle::new();
    let admin_handle = Handle::new();
    let service_addr = SocketAddr::from(([0, 0, 0, 0], config.port));
    let admin_addr = SocketAddr::from(([0, 0, 0, 0], config.admin_port));

    let mut service_server =
        axum_server::bind_rustls(service_addr, tls).handle(service_handle.clone());
    // Lets an HTTP/2 client (such as Envoy) open the WebSocket with extended CONNECT (RFC 8441).
    service_server
        .http_builder()
        .http2()
        .enable_connect_protocol();
    let mut service =
        tokio::spawn(service_server.serve(app::service_router(state.clone()).into_make_service()));
    let mut admin = tokio::spawn(
        axum_server::bind(admin_addr)
            .handle(admin_handle.clone())
            .serve(app::admin_router(state.clone()).into_make_service()),
    );

    let (Some(service_bound), Some(admin_bound)) = (
        service_handle.listening().await,
        admin_handle.listening().await,
    ) else {
        return Err(io::Error::other("could not bind a listener").into());
    };
    state.set_ready(true);
    log(
        "info",
        "listening",
        json!({"service_addr": service_bound.to_string(), "admin_addr": admin_bound.to_string()}),
    );

    tokio::select! {
        _ = sigterm.recv() => {}
        _ = sigint.recv() => {}
        r = &mut service => return Err(format!("service listener stopped: {r:?}").into()),
        r = &mut admin => return Err(format!("admin listener stopped: {r:?}").into()),
    }

    state.set_ready(false);
    log(
        "info",
        "shutting down",
        json!({"drain_seconds": DRAIN.as_secs()}),
    );
    tokio::time::sleep(DRAIN).await;
    service_handle.graceful_shutdown(Some(GRACE));
    admin_handle.graceful_shutdown(Some(GRACE));
    let _ = tokio::join!(service, admin);

    let flush =
        tokio::task::spawn_blocking(move || provider.shutdown_with_timeout(Duration::from_secs(3)));
    if let Ok(Err(e)) = flush.await {
        log("warn", "span flush failed", json!({"error": e.to_string()}));
    }
    log("info", "stopped", json!({}));
    Ok(())
}

#[tokio::main]
async fn main() -> ExitCode {
    match run().await {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            log("error", "fatal", json!({"error": e.to_string()}));
            ExitCode::FAILURE
        }
    }
}
