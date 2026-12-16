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

//! HS256 JWT verification with `ring::hmac` and `base64`, no JWT crate (Addendum A.1).
//!
//! The key is the UTF-8 bytes of JWT_SECRET as given. We accept only `alg` HS256, compare the
//! signature in constant time (`ring::hmac::verify`), and check iss, aud, tenant and exp with 30 s
//! leeway. Errors are short codes for spans and logs; the token never leaves this module.

use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use ring::hmac;
use serde_json::{Map, Value};

pub const ISSUER: &str = "nexus-auth";
pub const AUDIENCE: &str = "nexus";
pub const LEEWAY_SECONDS: i64 = 30;

/// Why a token was refused. `code()` is what spans record as `auth_outcome`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Invalid {
    Missing,
    Malformed,
    BadAlg,
    BadSignature,
    BadClaims,
    WrongTenant,
    Expired,
}

impl Invalid {
    pub fn code(self) -> &'static str {
        match self {
            Invalid::Missing => "missing",
            Invalid::Malformed => "malformed",
            Invalid::BadAlg => "bad_alg",
            Invalid::BadSignature => "bad_signature",
            Invalid::BadClaims => "bad_claims",
            Invalid::WrongTenant => "wrong_tenant",
            Invalid::Expired => "expired",
        }
    }
}

/// A verified token's claims. `raw` holds the whole payload.
#[derive(Debug, Clone, PartialEq)]
pub struct Claims {
    pub sub: String,
    pub role: String,
    pub exp: i64,
    pub raw: Map<String, Value>,
}

/// The verifier for one tenant's key.
#[derive(Clone)]
pub struct Verifier {
    key: hmac::Key,
    tenant: String,
}

impl Verifier {
    pub fn new(secret: &str, tenant: &str) -> Self {
        Self {
            key: hmac::Key::new(hmac::HMAC_SHA256, secret.as_bytes()),
            tenant: tenant.to_owned(),
        }
    }

    /// The token from an `Authorization` header value: `Bearer <jwt>`.
    pub fn bearer(header: Option<&str>) -> Result<&str, Invalid> {
        let header = header.ok_or(Invalid::Missing)?;
        let (scheme, token) = header.split_once(' ').ok_or(Invalid::Missing)?;
        let token = token.trim();
        if !scheme.eq_ignore_ascii_case("bearer") || token.is_empty() {
            return Err(Invalid::Missing);
        }
        Ok(token)
    }

    /// Verifies `token` at unix time `now` (seconds).
    pub fn verify(&self, token: &str, now: i64) -> Result<Claims, Invalid> {
        let mut parts = token.split('.');
        let (Some(head), Some(body), Some(sig), None) =
            (parts.next(), parts.next(), parts.next(), parts.next())
        else {
            return Err(Invalid::Malformed);
        };
        let header = object(head)?;
        if header.get("alg").and_then(Value::as_str) != Some("HS256") {
            return Err(Invalid::BadAlg);
        }
        let signature = decode(sig)?;
        let signed = &token[..head.len() + 1 + body.len()];
        hmac::verify(&self.key, signed.as_bytes(), &signature)
            .map_err(|_| Invalid::BadSignature)?;

        let claims = object(body)?;
        let text = |k: &str| claims.get(k).and_then(Value::as_str);
        if text("iss") != Some(ISSUER) || text("aud") != Some(AUDIENCE) {
            return Err(Invalid::BadClaims);
        }
        if text("tenant") != Some(self.tenant.as_str()) {
            return Err(Invalid::WrongTenant);
        }
        let exp = claims
            .get("exp")
            .and_then(Value::as_f64)
            .ok_or(Invalid::BadClaims)?;
        if (now as f64) > exp + LEEWAY_SECONDS as f64 {
            return Err(Invalid::Expired);
        }
        let (Some(sub), Some(role)) = (text("sub"), text("role")) else {
            return Err(Invalid::BadClaims);
        };
        if !is_uuid(sub) {
            return Err(Invalid::BadClaims);
        }
        Ok(Claims {
            sub: sub.to_owned(),
            role: role.to_owned(),
            exp: exp as i64,
            raw: claims.clone(),
        })
    }
}

fn decode(segment: &str) -> Result<Vec<u8>, Invalid> {
    URL_SAFE_NO_PAD
        .decode(segment)
        .map_err(|_| Invalid::Malformed)
}

fn object(segment: &str) -> Result<Map<String, Value>, Invalid> {
    match serde_json::from_slice(&decode(segment)?) {
        Ok(Value::Object(map)) => Ok(map),
        _ => Err(Invalid::Malformed),
    }
}

/// A UUID in its canonical 8-4-4-4-12 hex form, either case.
pub fn is_uuid(s: &str) -> bool {
    s.len() == 36
        && s.bytes().enumerate().all(|(i, b)| match i {
            8 | 13 | 18 | 23 => b == b'-',
            _ => b.is_ascii_hexdigit(),
        })
}
