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

package server

import (
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"html/template"
	"io"
	"log/slog"
	"mime"
	"net/http"
	"net/mail"
	"net/url"
	"regexp"
	"slices"
	"strings"
	"time"
	"unicode"

	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/trace"

	"github.com/thequantaspace/nexus/services/auth/internal/accounts"
	"github.com/thequantaspace/nexus/services/auth/internal/jwt"
	"github.com/thequantaspace/nexus/services/auth/internal/store"
)

const (
	maxBodyBytes   = 64 << 10
	maxKeyLength   = 200
	maxEmailLength = 254
	maxNameLength  = 100
	// maxPasswordInput bounds what we pass to bcrypt; longer passwords can't match anyway.
	maxPasswordInput = 1024
	// setupCSP allows inline styles and posting the form to ourselves, and nothing else. No page may
	// frame ours, and a <base> tag can't redirect the form.
	setupCSP = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)

var roleName = regexp.MustCompile(`^[a-z][a-z0-9-]{0,63}$`)

// Accounts serves the auth endpoints (docs/auth.md): the admin bootstrap (onboarding contract
// v1), sign-in and token validation.
type Accounts struct {
	Service *accounts.Service
	// Verifier checks the tokens Service signs, for GET /validate.
	Verifier *jwt.Verifier
	// InternalClients are the client certificate DNS names allowed on the internal endpoints.
	InternalClients []string
	Log             *slog.Logger
}

// MountAccounts implements every auth route.
func (s *Server) MountAccounts(a *Accounts) {
	s.Handle(Route{"POST", "/users"}, a.internal(a.provision))
	s.Handle(Route{"GET", "/users/status"}, a.internal(a.status))
	s.Handle(Route{"GET", "/setup"}, a.setupForm)
	s.Handle(Route{"POST", "/setup"}, a.completeSetup)
	s.Handle(Route{"POST", "/login"}, a.login)
	s.Handle(Route{"GET", "/validate"}, a.validate)
}

type loginResponse struct {
	Token     string `json:"token"`
	TokenType string `json:"tokenType"`
	ExpiresAt string `json:"expiresAt"`
}

// login signs a user in. Unknown email, pending user and wrong password give the same 401.
func (a *Accounts) login(w http.ResponseWriter, r *http.Request) {
	const route = "/login"
	w.Header().Set("Cache-Control", "no-store")
	var in struct {
		Email    string `json:"email"`
		Password string `json:"password"`
	}
	if !decodeJSON(w, r, &in) || in.Email == "" || len(in.Email) > maxEmailLength || in.Password == "" ||
		len(in.Password) > maxPasswordInput {
		a.fail(w, r, route, http.StatusBadRequest, "invalid_request")
		return
	}
	sess, err := a.Service.Login(r.Context(), in.Email, in.Password)
	switch {
	case err == nil:
		a.outcome(r, route, "signed_in")
		writeJSON(w, http.StatusOK, loginResponse{Token: sess.Token, TokenType: "Bearer", ExpiresAt: sess.ExpiresAt.Format(time.RFC3339)})
	case errors.Is(err, accounts.ErrInvalidCredentials):
		a.fail(w, r, route, http.StatusUnauthorized, "invalid_credentials")
	case errors.Is(err, accounts.ErrBusy):
		w.Header().Set("Retry-After", "1")
		a.fail(w, r, route, http.StatusServiceUnavailable, "busy")
	default:
		a.Log.Error("store", "route", route, "error", err.Error())
		a.fail(w, r, route, http.StatusServiceUnavailable, "unavailable")
	}
}

// validate answers what a bearer token says. It is internal (unrouted) but needs no client
// allow-list: the token is the credential, and the answer holds nothing its holder can't read.
func (a *Accounts) validate(w http.ResponseWriter, r *http.Request) {
	claims, ok := Authenticate(w, r, a.Verifier, a.Service.Now())
	if !ok {
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"sub": claims.Sub, "role": claims.Role, "exp": claims.Exp})
}

// outcome records the result code on the request span and in the one log line per request.
// Neither ever carries the email, the names, the token or the password.
func (a *Accounts) outcome(r *http.Request, route, code string) {
	trace.SpanFromContext(r.Context()).SetAttributes(attribute.String("outcome", code))
	a.Log.Info("request", "route", route, "outcome", code)
}

func (a *Accounts) fail(w http.ResponseWriter, r *http.Request, route string, status int, code string) {
	a.outcome(r, route, code)
	writeJSON(w, status, map[string]string{"error": code})
}

