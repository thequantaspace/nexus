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
"""The welcome email: request parsing, the message, and the in-memory dedupe of sent keys.

Nothing here logs. The request carries personal data and a single-use setup link, so the
caller logs only the tenant, the key's hash prefix and the result.
"""

import asyncio
import contextlib
import hashlib
import html
import json
import re
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import formatdate, getaddresses
from urllib.parse import urlsplit

IDEMPOTENCY_KEY = re.compile(r"^[\x20-\x7e]{1,200}$")
MAX_EMAIL_LENGTH = 254
MAX_NAME_LENGTH = 100
MAX_URL_LENGTH = 2048
MAX_EXPIRES_AT_LENGTH = 64
SENT_KEYS_TTL_SECONDS = 24 * 60 * 60
SENT_KEYS_MAX_ENTRIES = 10_000


class InvalidRequest(ValueError):
    """The request breaks the contract. The message never holds a request value."""


@dataclass(frozen=True)
class WelcomeRequest:
    email: str
    first_name: str
    last_name: str
    tenant_url: str
    setup_url: str
    expires_at: datetime


def key_hash(key: str, length: int = 12) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:length]


def parse_idempotency_key(values: list[str]) -> str:
    if len(values) != 1 or not IDEMPOTENCY_KEY.match(values[0]):
        raise InvalidRequest("Idempotency-Key must be 1 to 200 printable ASCII characters")
    return values[0]


def _string(body: dict[str, object], field: str, max_length: int) -> str:
    value = body.get(field)
    if not isinstance(value, str) or not value or len(value) > max_length:
        raise InvalidRequest(f"{field} must be a non-empty string of at most {max_length}")
    return value


def _email(value: str) -> str:
    local, at, domain = value.partition("@")
    if not at or not local or not domain or "@" in domain or any(c.isspace() for c in value):
        raise InvalidRequest("email must hold exactly one @ and no whitespace")
    # Round-trip through the address parser, like auth's ParseAddress check: the value must be
    # exactly one bare address, so "a,b@example.com" or "Jane <j@example.com>" can't widen
    # the recipients.
    if getaddresses([value]) != [("", value)]:
        raise InvalidRequest("email must be exactly one address")
    return value


def _name(field: str, value: str) -> str:
    if "\r" in value or "\n" in value:
        raise InvalidRequest(f"{field} must be one line")
    return value


def _https_url(field: str, value: str) -> str:
    if (
        not value.startswith("https://")
        or not urlsplit(value).netloc
        or any(c.isspace() or not c.isprintable() for c in value)
    ):
        raise InvalidRequest(f"{field} must be an https:// URL")
    return value


def _rfc3339(value: str) -> datetime:
    raw = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        raise InvalidRequest("expiresAt must be an RFC 3339 timestamp") from None
    if parsed.tzinfo is None:
        raise InvalidRequest("expiresAt must carry a UTC offset")
    return parsed


def parse_welcome(raw: bytes) -> WelcomeRequest:
    try:
        body = json.loads(raw)
    except ValueError:
        raise InvalidRequest("body must be JSON") from None
    if not isinstance(body, dict):
        raise InvalidRequest("body must be a JSON object")
    return WelcomeRequest(
        email=_email(_string(body, "email", MAX_EMAIL_LENGTH)),
        first_name=_name("firstName", _string(body, "firstName", MAX_NAME_LENGTH)),
        last_name=_name("lastName", _string(body, "lastName", MAX_NAME_LENGTH)),
        tenant_url=_https_url("tenantURL", _string(body, "tenantURL", MAX_URL_LENGTH)),
        setup_url=_https_url("setupURL", _string(body, "setupURL", MAX_URL_LENGTH)),
        expires_at=_rfc3339(_string(body, "expiresAt", MAX_EXPIRES_AT_LENGTH)),
    )


def message_id(key: str, mail_from: str) -> str:
    """Derived from the idempotency key, so a resent duplicate carries the same Message-ID."""
    domain = mail_from.rpartition("@")[2]
    return f"<{key_hash(key, 32)}@{domain}>"


def build_message(
    request: WelcomeRequest, key: str, product_name: str, mail_from: str
) -> EmailMessage:
    """The welcome email. It holds the setup link and never a password."""
    expiry = request.expires_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    text = (
        f"Hi {request.first_name},\n"
        "\n"
        f"Your {product_name} workspace is ready at {request.tenant_url}\n"
        "\n"
        "Finish setting up your admin account with this link:\n"
        f"{request.setup_url}\n"
        "\n"
        f"The link expires at {expiry}. It works once.\n"
        "\n"
        "We never send passwords by email. If you didn't expect this, ignore it.\n"
    )
    e = html.escape
    page = (
        "<!doctype html><html><body>"
        f"<p>Hi {e(request.first_name)},</p>"
        f'<p>Your {e(product_name)} workspace is ready at <a href="{e(request.tenant_url)}">'
        f"{e(request.tenant_url)}</a></p>"
        "<p>Finish setting up your admin account with this link:<br>"
        f'<a href="{e(request.setup_url)}">{e(request.setup_url)}</a></p>'
        f"<p>The link expires at {e(expiry)}. It works once.</p>"
        "<p>We never send passwords by email. If you didn't expect this, ignore it.</p>"
        "</body></html>"
    )
    message = EmailMessage()
    message["From"] = mail_from
    message["To"] = request.email
    message["Subject"] = f"Welcome to {product_name}"
    message["Message-ID"] = message_id(key, mail_from)
    message["Date"] = formatdate(usegmt=True)
    message.set_content(text)
    message.add_alternative(page, subtype="html")
    return message


class SentKeys:
    """Idempotency keys we handed to SMTP, with the time we did. In process memory only.

    Entries live 24 hours and at most 10,000 are kept: expired ones go first, then the oldest.
    The clock is monotonic and injectable for tests.
    """

    def __init__(
        self,
        ttl_seconds: float = SENT_KEYS_TTL_SECONDS,
        max_entries: int = SENT_KEYS_MAX_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self.clock = clock
        self._sent: OrderedDict[str, float] = OrderedDict()

    def __len__(self) -> int:
        return len(self._sent)

    def _expire(self, now: float) -> None:
        # Insertion order is send order, so the expired entries sit at the front.
        while self._sent:
            oldest, sent_at = next(iter(self._sent.items()))
            if now - sent_at < self.ttl_seconds:
                return
            del self._sent[oldest]

    def contains(self, key: str) -> bool:
        self._expire(self.clock())
        return key in self._sent

    def add(self, key: str) -> None:
        now = self.clock()
        self._expire(now)
        self._sent.pop(key, None)
        while len(self._sent) >= self.max_entries:
            self._sent.popitem(last=False)
        self._sent[key] = now


class KeyLocks:
    """One asyncio.Lock per key while anyone holds or waits for it, then dropped."""

    def __init__(self) -> None:
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}

    def __len__(self) -> int:
        return len(self._locks)

    @contextlib.asynccontextmanager
    async def hold(self, key: str) -> AsyncIterator[None]:
        lock, users = self._locks.get(key, (asyncio.Lock(), 0))
        self._locks[key] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            lock, users = self._locks[key]
            if users == 1:
                del self._locks[key]
            else:
                self._locks[key] = (lock, users - 1)
