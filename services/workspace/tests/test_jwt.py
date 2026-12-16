# Copyright 2026 The Nexus Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""The shared vectors in nexus/tests/jwt/vectors.json, which every language's verifier passes."""

import json
import pathlib

import pytest

from workspace import jwt

VECTORS = json.loads(
    (pathlib.Path(__file__).resolve().parents[3] / "tests" / "jwt" / "vectors.json").read_text()
)


def _verify(token: str) -> jwt.Claims:
    return jwt.verify(token, VECTORS["secret"], VECTORS["tenant"], now=VECTORS["now"])


def test_vectors_match_our_constants():
    assert (VECTORS["issuer"], VECTORS["audience"]) == (jwt.ISSUER, jwt.AUDIENCE)
    assert VECTORS["leewaySeconds"] == jwt.LEEWAY_SECONDS


@pytest.mark.parametrize("case", VECTORS["valid"] + VECTORS["sign"], ids=lambda c: c["name"])
def test_valid_tokens_decode_to_their_claims(case):
    claims = _verify(case["token"])
    assert claims.raw == case["claims"]
    assert str(claims.sub) == case["claims"]["sub"] and claims.role == case["claims"]["role"]


@pytest.mark.parametrize("case", VECTORS["invalid"], ids=lambda c: c["name"])
def test_invalid_tokens_are_rejected(case):
    with pytest.raises(jwt.InvalidToken):
        _verify(case["token"])


@pytest.mark.parametrize("header", [None, "", "Basic abc", "Bearer", "Bearer   ", "bearer"])
def test_bearer_token_requires_the_scheme_and_a_token(header):
    with pytest.raises(jwt.InvalidToken) as err:
        jwt.bearer_token(header)
    assert err.value.reason == "missing"


def test_bearer_token_returns_the_token():
    assert jwt.bearer_token("Bearer a.b.c") == "a.b.c"
    assert jwt.bearer_token("bearer a.b.c") == "a.b.c"


def test_reasons_are_codes_not_token_text():
    token = VECTORS["invalid"][0]["token"]
    with pytest.raises(jwt.InvalidToken) as err:
        _verify(token)
    assert token not in str(err.value) and err.value.reason in {"bad_signature", "malformed"}
