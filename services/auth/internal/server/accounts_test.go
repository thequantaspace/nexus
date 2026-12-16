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

package server_test

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"regexp"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	"golang.org/x/crypto/bcrypt"

	"github.com/thequantaspace/nexus/services/auth/internal/accounts"
	"github.com/thequantaspace/nexus/services/auth/internal/jwt"
	"github.com/thequantaspace/nexus/services/auth/internal/server"
	"github.com/thequantaspace/nexus/services/auth/internal/store/memory"
	"github.com/thequantaspace/nexus/services/auth/internal/telemetry"
)

const (
	operator = "tlm-tenant-operator.tlm-system.svc"
	email    = "admin@example.com"
	first    = "Janeuniquefirst"
	last     = "Doeuniquelast"
	password = "correct horse battery staple"
	key      = "tlm-admin-0b4a1c2e-1111-4222-8333-944455556666"
	secret   = "unit-test-jwt-secret-for-auth-only"
)

type clock struct {
	mu  sync.Mutex
	now time.Time
}

func (c *clock) Now() time.Time      { c.mu.Lock(); defer c.mu.Unlock(); return c.now }
func (c *clock) Add(d time.Duration) { c.mu.Lock(); defer c.mu.Unlock(); c.now = c.now.Add(d) }

type harness struct {
	h     http.Handler
	admin http.Handler
	clock *clock
	logs  *bytes.Buffer
	spans *tracetest.InMemoryExporter
	tel   *telemetry.Telemetry
	// hashing is the service's bcrypt semaphore; a test fills it to simulate a burst.
	hashing chan struct{}
}

func newHarness(t *testing.T) *harness {
	t.Helper()
	exp := tracetest.NewInMemoryExporter()
	tel := telemetry.New("t1", svcName, sdktrace.WithSyncer(exp))
	s := server.New(svcName, server.Routes, tel)
	logs := &bytes.Buffer{}
	c := &clock{now: time.Date(2026, 12, 1, 12, 0, 0, 0, time.UTC)}
	hashing := accounts.NewHashing()
	s.MountAccounts(&server.Accounts{
		Service: &accounts.Service{Store: memory.New(), TokenTTL: 72 * time.Hour, BcryptCost: bcrypt.MinCost, Now: c.Now,
			Hashing: hashing, JWTSecret: []byte(secret), Tenant: "t1", JWTTTL: time.Hour},
		Verifier:        jwt.NewVerifier(secret, "t1"),
		InternalClients: []string{operator},
		Log:             slog.New(slog.NewJSONHandler(logs, nil)),
	})
	s.SetReady(true)
	return &harness{h: s.ServiceHandler(), admin: s.AdminHandler(), clock: c, logs: logs, spans: exp, tel: tel, hashing: hashing}
}

// withSAN stands in for a verified client certificate with the clientAuth EKU and one DNS SAN.
func withSAN(r *http.Request, san string) *http.Request {
	if san != "" {
		r.TLS = verified(&x509.Certificate{DNSNames: []string{san}, ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth}})
	}
	return r
}

func verified(c *x509.Certificate) *tls.ConnectionState {
	return &tls.ConnectionState{PeerCertificates: []*x509.Certificate{c}, VerifiedChains: [][]*x509.Certificate{{c}}}
}

func (h *harness) do(r *http.Request) *httptest.ResponseRecorder {
	rec := httptest.NewRecorder()
	h.h.ServeHTTP(rec, r)
	return rec
}

func provisionBody(mail string, reissue bool) string {
	b, _ := json.Marshal(map[string]any{"firstName": first, "lastName": last, "email": mail, "role": "workspace-admin", "reissueSetupToken": reissue})
	return string(b)
}

