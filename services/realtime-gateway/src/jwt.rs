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

//! Verification of the HS256 tokens that auth issues (docs/auth.md, "Tokens").
//! The key is the UTF-8 bytes of `JWT_SECRET` as given; we never base64-decode it.

use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use ring::hmac;
use serde::{Deserialize, Serialize};

pub const ISSUER: &str = "nexus-auth";
pub const AUDIENCE: &str = "nexus";
/// Clock skew we allow on `exp`, in seconds.
pub const LEEWAY_SECS: i64 = 30;
const MAX_TOKEN_LEN: usize = 4096;

/// The claims auth signs. Every field is required.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Claims {
    pub iss: String,
    pub aud: String,
    pub sub: String,
    pub tenant: String,
    pub role: String,
    pub iat: i64,
    pub exp: i64,
}

/// Why a token was refused. It never carries the token.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Invalid {
    Malformed,
    Algorithm,
    Signature,
    Claims,
    Expired,
}

#[derive(Deserialize)]
struct Header {
    alg: String,
}

/// Checks tokens for one tenant with one key.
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

    /// Verifies the token at `now` (unix seconds): alg exactly HS256, the signature in constant
    /// time, then iss, aud, tenant and exp with `LEEWAY_SECS`.
    pub fn verify(&self, token: &str, now: i64) -> Result<Claims, Invalid> {
        if token.len() > MAX_TOKEN_LEN {
            return Err(Invalid::Malformed);
        }
        let mut parts = token.split('.');
        let (Some(header), Some(payload), Some(signature), None) =
            (parts.next(), parts.next(), parts.next(), parts.next())
        else {
            return Err(Invalid::Malformed);
        };
        let header: Header = decode(header)?;
        if header.alg != "HS256" {
            return Err(Invalid::Algorithm);
        }
        let signature = URL_SAFE_NO_PAD
            .decode(signature)
            .map_err(|_| Invalid::Malformed)?;
        let signed = &token[..header_and_payload_len(token)];
        hmac::verify(&self.key, signed.as_bytes(), &signature).map_err(|_| Invalid::Signature)?;
        let claims: Claims = decode(payload)?;
        if claims.iss != ISSUER || claims.aud != AUDIENCE || claims.tenant != self.tenant {
            return Err(Invalid::Claims);
        }
        if now > claims.exp.saturating_add(LEEWAY_SECS) {
            return Err(Invalid::Expired);
        }
        Ok(claims)
    }
}

fn header_and_payload_len(token: &str) -> usize {
    token.rfind('.').unwrap_or(0)
}

fn decode<T: for<'de> Deserialize<'de>>(segment: &str) -> Result<T, Invalid> {
    let bytes = URL_SAFE_NO_PAD
        .decode(segment)
        .map_err(|_| Invalid::Malformed)?;
    serde_json::from_slice(&bytes).map_err(|_| Invalid::Malformed)
}

/// Signs claims the way auth does. Only tests use it here: realtime-gateway never issues tokens.
pub fn sign(secret: &str, claims: &Claims) -> String {
    let header = URL_SAFE_NO_PAD.encode(br#"{"alg":"HS256","typ":"JWT"}"#);
    let payload = URL_SAFE_NO_PAD.encode(serde_json::to_vec(claims).expect("claims serialize"));
    let signing_input = format!("{header}.{payload}");
    let key = hmac::Key::new(hmac::HMAC_SHA256, secret.as_bytes());
    let tag = hmac::sign(&key, signing_input.as_bytes());
    format!("{signing_input}.{}", URL_SAFE_NO_PAD.encode(tag.as_ref()))
}
