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
	"strings"
	"time"
)

// Service is the blueprint name: Service, ServiceAccount and OTel service.name.
const Service = "auth"

var (
	dnsLabel = regexp.MustCompile(`^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`)
	dnsName  = regexp.MustCompile(`^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$`)
)

// Store backends for STORE_BACKEND.
const (
	BackendMemory   = "memory"
	BackendPostgres = "postgres"
)

// Config is the validated process configuration.
type Config struct {
	Tenant       string
	Port         int
	AdminPort    int
	TLSDir       string
	OTLPEndpoint string
	// JWTSecret signs the session tokens. It is never logged.
	JWTSecret       string
	JWTTTL          time.Duration
	StoreBackend    string
	SetupTokenTTL   time.Duration
	InternalClients []string
	BcryptCost      int
	DB              DB
}

// DB is the Postgres connection, from the Secret pg-auth-app. Used only with the postgres backend.
type DB struct {
	Host, Name, User, Password, SSLMode string
	Port                                int
}

// Bounds for the settings that have them.
const (
	MinBcryptCost    = 10
	MaxBcryptCost    = 14
	MaxSetupTokenTTL = 30 * 24 * time.Hour
	MinJWTTTL        = 5 * time.Minute
	MaxJWTTTL        = 24 * time.Hour
)

var sslModes = map[string]bool{"disable": true, "require": true, "verify-ca": true, "verify-full": true}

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
	if c.JWTSecret = get("JWT_SECRET", ""); c.JWTSecret == "" {
		return Config{}, fmt.Errorf("JWT_SECRET must be set")
	}
	if c.JWTTTL, err = time.ParseDuration(get("JWT_TTL", "1h")); err != nil || c.JWTTTL < MinJWTTTL || c.JWTTTL > MaxJWTTTL {
		return Config{}, fmt.Errorf("JWT_TTL must be a Go duration between 5m and 24h, got %q", get("JWT_TTL", ""))
	}
	if c.SetupTokenTTL, err = time.ParseDuration(get("SETUP_TOKEN_TTL", "72h")); err != nil ||
		c.SetupTokenTTL < time.Minute || c.SetupTokenTTL > MaxSetupTokenTTL {
		return Config{}, fmt.Errorf("SETUP_TOKEN_TTL must be a Go duration between 1m and 720h, got %q", get("SETUP_TOKEN_TTL", ""))
	}
	for _, name := range strings.Split(get("INTERNAL_CLIENTS", ""), ",") {
		if name = strings.TrimSpace(name); name == "" {
			continue
		}
		if len(name) > 253 || !dnsName.MatchString(name) {
			return Config{}, fmt.Errorf("INTERNAL_CLIENTS must be comma-separated DNS names, got %q", name)
		}
		c.InternalClients = append(c.InternalClients, name)
	}
	if _, err = fmt.Sscanf(get("PASSWORD_BCRYPT_COST", "10"), "%d", &c.BcryptCost); err != nil ||
		c.BcryptCost < MinBcryptCost || c.BcryptCost > MaxBcryptCost {
		return Config{}, fmt.Errorf("PASSWORD_BCRYPT_COST must be an integer between %d and %d", MinBcryptCost, MaxBcryptCost)
	}
	switch c.StoreBackend = get("STORE_BACKEND", BackendMemory); c.StoreBackend {
	case BackendMemory:
	case BackendPostgres:
		if c.DB, err = parseDB(get); err != nil {
			return Config{}, err
		}
	default:
		return Config{}, fmt.Errorf("STORE_BACKEND must be memory or postgres, got %q", c.StoreBackend)
	}
	return c, nil
}

func parseDB(get func(key, def string) string) (DB, error) {
	d := DB{Host: get("DB_HOST", ""), Name: get("DB_NAME", ""), User: get("DB_USER", ""),
		Password: get("DB_PASSWORD", ""), SSLMode: get("DB_SSLMODE", "require")}
	for name, v := range map[string]string{"DB_HOST": d.Host, "DB_NAME": d.Name, "DB_USER": d.User, "DB_PASSWORD": d.Password} {
		if v == "" {
			return DB{}, fmt.Errorf("%s must be set when STORE_BACKEND=postgres", name)
		}
	}
	if !sslModes[d.SSLMode] {
		return DB{}, fmt.Errorf("DB_SSLMODE must be disable, require, verify-ca or verify-full, got %q", d.SSLMode)
	}
	var err error
	d.Port, err = port(get("DB_PORT", "5432"), "DB_PORT")
	return d, err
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

// LogFields is the effective config for the one startup log line. Secrets appear only as set or unset.
func (c Config) LogFields() map[string]any {
	f := map[string]any{
		"service": Service, "tenant": c.Tenant, "port": c.Port, "admin_port": c.AdminPort,
		"tls_dir": c.TLSDir, "otlp_endpoint": c.OTLPEndpoint, "jwt_secret": "set", "jwt_key_loaded": true, "jwt_ttl": c.JWTTTL.String(),
		"store_backend": c.StoreBackend, "setup_token_ttl": c.SetupTokenTTL.String(),
		"internal_clients": c.InternalClients, "bcrypt_cost": c.BcryptCost,
	}
	if c.StoreBackend == BackendPostgres {
		f["db"] = map[string]any{"host": c.DB.Host, "port": c.DB.Port, "name": c.DB.Name, "sslmode": c.DB.SSLMode, "password": "set"}
	}
	return f
}
