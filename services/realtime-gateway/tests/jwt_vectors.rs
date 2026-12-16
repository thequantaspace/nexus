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

//! The shared JWT vectors in tests/jwt/vectors.json, which every Nexus service passes.

use realtime_gateway::jwt::{self, Claims, Verifier};
use serde::Deserialize;

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Vectors {
    secret: String,
    tenant: String,
    now: i64,
    leeway_seconds: i64,
    sign: Vec<Signed>,
    valid: Vec<Signed>,
    invalid: Vec<Invalid>,
}

#[derive(Deserialize)]
struct Signed {
    name: String,
    token: String,
    claims: Claims,
}

#[derive(Deserialize)]
struct Invalid {
    name: String,
    token: String,
}

#[test]
fn shared_vectors_pass() {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../tests/jwt/vectors.json");
    let v: Vectors = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
    assert_eq!(v.leeway_seconds, jwt::LEEWAY_SECS);
    let verifier = Verifier::new(&v.secret, &v.tenant);
    for s in &v.sign {
        assert_eq!(jwt::sign(&v.secret, &s.claims), s.token, "sign {}", s.name);
    }
    for c in v.sign.iter().chain(&v.valid) {
        assert_eq!(
            verifier.verify(&c.token, v.now).as_ref(),
            Ok(&c.claims),
            "valid {}",
            c.name
        );
    }
    for c in &v.invalid {
        assert!(
            verifier.verify(&c.token, v.now).is_err(),
            "invalid {} was accepted",
            c.name
        );
    }
    println!(
        "jwt vectors: {} sign, {} valid, {} invalid passed",
        v.sign.len(),
        v.valid.len(),
        v.invalid.len()
    );
}