func (h *harness) provision(san, k, body string) *httptest.ResponseRecorder {
	r := httptest.NewRequest("POST", "/users", strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	if k != "" {
		r.Header.Set("Idempotency-Key", k)
	}
	return h.do(withSAN(r, san))
}

func (h *harness) status(san, k string) *httptest.ResponseRecorder {
	return h.do(withSAN(httptest.NewRequest("GET", "/users/status?key="+url.QueryEscape(k), nil), san))
}

func (h *harness) setupJSON(token, pw string) *httptest.ResponseRecorder {
	b, _ := json.Marshal(map[string]string{"token": token, "password": pw})
	r := httptest.NewRequest("POST", "/setup", bytes.NewReader(b))
	r.Header.Set("Content-Type", "application/json")
	return h.do(withSAN(r, "tlm-gateway"))
}

type provisioned struct {
	State, SetupToken, SetupTokenExpiresAt, Error string
}

func decode(t *testing.T, rec *httptest.ResponseRecorder) provisioned {
	t.Helper()
	var p provisioned
	if err := json.Unmarshal(rec.Body.Bytes(), &p); err != nil {
		t.Fatalf("body %q: %v", rec.Body, err)
	}
	return p
}

func expect(t *testing.T, rec *httptest.ResponseRecorder, code int, body string) {
	t.Helper()
	if rec.Code != code || strings.TrimSpace(rec.Body.String()) != body {
		t.Fatalf("got %d %s, want %d %s", rec.Code, strings.TrimSpace(rec.Body.String()), code, body)
	}
}

var tokenShape = regexp.MustCompile(`^[A-Za-z0-9_-]{43}$`)

func TestProvisionCreatesOnceAndReplays(t *testing.T) {
	h := newHarness(t)
	rec := h.provision(operator, key, provisionBody(email, false))
	p := decode(t, rec)
	if rec.Code != 201 || p.State != "pending" || !tokenShape.MatchString(p.SetupToken) {
		t.Fatalf("create: %d %+v", rec.Code, p)
	}
	if p.SetupTokenExpiresAt != "2026-12-04T12:00:00Z" {
		t.Fatalf("expiry %q, want 72 h after now", p.SetupTokenExpiresAt)
	}
	if rec.Header().Get("Cache-Control") != "no-store" {
		t.Fatal("token response is cacheable")
	}
	expect(t, h.provision(operator, key, provisionBody(email, false)), 200, `{"state":"pending"}`)
	expect(t, h.provision(operator, key, provisionBody("Admin@Example.com", false)), 200, `{"state":"pending"}`)
}

func TestProvisionConflicts(t *testing.T) {
	h := newHarness(t)
	h.provision(operator, key, provisionBody(email, false))
	expect(t, h.provision(operator, "tlm-admin-other", provisionBody(email, false)), 409, `{"error":"email_taken"}`)
	expect(t, h.provision(operator, key, provisionBody("other@example.com", false)), 422, `{"error":"idempotency_key_reused"}`)
}

func TestReissueInvalidatesTheOldToken(t *testing.T) {
	h := newHarness(t)
	old := decode(t, h.provision(operator, key, provisionBody(email, false))).SetupToken
	rec := h.provision(operator, key, provisionBody(email, true))
	fresh := decode(t, rec).SetupToken
	if rec.Code != 200 || !tokenShape.MatchString(fresh) || fresh == old {
		t.Fatalf("reissue: %d %s", rec.Code, rec.Body)
	}
	expect(t, h.setupJSON(old, password), 400, `{"error":"invalid_token"}`)
	expect(t, h.setupJSON(fresh, password), 200, `{"state":"active"}`)
	expect(t, h.provision(operator, key, provisionBody(email, true)), 409, `{"error":"already_active"}`)
	expect(t, h.provision(operator, key, provisionBody(email, false)), 200, `{"state":"active"}`)
}

func TestReissueOnUnknownKeyCreates(t *testing.T) {
	h := newHarness(t)
	rec := h.provision(operator, key, provisionBody(email, true))
	if rec.Code != 201 || !tokenShape.MatchString(decode(t, rec).SetupToken) {
		t.Fatalf("got %d %s", rec.Code, rec.Body)
	}
}

func TestInternalEndpointsNeedAnInternalClient(t *testing.T) {
	h := newHarness(t)
	for _, san := range []string{"", "probe", "tlm-gateway", "notification"} {
		expect(t, h.provision(san, key, provisionBody(email, false)), 403, `{"error":"forbidden_client"}`)
		expect(t, h.status(san, key), 403, `{"error":"forbidden_client"}`)
	}
	// The operator's old bare name is no longer an internal client.
	expect(t, h.status("tlm-tenant-operator", key), 403, `{"error":"forbidden_client"}`)
}

// The shared rule: verified chain, clientAuth EKU, and a DNS SAN equal to an allowed name.
func TestInternalClientRule(t *testing.T) {
	op, _ := url.Parse(operator)
	clientAuth := []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth}
	for name, c := range map[string]struct {
		cs   *tls.ConnectionState
		want bool
	}{
		"operator DNS SAN":           {verified(&x509.Certificate{DNSNames: []string{operator}, ExtKeyUsage: clientAuth}), true},
		"operator as a later SAN":    {verified(&x509.Certificate{DNSNames: []string{"probe", operator}, ExtKeyUsage: clientAuth}), true},
		"no TLS":                     {nil, false},
		"bare old name":              {verified(&x509.Certificate{DNSNames: []string{"tlm-tenant-operator"}, ExtKeyUsage: clientAuth}), false},
		"prefix of the name":         {verified(&x509.Certificate{DNSNames: []string{operator + ".evil"}, ExtKeyUsage: clientAuth}), false},
		"operator as a URI SAN":      {verified(&x509.Certificate{URIs: []*url.URL{op}, ExtKeyUsage: clientAuth}), false},
		"operator as an email SAN":   {verified(&x509.Certificate{EmailAddresses: []string{operator}, ExtKeyUsage: clientAuth}), false},
		"operator as the subject CN": {verified(&x509.Certificate{Subject: pkix.Name{CommonName: operator}, ExtKeyUsage: clientAuth}), false},
		"no EKU":                     {verified(&x509.Certificate{DNSNames: []string{operator}}), false},
		"serverAuth EKU only":        {verified(&x509.Certificate{DNSNames: []string{operator}, ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth}}), false},
		"unverified chain": {&tls.ConnectionState{PeerCertificates: []*x509.Certificate{
			{DNSNames: []string{operator}, ExtKeyUsage: clientAuth}}}, false},
	} {
		if got := server.InternalClient(c.cs, []string{operator}); got != c.want {
			t.Errorf("%s: InternalClient = %v, want %v", name, got, c.want)
		}
	}
	if server.InternalClient(verified(&x509.Certificate{DNSNames: []string{operator}, ExtKeyUsage: clientAuth}), nil) {
		t.Error("an empty allowlist admitted a client")
	}
	h := newHarness(t)
	r := httptest.NewRequest("GET", "/users/status?key=k", nil)
	r.TLS = verified(&x509.Certificate{URIs: []*url.URL{op}, ExtKeyUsage: clientAuth})
	expect(t, h.do(r), 403, `{"error":"forbidden_client"}`)
}

