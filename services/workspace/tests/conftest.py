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
"""Shared test helpers: a test-only HS256 signer, as auth signs (Addendum A.1)."""

import base64
import hashlib
import hmac
import json
import time
import uuid

TEST_KEY = "test-only-jwt-key"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def mint(
    sub: uuid.UUID | str | None = None,
    *,
    key: str = TEST_KEY,
    tenant: str = "t1",
    alg: str = "HS256",
    ttl: int = 3600,
    **overrides: object,
) -> str:
    now = int(time.time())
    claims = {
        "iss": "nexus-auth",
        "aud": "nexus",
        "sub": str(sub or uuid.uuid4()),
        "tenant": tenant,
        "role": "member",
        "iat": now,
        "exp": now + ttl,
    }
    claims.update(overrides)
    head = _b64(json.dumps({"alg": alg, "typ": "JWT"}).encode())
    body = _b64(json.dumps(claims).encode())
    sig = hmac.new(key.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{_b64(sig)}"
