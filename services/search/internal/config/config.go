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

// Package config parses the process environment into a typed Config once, at startup.
package config

import (
	"fmt"
	"net/url"
	"regexp"
)

// Service is the blueprint name: Service, ServiceAccount and OTel service.name.
const Service = "search"

var dnsLabel = regexp.MustCompile(`^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`)

// Config is the validated process configuration.
type Config struct {
	Tenant       string
	Port         int
	AdminPort    int
	TLSDir       string
	OTLPEndpoint string
	// JWTSecret verifies the session tokens auth signs. It is never logged.
	JWTSecret    string
	MessagingURL string
}

// Parse builds a Config from a lookup function such as os.LookupEnv.
func Parse(lookup func(string) (string, bool)) (Config, error) {
	get := func(key, def string) string {
		if v, ok := lookup(key); ok && v != "" {
			return v
		}
		return def
	}
	c := Config{
		Tenant:       get("TENANT_NAME", ""),
		TLSDir:       get("TLS_DIR", "/etc/nexus/tls"),
		OTLPEndpoint: get("OTEL_EXPORTER_OTLP_ENDPOINT", "http://otel-collector:4318"),
		JWTSecret:    get("JWT_SECRET", ""),
		MessagingURL: get("MESSAGING_URL", "https://messaging:8443"),
	}
	if len(c.Tenant) == 0 || len(c.Tenant) > 56 || !dnsLabel.MatchString(c.Tenant) {
		return Config{}, fmt.Errorf("TENANT_NAME must be a DNS label of at most 56 characters, got %q", c.Tenant)
	}
	var err error
	if c.Port, err = port(get("PORT", "8443"), "PORT"); err != nil {
		return Config{}, err
	}
	if c.AdminPort, err = port(get("ADMIN_PORT", "9090"), "ADMIN_PORT"); err != nil {
		return Config{}, err
	}
	if err = httpURL(c.OTLPEndpoint, "OTEL_EXPORTER_OTLP_ENDPOINT"); err != nil {
		return Config{}, err
	}
	if c.JWTSecret == "" {
		return Config{}, fmt.Errorf("JWT_SECRET must be set")
	}
	if err = httpURL(c.MessagingURL, "MESSAGING_URL"); err != nil {
		return Config{}, err
	}
	return c, nil
}

func port(s, name string) (int, error) {
	var p int
	if _, err := fmt.Sscanf(s, "%d", &p); err != nil || fmt.Sprint(p) != s || p < 1 || p > 65535 {
		return 0, fmt.Errorf("%s must be a port between 1 and 65535, got %q", name, s)
	}
	return p, nil
}

func httpURL(s, name string) error {
	u, err := url.Parse(s)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		return fmt.Errorf("%s must be an http or https URL, got %q", name, s)
	}
	return nil
}

// LogFields is the effective config for the one startup log line. The secret appears only as set.
func (c Config) LogFields() map[string]any {
	return map[string]any{
		"service": Service, "tenant": c.Tenant, "port": c.Port, "admin_port": c.AdminPort,
		"tls_dir": c.TLSDir, "otlp_endpoint": c.OTLPEndpoint, "jwt_secret": "set", "messaging_url": c.MessagingURL,
	}
}