// A dead token is refused before bcrypt runs: with every hashing slot taken, it still gets
// invalid_token, while a live token gets busy.
func TestInvalidTokenSkipsBcrypt(t *testing.T) {
	h := newHarness(t)
	tok := decode(t, h.provision(operator, key, provisionBody(email, false))).SetupToken
	other := "tlm-admin-0b4a1c2e-1111-4222-8333-944455550000"
	expired := decode(t, h.provision(operator, other, provisionBody("other@example.com", false))).SetupToken
	h.hashing <- struct{}{}
	h.hashing <- struct{}{}
	for _, token := range []string{"made-up-token-made-up-token-made-up-token00", ""} {
		expect(t, h.setupJSON(token, password), 400, `{"error":"invalid_token"}`)
	}
	rec := h.setupJSON(tok, password)
	expect(t, rec, 503, `{"error":"busy"}`)
	if rec.Header().Get("Retry-After") != "1" {
		t.Errorf("busy answer without Retry-After: %q", rec.Header())
	}
	<-h.hashing
	<-h.hashing
	expect(t, h.setupJSON(tok, password), 200, `{"state":"active"}`)
	h.hashing <- struct{}{}
	h.hashing <- struct{}{}
	expect(t, h.setupJSON(tok, password), 400, `{"error":"invalid_token"}`)
	h.clock.Add(72 * time.Hour)
	expect(t, h.setupJSON(expired, password), 400, `{"error":"invalid_token"}`)
}