// internal admits only internal clients (InternalClient).
func (a *Accounts) internal(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if !InternalClient(r.TLS, a.InternalClients) {
			a.fail(w, r, r.URL.Path, http.StatusForbidden, "forbidden_client")
			return
		}
		next(w, r)
	}
}

// InternalClient is the rule both nexus services apply to internal endpoints: the client
// certificate chains to our CA (the handshake verified it against ca.crt), carries the clientAuth
// extended key usage, and has a DNS SAN exactly equal to an allowed name. Other SAN types and the
// subject CN never count, because the allowed names are DNS names our CA issues as DNS SANs.
func InternalClient(cs *tls.ConnectionState, allowed []string) bool {
	if cs == nil || len(cs.VerifiedChains) == 0 || len(cs.PeerCertificates) == 0 {
		return false
	}
	c := cs.PeerCertificates[0]
	return slices.Contains(c.ExtKeyUsage, x509.ExtKeyUsageClientAuth) &&
		slices.ContainsFunc(c.DNSNames, func(n string) bool { return slices.Contains(allowed, n) })
}

type provisionRequest struct {
	FirstName         string `json:"firstName"`
	LastName          string `json:"lastName"`
	Email             string `json:"email"`
	Role              string `json:"role"`
	ReissueSetupToken bool   `json:"reissueSetupToken"`
}

type provisionResponse struct {
	State               store.UserState `json:"state"`
	SetupToken          string          `json:"setupToken,omitempty"`
	SetupTokenExpiresAt string          `json:"setupTokenExpiresAt,omitempty"`
}

func (a *Accounts) provision(w http.ResponseWriter, r *http.Request) {
	const route = "/users"
	key, ok := idempotencyKey(r)
	var req provisionRequest
	if !ok || !decodeJSON(w, r, &req) || !validUser(req) {
		a.fail(w, r, route, http.StatusBadRequest, "invalid_request")
		return
	}
	u := store.NewUser{Email: strings.ToLower(req.Email), FirstName: req.FirstName, LastName: req.LastName, Role: req.Role}
	res, err := a.Service.Provision(r.Context(), u, key, req.ReissueSetupToken)
	switch {
	case errors.Is(err, store.ErrEmailTaken):
		a.fail(w, r, route, http.StatusConflict, "email_taken")
		return
	case errors.Is(err, store.ErrKeyReused):
		a.fail(w, r, route, http.StatusUnprocessableEntity, "idempotency_key_reused")
		return
	case errors.Is(err, store.ErrAlreadyActive):
		a.fail(w, r, route, http.StatusConflict, "already_active")
		return
	case err != nil:
		a.Log.Error("store", "route", route, "error", err.Error())
		a.fail(w, r, route, http.StatusServiceUnavailable, "unavailable")
		return
	}
	body := provisionResponse{State: res.State}
	status, code := http.StatusOK, "replayed"
	if res.Token != nil {
		body.SetupToken, body.SetupTokenExpiresAt = res.Token.Value, res.Token.ExpiresAt.Format(time.RFC3339)
		code = "reissued"
	}
	if res.Created {
		status, code = http.StatusCreated, "created"
	}
	a.outcome(r, route, code)
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, status, body)
}

func (a *Accounts) status(w http.ResponseWriter, r *http.Request) {
	const route = "/users/status"
	key := r.URL.Query().Get("key")
	if !validKey(key) {
		a.fail(w, r, route, http.StatusBadRequest, "invalid_request")
		return
	}
	st, err := a.Service.State(r.Context(), key)
	switch {
	case errors.Is(err, store.ErrNotFound):
		a.fail(w, r, route, http.StatusNotFound, "not_found")
		return
	case err != nil:
		a.Log.Error("store", "route", route, "error", err.Error())
		a.fail(w, r, route, http.StatusServiceUnavailable, "unavailable")
		return
	}
	a.outcome(r, route, string(st))
	writeJSON(w, http.StatusOK, map[string]store.UserState{"state": st})
}

var setupPage = template.Must(template.New("setup").Parse(`<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Set your password</title>
<style>
body{font-family:system-ui,sans-serif;max-width:28rem;margin:3rem auto;padding:0 1rem;color:#1f2328}
label{display:block;margin-top:1rem}
input{width:100%;padding:.5rem;margin-top:.25rem;box-sizing:border-box}
button{margin-top:1.5rem;padding:.6rem 1.2rem}
p{color:#57606a}
</style>
</head>
<body>
<h1>Set your password</h1>
<p>Choose a password of 12 to 72 characters. This link works once.</p>
<form method="post" action="/setup">
<input type="hidden" name="token" value="{{.Token}}">
<label>New password<input type="password" name="password" autocomplete="new-password" minlength="12" maxlength="72" required></label>
<label>Repeat the password<input type="password" name="password_confirm" autocomplete="new-password" minlength="12" maxlength="72" required></label>
<button type="submit">Set password</button>
</form>
</body>
</html>
`))

