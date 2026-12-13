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

import "testing"

func env(m map[string]string) func(string) (string, bool) {
	return func(k string) (string, bool) { v, ok := m[k]; return v, ok }
}

func TestDefaults(t *testing.T) {
	c, err := Parse(env(map[string]string{"TENANT_NAME": "t1"}))
	if err != nil {
		t.Fatal(err)
	}
	if c.Port != 8443 || c.AdminPort != 9090 || c.TLSDir != "/etc/nexus/tls" ||
		c.OTLPEndpoint != "http://otel-collector:4318" || c.JWTSecretSet {
		t.Fatalf("unexpected defaults: %+v", c)
	}
}

func TestTenantName(t *testing.T) {
	long := make([]byte, 57)
	for i := range long {
		long[i] = 'a'
	}
	for _, bad := range []string{"", "Bad", "-x", "x-", "a_b", string(long)} {
		if _, err := Parse(env(map[string]string{"TENANT_NAME": bad})); err == nil {
			t.Errorf("TENANT_NAME %q should fail", bad)
		}
	}
	if _, err := Parse(env(nil)); err == nil {
		t.Error("missing TENANT_NAME should fail")
	}
}

func TestInvalidValues(t *testing.T) {
	for k, v := range map[string]string{"PORT": "0", "ADMIN_PORT": "x", "OTEL_EXPORTER_OTLP_ENDPOINT": "collector:4318"} {
		if _, err := Parse(env(map[string]string{"TENANT_NAME": "t1", k: v})); err == nil {
			t.Errorf("%s=%q should fail", k, v)
		}
	}
}

func TestJWTSecretNeverLogged(t *testing.T) {
	c, err := Parse(env(map[string]string{"TENANT_NAME": "t1", "JWT_SECRET": "hunter2"}))
	if err != nil {
		t.Fatal(err)
	}
	if got := c.LogFields()["jwt_secret"]; got != "set" {
		t.Fatalf("jwt_secret = %v, want set", got)
	}
}
