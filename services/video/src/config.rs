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

use std::fmt;
use std::path::PathBuf;

pub const DEFAULT_PORT: u16 = 8443;
pub const DEFAULT_ADMIN_PORT: u16 = 9090;
pub const DEFAULT_TLS_DIR: &str = "/etc/nexus/tls";
pub const DEFAULT_MAX_PARTICIPANTS: u32 = 50;
pub const MIN_MAX_PARTICIPANTS: u32 = 2;
pub const DEFAULT_OTLP_ENDPOINT: &str = "http://otel-collector:4318";

/// A credential from a Secret. `Debug` never prints it, so neither does the config.
#[derive(Clone, PartialEq, Eq)]
pub struct Secret(pub String);

impl fmt::Debug for Secret {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("<redacted>")
    }
}

/// Where rooms live (STORE_BACKEND).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Backend {
    /// One process only, for tests and the contract test.
    Memory,
    /// The tenant's Redis, from the redis-auth Secret, shared by every replica.
    Redis {
        host: String,
        port: u16,
        password: Secret,
    },
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Config {
    pub tenant: String,
    pub port: u16,
    pub admin_port: u16,
    pub tls_dir: PathBuf,
    pub otlp_endpoint: String,
    pub max_participants: u32,
    /// The HS256 key from auth-jwt, used as its UTF-8 bytes (Addendum A.1).
    pub jwt_secret: Secret,
    pub backend: Backend,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConfigError {
    pub var: &'static str,
    pub reason: String,
}

impl fmt::Display for ConfigError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "invalid {}: {}", self.var, self.reason)
    }
}

impl std::error::Error for ConfigError {}

fn err(var: &'static str, reason: impl Into<String>) -> ConfigError {
    ConfigError {
        var,
        reason: reason.into(),
    }
}

impl Config {
    pub fn from_env() -> Result<Self, ConfigError> {
        Self::from_lookup(|name| std::env::var(name).ok())
    }

    /// Parses config from a variable lookup. An empty value counts as unset.
    pub fn from_lookup(get: impl Fn(&str) -> Option<String>) -> Result<Self, ConfigError> {
        let get = |name: &str| get(name).filter(|v| !v.is_empty());

        let tenant = get("TENANT_NAME").ok_or_else(|| err("TENANT_NAME", "required"))?;
        validate_tenant(&tenant)?;

        let jwt_secret = Secret(get("JWT_SECRET").ok_or_else(|| err("JWT_SECRET", "required"))?);
        let backend = match get("STORE_BACKEND").as_deref() {
            None | Some("memory") => Backend::Memory,
            Some("redis") => Backend::Redis {
                host: get("REDIS_HOST").ok_or_else(|| err("REDIS_HOST", "required"))?,
                port: port(&get, "REDIS_PORT", 6379)?,
                password: Secret(
                    get("REDIS_PASSWORD").ok_or_else(|| err("REDIS_PASSWORD", "required"))?,
                ),
            },
            Some(other) => {
                return Err(err(
                    "STORE_BACKEND",
                    format!("{other:?} is not memory or redis"),
                ));
            }
        };
        let otlp_endpoint =
            get("OTEL_EXPORTER_OTLP_ENDPOINT").unwrap_or_else(|| DEFAULT_OTLP_ENDPOINT.to_owned());
        validate_url("OTEL_EXPORTER_OTLP_ENDPOINT", &otlp_endpoint)?;

        Ok(Self {
            tenant,
            port: port(&get, "PORT", DEFAULT_PORT)?,
            admin_port: port(&get, "ADMIN_PORT", DEFAULT_ADMIN_PORT)?,
            tls_dir: get("TLS_DIR")
                .unwrap_or_else(|| DEFAULT_TLS_DIR.to_owned())
                .into(),
            otlp_endpoint,
            max_participants: max_participants(&get)?,
            jwt_secret,
            backend,
        })
    }

    /// The effective config as one JSON line, without the JWT key or the Redis password.
    pub fn log_line(&self) -> String {
        let store = match &self.backend {
            Backend::Memory => "memory".to_owned(),
            Backend::Redis { host, port, .. } => format!("redis {host}:{port}"),
        };
        serde_json::json!({
            "level": "info",
            "msg": "startup config",
            "tenant": self.tenant,
            "port": self.port,
            "admin_port": self.admin_port,
            "tls_dir": self.tls_dir,
            "otel_exporter_otlp_endpoint": self.otlp_endpoint,
            "max_participants": self.max_participants,
            "store": store,
        })
        .to_string()
    }
}

fn port(
    get: &impl Fn(&str) -> Option<String>,
    var: &'static str,
    default: u16,
) -> Result<u16, ConfigError> {
    match get(var) {
        None => Ok(default),
        Some(v) => match v.parse::<u16>() {
            Ok(p) if p > 0 => Ok(p),
            _ => Err(err(var, format!("{v:?} is not a port between 1 and 65535"))),
        },
    }
}

fn max_participants(get: &impl Fn(&str) -> Option<String>) -> Result<u32, ConfigError> {
    match get("MAX_PARTICIPANTS") {
        None => Ok(DEFAULT_MAX_PARTICIPANTS),
        Some(v) => match v.parse::<u32>() {
            Ok(n) if n >= MIN_MAX_PARTICIPANTS => Ok(n),
            _ => Err(err(
                "MAX_PARTICIPANTS",
                format!("{v:?} is not an integer of at least {MIN_MAX_PARTICIPANTS}"),
            )),
        },
    }
}

fn validate_tenant(tenant: &str) -> Result<(), ConfigError> {
    let bytes = tenant.as_bytes();
    let alnum = |b: u8| b.is_ascii_lowercase() || b.is_ascii_digit();
    let ok = tenant.len() <= 56
        && alnum(bytes[0])
        && alnum(bytes[bytes.len() - 1])
        && bytes.iter().all(|&b| alnum(b) || b == b'-');
    if ok {
        Ok(())
    } else {
        Err(err(
            "TENANT_NAME",
            format!("{tenant:?} is not a DNS label of at most 56 characters"),
        ))
    }
}

fn validate_url(var: &'static str, url: &str) -> Result<(), ConfigError> {
    let host = url
        .strip_prefix("http://")
        .or_else(|| url.strip_prefix("https://"));
    match host {
        Some(h) if !h.is_empty() && !h.starts_with('/') => Ok(()),
        _ => Err(err(var, format!("{url:?} is not an http(s) URL"))),
    }
}
