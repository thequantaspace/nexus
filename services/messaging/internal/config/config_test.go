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

package config

import (
	"fmt"
	"maps"
	"strings"
	"testing"
)

// base is the smallest valid environment.
func base() map[string]string {
	return map[string]string{"TENANT_NAME": "t1", "JWT_SECRET": "test-only-key"}
}

func with(kv ...string) map[string]string {
	m := base()
	for i := 0; i+1 < len(kv); i += 2 {
		m[kv[i]] = kv[i+1]
	}
	return m
}

func env(m map[string]string) func(string) (string, bool) {
	return func(k string) (string, bool) { v, ok := m[k]; return v, ok }
}

func TestDefaults(t *testing.T) {
	c, err := Parse(env(base()))
	if err != nil {
		t.Fatal(err)
	}
	if c.Port != 8443 || c.AdminPort != 9090 || c.TLSDir != "/etc/nexus/tls" ||
		c.OTLPEndpoint != "http://otel-collector:4318" || c.StoreBackend != BackendMemory ||
		c.WorkspaceURL != "https://workspace:8443" || c.RealtimeURL != "https://realtime-gateway:8443" ||
		len(c.InternalClients) != 0 {
		t.Fatalf("unexpected defaults: %+v", c)
	}
}

func TestTenantName(t *testing.T) {
	long := make([]byte, 57)
	for i := range long {
		long[i] = 'a'
	}
	for _, bad := range []string{"", "Bad", "-x", "x-", "a_b", string(long)} {
		if _, err := Parse(env(with("TENANT_NAME", bad))); err == nil {
			t.Errorf("TENANT_NAME %q should fail", bad)
		}
	}
	m := base()
	delete(m, "TENANT_NAME")
	if _, err := Parse(env(m)); err == nil {
		t.Error("missing TENANT_NAME should fail")
	}
}

func TestInvalidValues(t *testing.T) {
	for _, kv := range [][2]string{
		{"PORT", "0"}, {"ADMIN_PORT", "x"}, {"OTEL_EXPORTER_OTLP_ENDPOINT", "collector:4318"},
		{"WORKSPACE_URL", "workspace:8443"}, {"REALTIME_URL", "ftp://realtime-gateway"},
		{"INTERNAL_CLIENTS", "ok,Not_OK"}, {"INTERNAL_CLIENTS", "a..b"}, {"STORE_BACKEND", "redis"},
	} {
		k, v := kv[0], kv[1]
		if _, err := Parse(env(with(k, v))); err == nil {
			t.Errorf("%s=%q should fail", k, v)
		}
	}
}

func TestSecretsNeverLogged(t *testing.T) {
	c, err := Parse(env(with("JWT_SECRET", "hunter2-value", "STORE_BACKEND", "postgres", "DB_HOST", "db",
		"DB_NAME", "messaging", "DB_USER", "messaging", "DB_PASSWORD", "pg-secret-value")))
	if err != nil {
		t.Fatal(err)
	}
	text := fmt.Sprint(c.LogFields())
	for _, secret := range []string{"hunter2-value", "pg-secret-value"} {
		if strings.Contains(text, secret) {
			t.Fatalf("log fields leak a secret: %s", text)
		}
	}
}

func TestJWTSecretIsRequired(t *testing.T) {
	m := base()
	delete(m, "JWT_SECRET")
	if _, err := Parse(env(m)); err == nil || err.Error() != "JWT_SECRET must be set" {
		t.Errorf("err = %v", err)
	}
}

func TestInternalClients(t *testing.T) {
	c, err := Parse(env(with("INTERNAL_CLIENTS", " search, ,probe ")))
	if err != nil {
		t.Fatal(err)
	}
	if strings.Join(c.InternalClients, "|") != "search|probe" {
		t.Fatalf("got %+v", c.InternalClients)
	}
}

func TestPostgresBackendNeedsTheConnection(t *testing.T) {
	full := with("STORE_BACKEND", "postgres", "DB_HOST", "db", "DB_NAME", "messaging", "DB_USER", "messaging", "DB_PASSWORD", "pw")
	c, err := Parse(env(full))
	if err != nil {
		t.Fatal(err)
	}
	if c.DB.Port != 5432 || c.DB.SSLMode != "require" {
		t.Fatalf("db defaults: %+v", c.DB)
	}
	for _, k := range []string{"DB_HOST", "DB_NAME", "DB_USER", "DB_PASSWORD"} {
		m := maps.Clone(full)
		delete(m, k)
		if _, err := Parse(env(m)); err == nil {
			t.Errorf("missing %s should fail", k)
		}
	}
}
