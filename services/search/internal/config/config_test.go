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
	"strings"
	"testing"
)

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
		c.OTLPEndpoint != "http://otel-collector:4318" || c.MessagingURL != "https://messaging:8443" {
		t.Fatalf("unexpected defaults: %+v", c)
	}
}

func TestTenantName(t *testing.T) {
	for _, bad := range []string{"", "Bad", "-x", "x-", "a_b", strings.Repeat("a", 57)} {
		if _, err := Parse(env(with("TENANT_NAME", bad))); err == nil {
			t.Errorf("TENANT_NAME %q should fail", bad)
		}
	}
}

func TestInvalidValues(t *testing.T) {
	for _, kv := range [][2]string{
		{"PORT", "0"}, {"ADMIN_PORT", "x"}, {"OTEL_EXPORTER_OTLP_ENDPOINT", "collector:4318"},
		{"MESSAGING_URL", "messaging:8443"},
	} {
		if _, err := Parse(env(with(kv[0], kv[1]))); err == nil {
			t.Errorf("%s=%q should fail", kv[0], kv[1])
		}
	}
	m := base()
	delete(m, "JWT_SECRET")
	if _, err := Parse(env(m)); err == nil || err.Error() != "JWT_SECRET must be set" {
		t.Errorf("missing JWT_SECRET: %v", err)
	}
}

func TestSecretNeverLogged(t *testing.T) {
	c, err := Parse(env(with("JWT_SECRET", "hunter2-value")))
	if err != nil {
		t.Fatal(err)
	}
	if text := fmt.Sprint(c.LogFields()); strings.Contains(text, "hunter2-value") {
		t.Fatalf("log fields leak the secret: %s", text)
	}
}