// Two hashes may run at once; a third concurrent setup is refused and its token stays usable.
func TestSetupBusyLeavesTheTokenUsable(t *testing.T) {
	h := newHarness(t)
	tok := decode(t, h.provision(operator, key, provisionBody(email, false))).SetupToken
	h.hashing <- struct{}{}
	expect(t, h.setupJSON(tok, "short"), 400, `{"error":"weak_password"}`)
	h.hashing <- struct{}{}
	expect(t, h.setupJSON(tok, password), 503, `{"error":"busy"}`)
	expect(t, h.status(operator, key), 200, `{"state":"pending"}`)
	<-h.hashing
	expect(t, h.setupJSON(tok, password), 200, `{"state":"active"}`)
	if len(h.hashing) != 1 {
		t.Fatalf("setup leaked a hashing slot: %d held", len(h.hashing))
	}
}

func TestSetupTokenWorksOnceAndRefusalsLookAlike(t *testing.T) {
	h := newHarness(t)
	tok := decode(t, h.provision(operator, key, provisionBody(email, false))).SetupToken
	expect(t, h.setupJSON(tok, "short"), 400, `{"error":"weak_password"}`)
	expect(t, h.setupJSON(tok, strings.Repeat("x", 73)), 400, `{"error":"weak_password"}`)
	expect(t, h.setupJSON(tok, strings.Repeat(" ", 12)), 400, `{"error":"weak_password"}`)
	// A weak password left the token usable.
	expect(t, h.setupJSON(tok, password), 200, `{"state":"active"}`)
	used := h.setupJSON(tok, password)
	unknown := h.setupJSON("made-up-token-made-up-token-made-up-token00", password)
	empty := h.setupJSON("", password)
	for name, rec := range map[string]*httptest.ResponseRecorder{"used": used, "unknown": unknown, "empty": empty} {
		if rec.Code != 400 || strings.TrimSpace(rec.Body.String()) != `{"error":"invalid_token"}` {
			t.Errorf("%s token: %d %s", name, rec.Code, rec.Body)
		}
	}
}

func TestExpiredTokenIsRefusedLikeAnUnknownOne(t *testing.T) {
	h := newHarness(t)
	tok := decode(t, h.provision(operator, key, provisionBody(email, false))).SetupToken
	h.clock.Add(72 * time.Hour)
	expect(t, h.setupJSON(tok, password), 400, `{"error":"invalid_token"}`)
	expect(t, h.status(operator, key), 200, `{"state":"pending"}`)
}

func TestShortConfiguredTTL(t *testing.T) {
	exp := tracetest.NewInMemoryExporter()
	tel := telemetry.New("t1", svcName, sdktrace.WithSyncer(exp))
	s := server.New(svcName, server.Routes, tel)
	c := &clock{now: time.Date(2026, 12, 1, 12, 0, 0, 0, time.UTC)}
	s.MountAccounts(&server.Accounts{
		Service:         &accounts.Service{Store: memory.New(), TokenTTL: 2 * time.Minute, BcryptCost: bcrypt.MinCost, Now: c.Now, Hashing: accounts.NewHashing()},
		InternalClients: []string{operator}, Log: slog.New(slog.DiscardHandler),
	})
	h := &harness{h: s.ServiceHandler(), clock: c}
	p := decode(t, h.provision(operator, key, provisionBody(email, false)))
	if p.SetupTokenExpiresAt != "2026-12-01T12:02:00Z" {
		t.Fatalf("expiry %q", p.SetupTokenExpiresAt)
	}
	c.Add(2*time.Minute + time.Second)
	expect(t, h.setupJSON(p.SetupToken, password), 400, `{"error":"invalid_token"}`)
}

