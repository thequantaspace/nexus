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
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"net/url"
	"os"
	"regexp"
)

// Service is the blueprint name: Service, ServiceAccount and OTel service.name.
const Service = "messaging"

var dnsLabel = regexp.MustCompile(`^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`)

// Config is the validated process configuration.
type Config struct {
	Tenant       string
	Port         int
	AdminPort    int
	TLSDir       string
	OTLPEndpoint string
	AuthURL      string
	RealtimeURL  string
	NotifyURL    string
	FeaturesFile string
	// CrossTenantCommunication is read from the features file at startup.
	CrossTenantCommunication bool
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
		AuthURL:      get("AUTH_URL", ""),
		RealtimeURL:  get("REALTIME_URL", ""),
		NotifyURL:    get("NOTIFY_URL", ""),
		FeaturesFile: get("FEATURES_FILE", "/etc/nexus/config/features.json"),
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
	for name, v := range map[string]string{"AUTH_URL": c.AuthURL, "REALTIME_URL": c.RealtimeURL, "NOTIFY_URL": c.NotifyURL} {
		if v == "" {
			continue
		}
		if err = httpURL(v, name); err != nil {
			return Config{}, err
		}
	}
	if c.CrossTenantCommunication, err = readFeatures(c.FeaturesFile); err != nil {
		return Config{}, err
	}
	return c, nil
}

// readFeatures parses the features file the chart's ConfigMap mounts:
// {"crossTenantCommunication": true|false}. A missing file, bad JSON or a non-bool is an error.
func readFeatures(path string) (bool, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return false, fmt.Errorf("FEATURES_FILE %s does not exist", path)
		}
		return false, fmt.Errorf("read FEATURES_FILE: %w", err)
	}
	var f struct {
		CrossTenantCommunication *bool `json:"crossTenantCommunication"`
	}
	if err := json.Unmarshal(raw, &f); err != nil {
		return false, fmt.Errorf("FEATURES_FILE %s is not valid: crossTenantCommunication must be a boolean: %w", path, err)
	}
	if f.CrossTenantCommunication == nil {
		return false, fmt.Errorf("FEATURES_FILE %s is missing crossTenantCommunication", path)
	}
	return *f.CrossTenantCommunication, nil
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

// LogFields is the effective config for the one startup log line.
func (c Config) LogFields() map[string]any {
	return map[string]any{
		"service": Service, "tenant": c.Tenant, "port": c.Port, "admin_port": c.AdminPort,
		"tls_dir": c.TLSDir, "otlp_endpoint": c.OTLPEndpoint, "auth_url": c.AuthURL, "realtime_url": c.RealtimeURL,
		"notify_url": c.NotifyURL, "features_file": c.FeaturesFile,
		"cross_tenant_communication": c.CrossTenantCommunication,
	}
}
