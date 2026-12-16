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
from dataclasses import dataclass, field

DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
MAX_TENANT_LENGTH = 56


class ConfigError(ValueError):
    """Raised when the environment holds a missing or invalid value."""


def _port(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from None
    if not 1 <= value <= 65535:
        raise ConfigError(f"{name} must be between 1 and 65535, got {value}")
    return value


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "")
    if not value:
        raise ConfigError(f"{name} must be set")
    return value


BACKENDS = ("memory", "postgres")
SSL_MODES = ("require", "verify-ca", "verify-full")


@dataclass(frozen=True)
class Database:
    """The pg-workspace-app connection. The password never appears in repr or logs."""

    host: str
    name: str
    user: str
    password: str = field(repr=False)
    port: int = 5432
    sslmode: str = "require"

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Database:
        sslmode = env.get("DB_SSLMODE") or "require"
        if sslmode not in SSL_MODES:
            raise ConfigError(f"DB_SSLMODE must be one of {', '.join(SSL_MODES)}, got {sslmode!r}")
        return cls(
            host=_required(env, "DB_HOST"),
            name=_required(env, "DB_NAME"),
            user=_required(env, "DB_USER"),
            password=_required(env, "DB_PASSWORD"),
            port=_port(env, "DB_PORT", 5432),
            sslmode=sslmode,
        )


@dataclass(frozen=True)
class Config:
    tenant_name: str
    # The HS256 key from auth-jwt, as given (Addendum A.1). Never logged.
    jwt_secret: str = field(default="", repr=False)
    port: int = 8443
    admin_port: int = 9090
    tls_dir: str = "/etc/nexus/tls"
    otlp_endpoint: str = "http://otel-collector:4318"
    store_backend: str = "memory"
    database: Database | None = None

    def loggable(self) -> dict[str, object]:
        """The startup log line: everything except the key and the database password."""
        db = self.database
        return {
            "tenant_name": self.tenant_name,
            "port": self.port,
            "admin_port": self.admin_port,
            "tls_dir": self.tls_dir,
            "otlp_endpoint": self.otlp_endpoint,
            "store_backend": self.store_backend,
            "database": None if db is None else f"{db.host}:{db.port}/{db.name} ({db.sslmode})",
        }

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
        backend = env.get("STORE_BACKEND") or defaults.store_backend
        if backend not in BACKENDS:
            raise ConfigError(f"STORE_BACKEND must be memory or postgres, got {backend!r}")
        return cls(
            tenant_name=tenant,
            jwt_secret=_required(env, "JWT_SECRET"),
            store_backend=backend,
            database=Database.from_env(env) if backend == "postgres" else None,
            port=_port(env, "PORT", defaults.port),
            admin_port=_port(env, "ADMIN_PORT", defaults.admin_port),
            tls_dir=env.get("TLS_DIR") or defaults.tls_dir,
            otlp_endpoint=env.get("OTEL_EXPORTER_OTLP_ENDPOINT") or defaults.otlp_endpoint,
        )