func TestSetupFormPost(t *testing.T) {
	h := newHarness(t)
	tok := decode(t, h.provision(operator, key, provisionBody(email, false))).SetupToken
	post := func(v url.Values) *httptest.ResponseRecorder {
		r := httptest.NewRequest("POST", "/setup", strings.NewReader(v.Encode()))
		r.Header.Set("Content-Type", "application/x-www-form-urlencoded")
		return h.do(r)
	}
	expect(t, post(url.Values{"token": {tok}, "password": {password}, "password_confirm": {password + "!"}}), 400, `{"error":"invalid_request"}`)
	rec := post(url.Values{"token": {tok}, "password": {password}, "password_confirm": {password}})
	expect(t, rec, 200, `{"state":"active"}`)
	if rec.Header().Get("Cache-Control") != "no-store" {
		t.Error("setup response is cacheable")
	}
	r := httptest.NewRequest("POST", "/setup", strings.NewReader("token=x"))
	r.Header.Set("Content-Type", "text/plain")
	expect(t, h.do(r), 400, `{"error":"invalid_request"}`)
}

func TestSetupPage(t *testing.T) {
	h := newHarness(t)
	for _, target := range []string{"/setup", "/setup?token=abc_DEF-123", "/setup?token=%22%3E%3Cscript%3Ealert(1)%3C%2Fscript%3E"} {
		rec := h.do(httptest.NewRequest("GET", target, nil))
		if rec.Code != 200 {
			t.Fatalf("%s: %d", target, rec.Code)
		}
		want := map[string]string{
			"Content-Type":            "text/html; charset=utf-8",
			"Cache-Control":           "no-store",
			"Referrer-Policy":         "no-referrer",
			"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
			"X-Content-Type-Options":  "nosniff",
		}
		for k, v := range want {
			if got := rec.Header().Get(k); got != v {
				t.Errorf("%s: %s = %q, want %q", target, k, got, v)
			}
		}
		body := rec.Body.String()
		if strings.Contains(body, "<script") || !strings.Contains(body, `action="/setup"`) {
			t.Errorf("%s: unsafe or wrong form:\n%s", target, body)
		}
	}
	if body := h.do(httptest.NewRequest("GET", "/setup?token=abc_DEF-123", nil)).Body.String(); !strings.Contains(body, `value="abc_DEF-123"`) {
		t.Errorf("token not in the hidden field:\n%s", body)
	}
}

// Every path through the bootstrap, then a search of the logs and spans for the admin's data.
func TestNoPersonalDataOrSecretsInLogsOrSpans(t *testing.T) {
	h := newHarness(t)
	tok := decode(t, h.provision(operator, key, provisionBody(email, false))).SetupToken
	h.provision(operator, key, provisionBody(email, false))
	h.provision(operator, "tlm-admin-other", provisionBody(email, false))
	h.provision(operator, key, provisionBody("other@example.com", false))
	h.provision("probe", key, provisionBody(email, false))
	h.status(operator, key)
	h.do(httptest.NewRequest("GET", "/setup?token="+tok, nil))
	h.setupJSON(tok, "short")
	h.setupJSON(tok, password)
	h.setupJSON(tok, password)
	jwtText := h.loginToken(t, email, password)
	h.login(email, "wrong password!")
	h.login("nobody@example.com", password)
	h.validate(jwtText)
	h.validate(jwtText + "x")
	_ = h.tel.Provider.ForceFlush(t.Context())

	var spanText strings.Builder
	for _, sp := range h.spans.GetSpans() {
		fmt.Fprintln(&spanText, sp.Name)
		for _, kv := range sp.Attributes {
			fmt.Fprintln(&spanText, kv.Key, kv.Value.String())
		}
	}
	logs := h.logs.String()
	if !strings.Contains(logs, `"outcome":"created"`) || !strings.Contains(spanText.String(), "outcome created") {
		t.Fatalf("outcomes missing:\nlogs %s\nspans %s", logs, spanText.String())
	}
	if !strings.Contains(spanText.String(), "auth_outcome ok") || !strings.Contains(logs, `"outcome":"signed_in"`) {
		t.Fatalf("login outcomes missing:\nlogs %s\nspans %s", logs, spanText.String())
	}
	for _, secret := range []string{email, "other@example.com", "nobody@example.com", first, last, tok, password, "wrong password!", "Admin", jwtText[:30], "eyJ"} {
		if strings.Contains(logs, secret) || strings.Contains(spanText.String(), secret) {
			t.Errorf("%q leaked into logs or spans", secret)
		}
	}
	if !strings.Contains(spanText.String(), "tenant t1") {
		t.Error("handler spans lack the tenant attribute")
	}
}

