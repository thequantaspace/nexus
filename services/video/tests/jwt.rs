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

//! The shared vectors in nexus/tests/jwt/vectors.json, which every language's verifier passes.

use serde_json::Value;
use video::jwt::{AUDIENCE, ISSUER, LEEWAY_SECONDS, Verifier};

fn vectors() -> Value {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../tests/jwt/vectors.json");
    serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap()
}

#[test]
fn vectors_match_our_constants() {
    let v = vectors();
    assert_eq!(v["issuer"], ISSUER);
    assert_eq!(v["audience"], AUDIENCE);
    assert_eq!(v["leewaySeconds"], LEEWAY_SECONDS);
}

#[test]
fn valid_tokens_decode_to_their_claims() {
    let v = vectors();
    let verifier = Verifier::new(v["secret"].as_str().unwrap(), v["tenant"].as_str().unwrap());
    let now = v["now"].as_i64().unwrap();
    let cases = v["valid"]
        .as_array()
        .unwrap()
        .iter()
        .chain(v["sign"].as_array().unwrap());
    let mut n = 0;
    for case in cases {
        let claims = verifier
            .verify(case["token"].as_str().unwrap(), now)
            .unwrap_or_else(|e| panic!("{}: {e:?}", case["name"]));
        assert_eq!(
            Value::Object(claims.raw),
            case["claims"],
            "{}",
            case["name"]
        );
        n += 1;
    }
    assert!(n >= 3);
}

#[test]
fn invalid_tokens_are_rejected() {
    let v = vectors();
    let verifier = Verifier::new(v["secret"].as_str().unwrap(), v["tenant"].as_str().unwrap());
    let now = v["now"].as_i64().unwrap();
    let cases = v["invalid"].as_array().unwrap();
    assert!(cases.len() >= 10);
    for case in cases {
        assert!(
            verifier
                .verify(case["token"].as_str().unwrap(), now)
                .is_err(),
            "{} was accepted",
            case["name"]
        );
    }
}

#[test]
fn bearer_requires_the_scheme_and_a_token() {
    for bad in [
        None,
        Some(""),
        Some("Basic abc"),
        Some("Bearer"),
        Some("Bearer   "),
    ] {
        assert!(Verifier::bearer(bad).is_err(), "{bad:?}");
    }
    assert_eq!(Verifier::bearer(Some("Bearer a.b.c")), Ok("a.b.c"));
    assert_eq!(Verifier::bearer(Some("bearer a.b.c")), Ok("a.b.c"));
}
