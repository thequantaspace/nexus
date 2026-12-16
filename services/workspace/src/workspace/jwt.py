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
"""HS256 JWT verification with the standard library (Addendum A.1), no JWT package.

The key is the UTF-8 bytes of JWT_SECRET as given. We accept only alg HS256, compare the
signature in constant time, and check iss, aud, tenant and exp (30 s leeway). The token itself
never leaves this module: callers get the claims or an InvalidToken whose reason is a short code
for spans and logs.
"""

import base64
import binascii
import hashlib
import hmac
import json
import re
import time
import uuid
from dataclasses import dataclass, field

ISSUER = "nexus-auth"
AUDIENCE = "nexus"
LEEWAY_SECONDS = 30
_SEGMENT = re.compile(r"^[A-Za-z0-9_-]+$")


class InvalidToken(Exception):
    """Missing, malformed, forged, expired or another tenant's token. `reason` is a code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Claims:
    sub: uuid.UUID
    role: str
    exp: int
    raw: dict = field(compare=False, repr=False)


def _b64decode(segment: str) -> bytes:
    if not _SEGMENT.match(segment):
        raise InvalidToken("malformed")
    try:
        return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
    except binascii.Error, ValueError:
        raise InvalidToken("malformed") from None


def _json_object(segment: str) -> dict:
    try:
        value = json.loads(_b64decode(segment))
    except UnicodeDecodeError, ValueError:
        raise InvalidToken("malformed") from None
    if not isinstance(value, dict):
        raise InvalidToken("malformed")
    return value


def _number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def verify(token: str, secret: str, tenant: str, now: float | None = None) -> Claims:
    """Returns the claims of a valid token, or raises InvalidToken."""
    parts = token.split(".")
    if len(parts) != 3:
        raise InvalidToken("malformed")
    header = _json_object(parts[0])
    if header.get("alg") != "HS256":
        raise InvalidToken("bad_alg")
    signature = _b64decode(parts[2])
    if not _SEGMENT.match(parts[1]):
        # Checked before the ASCII encode below, so a non-ASCII payload is malformed, not a 500.
        raise InvalidToken("malformed")
    signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
    expected = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    if not hmac.compare_digest(signature, expected):
        raise InvalidToken("bad_signature")

    claims = _json_object(parts[1])
    if claims.get("iss") != ISSUER or claims.get("aud") != AUDIENCE:
        raise InvalidToken("bad_claims")
    if claims.get("tenant") != tenant:
        raise InvalidToken("wrong_tenant")
    exp = claims.get("exp")
    if not _number(exp):
        raise InvalidToken("bad_claims")
    if (time.time() if now is None else now) > exp + LEEWAY_SECONDS:
        raise InvalidToken("expired")
    role = claims.get("role")
    sub = claims.get("sub")
    if not isinstance(role, str) or not isinstance(sub, str):
        raise InvalidToken("bad_claims")
    try:
        subject = uuid.UUID(sub)
    except ValueError:
        raise InvalidToken("bad_claims") from None
    return Claims(sub=subject, role=role, exp=int(exp), raw=claims)


def bearer_token(authorization: str | None) -> str:
    """The token from an `Authorization: Bearer <jwt>` header, or InvalidToken("missing")."""
    if not authorization:
        raise InvalidToken("missing")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise InvalidToken("missing")
    return token.strip()