func TestUsersMetricsByRouteAndCode(t *testing.T) {
	h := newHarness(t)
	h.provision(operator, key, provisionBody(email, false))
	h.provision("probe", key, provisionBody(email, false))
	rec := httptest.NewRecorder()
	h.admin.ServeHTTP(rec, httptest.NewRequest("GET", "/metrics", nil))
	body, _ := io.ReadAll(rec.Body)
	for _, want := range []string{
		`http_requests_total{code="201",method="POST",route="/users",tenant="t1"} 1`,
		`http_requests_total{code="403",method="POST",route="/users",tenant="t1"} 1`,
	} {
		if !strings.Contains(string(body), want) {
			t.Errorf("missing %s", want)
		}
	}
}

func TestReadinessCheck(t *testing.T) {
	s := server.New(svcName, server.Routes, telemetry.New("t1", svcName))
	var down atomic.Bool
	s.SetReadinessCheck(func(context.Context) error {
		if down.Load() {
			return errors.New("database down")
		}
		return nil
	})
	s.SetReady(true)
	if c := do(s.AdminHandler(), "GET", "/readyz").Code; c != 200 {
		t.Fatalf("ready = %d", c)
	}
	down.Store(true)
	if c := do(s.AdminHandler(), "GET", "/readyz").Code; c != 503 {
		t.Fatalf("database down = %d", c)
	}
}

func (h *harness) login(mail, pw string) *httptest.ResponseRecorder {
	b, _ := json.Marshal(map[string]string{"email": mail, "password": pw})
	r := httptest.NewRequest("POST", "/login", bytes.NewReader(b))
	r.Header.Set("Content-Type", "application/json")
	return h.do(withSAN(r, "tlm-gateway"))
}

func (h *harness) validate(token string) *httptest.ResponseRecorder {
	r := httptest.NewRequest("GET", "/validate", nil)
	if token != "" {
		r.Header.Set("Authorization", "Bearer "+token)
	}
	return h.do(r)
}

// activate provisions the admin and completes setup with password.
func (h *harness) activate(t *testing.T) {
	t.Helper()
	tok := decode(t, h.provision(operator, key, provisionBody(email, false))).SetupToken
	expect(t, h.setupJSON(tok, password), 200, `{"state":"active"}`)
}

func (h *harness) loginToken(t *testing.T, mail, pw string) string {
	t.Helper()
	rec := h.login(mail, pw)
	var body struct{ Token, TokenType, ExpiresAt string }
	if rec.Code != 200 || json.Unmarshal(rec.Body.Bytes(), &body) != nil || body.TokenType != "Bearer" {
		t.Fatalf("login: %d %s", rec.Code, rec.Body)
	}
	return body.Token
}