// setupForm serves the page behind the setup link. It never looks the token up, so it can't be
// used to test tokens, and it answers 200 with or without one, which the smoke check relies on.
func (a *Accounts) setupForm(w http.ResponseWriter, r *http.Request) {
	token := r.URL.Query().Get("token")
	if len(token) > accounts.MaxTokenLength {
		token = ""
	}
	h := w.Header()
	h.Set("Content-Type", "text/html; charset=utf-8")
	h.Set("Cache-Control", "no-store")
	h.Set("Referrer-Policy", "no-referrer")
	h.Set("Content-Security-Policy", setupCSP)
	h.Set("X-Content-Type-Options", "nosniff")
	w.WriteHeader(http.StatusOK)
	trace.SpanFromContext(r.Context()).SetAttributes(attribute.String("outcome", "form"))
	_ = setupPage.Execute(w, struct{ Token string }{token})
}

func (a *Accounts) completeSetup(w http.ResponseWriter, r *http.Request) {
	const route = "/setup"
	w.Header().Set("Cache-Control", "no-store")
	token, password, ok := setupInput(w, r)
	if !ok {
		a.fail(w, r, route, http.StatusBadRequest, "invalid_request")
		return
	}
	switch err := a.Service.CompleteSetup(r.Context(), token, password); {
	case err == nil:
		a.outcome(r, route, "activated")
		writeJSON(w, http.StatusOK, map[string]store.UserState{"state": store.StateActive})
	case errors.Is(err, accounts.ErrWeakPassword):
		a.fail(w, r, route, http.StatusBadRequest, "weak_password")
	case errors.Is(err, store.ErrInvalidToken):
		a.fail(w, r, route, http.StatusBadRequest, "invalid_token")
	case errors.Is(err, accounts.ErrBusy):
		w.Header().Set("Retry-After", "1")
		a.fail(w, r, route, http.StatusServiceUnavailable, "busy")
	default:
		a.Log.Error("store", "route", route, "error", err.Error())
		a.fail(w, r, route, http.StatusServiceUnavailable, "unavailable")
	}
}

// setupInput reads {token, password} from JSON, or the HTML form's fields. A form whose two
// password fields differ is invalid.
func setupInput(w http.ResponseWriter, r *http.Request) (token, password string, ok bool) {
	mt, _, _ := mime.ParseMediaType(r.Header.Get("Content-Type"))
	switch mt {
	case "application/json":
		var in struct{ Token, Password string }
		if !decodeJSON(w, r, &in) {
			return "", "", false
		}
		return in.Token, in.Password, true
	case "application/x-www-form-urlencoded":
		raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxBodyBytes))
		if err != nil {
			return "", "", false
		}
		form, err := url.ParseQuery(string(raw))
		if err != nil {
			return "", "", false
		}
		if c, has := form["password_confirm"]; has && (len(c) != 1 || c[0] != form.Get("password")) {
			return "", "", false
		}
		return form.Get("token"), form.Get("password"), true
	}
	return "", "", false
}

func decodeJSON(w http.ResponseWriter, r *http.Request, v any) bool {
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, maxBodyBytes))
	if err := dec.Decode(v); err != nil {
		return false
	}
	return !dec.More()
}

func idempotencyKey(r *http.Request) (string, bool) {
	values := r.Header.Values("Idempotency-Key")
	if len(values) != 1 || !validKey(values[0]) {
		return "", false
	}
	return values[0], true
}

func validKey(k string) bool {
	if k == "" || len(k) > maxKeyLength {
		return false
	}
	for _, c := range k {
		if c < 0x21 || c > 0x7e {
			return false
		}
	}
	return true
}

func validUser(req provisionRequest) bool {
	if len(req.Email) > maxEmailLength || strings.Count(req.Email, "@") != 1 || strings.ContainsFunc(req.Email, unicode.IsSpace) {
		return false
	}
	if addr, err := mail.ParseAddress(req.Email); err != nil || addr.Address != req.Email || addr.Name != "" {
		return false
	}
	return validName(req.FirstName) && validName(req.LastName) && roleName.MatchString(req.Role)
}

func validName(n string) bool {
	return n != "" && len(n) <= maxNameLength && strings.TrimSpace(n) != "" && !strings.ContainsFunc(n, unicode.IsControl)
}
