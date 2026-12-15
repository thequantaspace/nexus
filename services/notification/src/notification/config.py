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
"""Environment parsing: the boundary where bad config becomes a startup failure."""

import re
from collections.abc import Mapping
from dataclasses import dataclass

DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
MAIL_ADDRESS = re.compile(r"^[^@\s]+@[^@\s]+$")
MAX_TENANT_LENGTH = 56
MAX_PRODUCT_NAME_LENGTH = 64
MAX_MAIL_FROM_LENGTH = 254
BACKEND_MEMORY = "memory"
BACKEND_REDIS = "redis"


class ConfigError(ValueError):
    """Raised when the environment holds a missing or invalid value."""


def _parse_port(name: str, raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from None
    if not 1 <= value <= 65535:
        raise ConfigError(f"{name} must be between 1 and 65535, got {value}")
    return value


def _port(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    return default if not raw else _parse_port(name, raw)


def _product_name(raw: str) -> str:
    if len(raw) > MAX_PRODUCT_NAME_LENGTH or "\r" in raw or "\n" in raw:
        raise ConfigError(
            f"PRODUCT_NAME must be at most {MAX_PRODUCT_NAME_LENGTH} characters on one line"
        )
    return raw


def _mail_from(raw: str) -> str:
    if len(raw) > MAX_MAIL_FROM_LENGTH or not MAIL_ADDRESS.match(raw):
        raise ConfigError(f"MAIL_FROM must be a single address like name@domain, got {raw!r}")
    return raw


def _store_backend(raw: str) -> str:
    if raw not in (BACKEND_MEMORY, BACKEND_REDIS):
        raise ConfigError(f"STORE_BACKEND must be memory or redis, got {raw!r}")
    return raw


def _clients(raw: str) -> tuple[str, ...]:
    """Comma-separated SANs, trimmed, empty items dropped. Empty means nobody is allowed."""
    return tuple(item.strip() for item in raw.split(",") if item.strip())


@dataclass(frozen=True)
class Config:
    tenant_name: str
    port: int = 8443
    admin_port: int = 9090
    tls_dir: str = "/etc/nexus/tls"
    otlp_endpoint: str = "http://otel-collector:4318"
    # Absolute (trailing dot), so the resolver skips the search list: one of its domains can be
    # forwarded upstream and time out, which made every send 10 s slower than the operator allows.
    smtp_host: str = "mailpit.platform-mail.svc.cluster.local."
    smtp_port: int = 1025
    product_name: str = "Nexus"
    mail_from: str = "no-reply@example.com"
    internal_clients: tuple[str, ...] = ()
    # Where the welcome claims live: redis in a tenant (the chart sets it), memory for tests.
    store_backend: str = BACKEND_MEMORY
    # The redis chart's Service. Relative on purpose: the server certificate's SAN is `redis`,
    # and the first search domain (<namespace>.svc.cluster.local) answers it at once.
    redis_host: str = "redis"
    redis_port: int = 6379

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Config:
        tenant = env.get("TENANT_NAME", "")
        if not tenant:
            raise ConfigError("TENANT_NAME is required")
        if len(tenant) > MAX_TENANT_LENGTH or not DNS_LABEL.match(tenant):
            raise ConfigError(
                f"TENANT_NAME must be a DNS label of at most {MAX_TENANT_LENGTH} characters, "
                f"got {tenant!r}"
            )
        defaults = cls(tenant_name=tenant)
        return cls(
            tenant_name=tenant,
            port=_port(env, "PORT", defaults.port),
            admin_port=_port(env, "ADMIN_PORT", defaults.admin_port),
            tls_dir=env.get("TLS_DIR") or defaults.tls_dir,
            otlp_endpoint=env.get("OTEL_EXPORTER_OTLP_ENDPOINT") or defaults.otlp_endpoint,
            smtp_host=env.get("SMTP_HOST") or defaults.smtp_host,
            smtp_port=_port(env, "SMTP_PORT", defaults.smtp_port),
            product_name=_product_name(env.get("PRODUCT_NAME") or defaults.product_name),
            mail_from=_mail_from(env.get("MAIL_FROM") or defaults.mail_from),
            internal_clients=_clients(env.get("INTERNAL_CLIENTS", "")),
            store_backend=_store_backend(env.get("STORE_BACKEND") or defaults.store_backend),
            redis_host=env.get("REDIS_HOST") or defaults.redis_host,
            redis_port=_port(env, "REDIS_PORT", defaults.redis_port),
        )


def redis_password(env: Mapping[str, str]) -> str:
    """REDIS_PASSWORD, from the redis-auth Secret. Kept out of Config, which we log at startup."""
    password = env.get("REDIS_PASSWORD", "")
    if not password:
        raise ConfigError("REDIS_PASSWORD must be set when STORE_BACKEND=redis")
    return password
