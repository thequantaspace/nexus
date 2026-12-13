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

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass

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


def _cross_tenant_communication(path: str) -> bool:
    """Read crossTenantCommunication from the features file the chart's ConfigMap mounts."""
    try:
        with open(path, encoding="utf-8") as f:
            features = json.load(f)
    except OSError as err:
        raise ConfigError(f"FEATURES_FILE {path} cannot be read: {err.strerror or err}") from None
    except ValueError as err:
        raise ConfigError(f"FEATURES_FILE {path} is not valid JSON: {err}") from None
    value = features.get("crossTenantCommunication") if isinstance(features, dict) else None
    if not isinstance(value, bool):
        raise ConfigError(f"FEATURES_FILE {path}: crossTenantCommunication must be a boolean")
    return value


def _optional(env: Mapping[str, str], name: str) -> str | None:
    return env.get(name) or None


@dataclass(frozen=True)
class Config:
    tenant_name: str
    port: int = 8443
    admin_port: int = 9090
    tls_dir: str = "/etc/nexus/tls"
    otlp_endpoint: str = "http://otel-collector:4318"
    auth_url: str | None = None
    features_file: str = "/etc/nexus/config/features.json"
    cross_tenant_communication: bool = False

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
        features_file = env.get("FEATURES_FILE") or defaults.features_file
        return cls(
            tenant_name=tenant,
            port=_port(env, "PORT", defaults.port),
            admin_port=_port(env, "ADMIN_PORT", defaults.admin_port),
            tls_dir=env.get("TLS_DIR") or defaults.tls_dir,
            otlp_endpoint=env.get("OTEL_EXPORTER_OTLP_ENDPOINT") or defaults.otlp_endpoint,
            auth_url=_optional(env, "AUTH_URL"),
            features_file=features_file,
            cross_tenant_communication=_cross_tenant_communication(features_file),
        )