func TestLoginIssuesATokenEveryServiceAccepts(t *testing.T) {
	h := newHarness(t)
	h.activate(t)
	rec := h.login("Admin@Example.com", password)
	var body struct{ Token, TokenType, ExpiresAt string }
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil || rec.Code != 200 {
		t.Fatalf("login: %d %s", rec.Code, rec.Body)
	}
	if body.TokenType != "Bearer" || body.ExpiresAt != "2026-12-01T13:00:00Z" || rec.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("login response %+v, cache %q", body, rec.Header().Get("Cache-Control"))
	}
	c, err := jwt.NewVerifier(secret, "t1").Verify(body.Token, h.clock.Now())
	if err != nil {
		t.Fatal(err)
	}
	if c.Iss != "nexus-auth" || c.Aud != "nexus" || c.Tenant != "t1" || c.Role != "workspace-admin" || c.Sub == "" || c.Exp-c.Iat != 3600 {
		t.Fatalf("claims %+v", c)
	}
	payload, _ := json.Marshal(c)
	if strings.Contains(string(payload), "example.com") || strings.Contains(string(payload), first) {
		t.Fatalf("claims carry personal data: %s", payload)
	}
	expect(t, h.validate(body.Token), 200, fmt.Sprintf(`{"exp":%d,"role":"workspace-admin","sub":"%s"}`, c.Exp, c.Sub))
}

func TestLoginRefusalsLookAlike(t *testing.T) {
	h := newHarness(t)
	h.provision(operator, key, provisionBody(email, false)) // pending: no password yet
	pending := h.login(email, password)
	h2 := newHarness(t)
	h2.activate(t)
	for name, rec := range map[string]*httptest.ResponseRecorder{
		"pending":        pending,
		"unknown email":  h2.login("nobody@example.com", password),
		"wrong password": h2.login(email, password+"x"),
		"too long":       h2.login(email, strings.Repeat("p", 100)),
	} {
		if rec.Code != 401 || strings.TrimSpace(rec.Body.String()) != `{"error":"invalid_credentials"}` {
			t.Errorf("%s: %d %s", name, rec.Code, rec.Body)
		}
	}
	for _, body := range []string{"", "{", `{"email":"","password":"x"}`, `{"email":"a@example.com"}`, `{"email":"a@example.com","password":"x"} {}`} {
		r := httptest.NewRequest("POST", "/login", strings.NewReader(body))
		r.Header.Set("Content-Type", "application/json")
		expect(t, h2.do(r), 400, `{"error":"invalid_request"}`)
	}
}

func TestLoginBusySharesTheHashingSlots(t *testing.T) {
	h := newHarness(t)
	h.activate(t)
	h.hashing <- struct{}{}
	h.hashing <- struct{}{}
	rec := h.login(email, password)
	if rec.Code != 503 || rec.Header().Get("Retry-After") != "1" {
		t.Fatalf("busy login: %d %s", rec.Code, rec.Body)
	}
	<-h.hashing
	<-h.hashing
	h.loginToken(t, email, password)
	if len(h.hashing) != 0 {
		t.Fatalf("login leaked a hashing slot: %d held", len(h.hashing))
	}
}

func TestValidateRefusesBadTokens(t *testing.T) {
	h := newHarness(t)
	h.activate(t)
	good := h.loginToken(t, email, password)
	other := jwt.Sign([]byte(secret), jwt.Claims{Iss: jwt.Issuer, Aud: jwt.Audience, Sub: "u", Tenant: "t2", Role: "member",
		Iat: h.clock.Now().Unix(), Exp: h.clock.Now().Add(time.Hour).Unix()})
	for name, tok := range map[string]string{"none": "", "garbage": "x.y.z", "other tenant": other, "bad signature": good[:len(good)-2] + "AA"} {
		rec := h.validate(tok)
		if rec.Code != 401 || rec.Header().Get("WWW-Authenticate") != "Bearer" || strings.TrimSpace(rec.Body.String()) != `{"error":"unauthorized"}` {
			t.Errorf("%s: %d %s", name, rec.Code, rec.Body)
		}
	}
	h.clock.Add(time.Hour + 30*time.Second)
	if c := h.validate(good).Code; c != 200 {
		t.Fatalf("within leeway: %d", c)
	}
	h.clock.Add(time.Second)
	if c := h.validate(good).Code; c != 401 {
		t.Fatalf("expired: %d", c)
	}
}
