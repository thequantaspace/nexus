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
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"log/slog"
	"net/http"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/trace"

	"github.com/thequantaspace/nexus/services/messaging/internal/jwt"
	"github.com/thequantaspace/nexus/services/messaging/internal/store"
)

const (
	maxBodyBytes   = 64 << 10
	maxTextRunes   = 4000
	maxQueryBytes  = 200
	defaultHistory = 50
	defaultResults = 20
	maxPage        = 100
	// publishTimeout bounds the best-effort hand-off to realtime-gateway.
	publishTimeout = 2 * time.Second
)

var uuidRE = regexp.MustCompile(`^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$`)

// Channels answers whether a channel exists, asking as the caller (token).
type Channels interface {
	ChannelExists(ctx context.Context, channelID, token string) (bool, error)
}

// Publisher fans a new message out to the tenant's open sockets.
type Publisher interface {
	Publish(ctx context.Context, m store.Message) error
}

// Messages serves the messaging endpoints (docs/messaging.md).
type Messages struct {
	Store     store.MessageStore
	Channels  Channels
	Publisher Publisher
	Verifier  *jwt.Verifier
	// InternalClients are the client certificate DNS names allowed on GET /messages/search.
	InternalClients []string
	Now             func() time.Time
	Log             *slog.Logger
}

// MountMessages implements every messaging route.
func (s *Server) MountMessages(m *Messages) {
	s.Handle(Route{"POST", "/messages"}, m.create)
	s.Handle(Route{"GET", "/channels/{id}/messages"}, m.history)
	s.Handle(Route{"GET", "/messages/search"}, m.search)
}

// create stores a message in a channel the tenant has, then hands it to realtime-gateway. The
// hand-off is best effort: the message is stored, so its failure never fails the request.
func (m *Messages) create(w http.ResponseWriter, r *http.Request) {
	const route = "/messages"
	claims, ok := m.authenticate(w, r)
	if !ok {
		return
	}
	var in struct {
		ChannelID string `json:"channelId"`
		Text      string `json:"text"`
	}
	if !decodeJSON(w, r, &in) || !uuidRE.MatchString(in.ChannelID) || !validText(in.Text) {
		m.fail(w, r, route, http.StatusBadRequest, "invalid_request")
		return
	}
	channelID := strings.ToLower(in.ChannelID)
	exists, err := m.Channels.ChannelExists(r.Context(), channelID, bearer(r))
	switch {
	case err != nil:
		m.Log.Error("workspace", "route", route, "error", err.Error())
		m.fail(w, r, route, http.StatusServiceUnavailable, "unavailable")
		return
	case !exists:
		m.fail(w, r, route, http.StatusNotFound, "channel_not_found")
		return
	}
	msg, err := m.Store.Create(r.Context(), store.NewMessage{ChannelID: channelID, AuthorID: strings.ToLower(claims.Sub), Text: in.Text})
	if err != nil {
		m.Log.Error("store", "route", route, "error", err.Error())
		m.fail(w, r, route, http.StatusServiceUnavailable, "unavailable")
		return
	}
	m.publish(r, msg)
	m.outcome(r, route, "created")
	writeJSON(w, http.StatusCreated, msg)
}

func (m *Messages) publish(r *http.Request, msg store.Message) {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(r.Context()), publishTimeout)
	defer cancel()
	outcome := "published"
	if err := m.Publisher.Publish(ctx, msg); err != nil {
		outcome = "publish_failed"
		m.Log.Warn("publish", "error", err.Error())
	}
	trace.SpanFromContext(r.Context()).SetAttributes(attribute.String("publish_outcome", outcome))
	m.Log.Info("publish", "outcome", outcome)
}

// history lists a channel's messages, newest first. Channels are public within the tenant, and an
// unknown channel simply has no messages, so it asks workspace nothing.
func (m *Messages) history(w http.ResponseWriter, r *http.Request) {
	const route = "/channels/{id}/messages"
	if _, ok := m.authenticate(w, r); !ok {
		return
	}
	q := r.URL.Query()
	limit, okLimit := pageSize(q.Get("limit"), defaultHistory)
	var before time.Time
	okBefore := true
	if v := q.Get("before"); v != "" {
		var err error
		before, err = time.Parse(time.RFC3339Nano, v)
		okBefore = err == nil
	}
	id := r.PathValue("id")
	if !okLimit || !okBefore || !uuidRE.MatchString(id) {
		m.fail(w, r, route, http.StatusBadRequest, "invalid_request")
		return
	}
	msgs, err := m.Store.List(r.Context(), strings.ToLower(id), before, limit)
	if err != nil {
		m.Log.Error("store", "route", route, "error", err.Error())
		m.fail(w, r, route, http.StatusServiceUnavailable, "unavailable")
		return
	}
	m.outcome(r, route, "listed")
	writeJSON(w, http.StatusOK, map[string][]store.Message{"messages": msgs})
}

// search is the internal full-text query behind the search service. The caller must be an
// internal client and must forward the user's token.
func (m *Messages) search(w http.ResponseWriter, r *http.Request) {
	const route = "/messages/search"
	if !InternalClient(r.TLS, m.InternalClients) {
		m.fail(w, r, route, http.StatusForbidden, "forbidden_client")
		return
	}
	if _, ok := m.authenticate(w, r); !ok {
		return
	}
	q := r.URL.Query()
	query := q.Get("q")
	limit, ok := pageSize(q.Get("limit"), defaultResults)
	if !ok || strings.TrimSpace(query) == "" || len(query) > maxQueryBytes || !utf8.ValidString(query) {
		m.fail(w, r, route, http.StatusBadRequest, "invalid_request")
		return
	}
	results, err := m.Store.Search(r.Context(), query, limit)
	if err != nil {
		m.Log.Error("store", "route", route, "error", err.Error())
		m.fail(w, r, route, http.StatusServiceUnavailable, "unavailable")
		return
	}
	m.outcome(r, route, "searched")
	writeJSON(w, http.StatusOK, map[string][]store.Message{"results": results})
}

// authenticate also requires a UUID subject: auth issues user IDs, and the author column is a uuid.
func (m *Messages) authenticate(w http.ResponseWriter, r *http.Request) (jwt.Claims, bool) {
	claims, ok := Authenticate(w, r, m.Verifier, m.Now())
	if ok && !uuidRE.MatchString(claims.Sub) {
		trace.SpanFromContext(r.Context()).SetAttributes(attribute.String("auth_outcome", "invalid"))
		w.Header().Set("WWW-Authenticate", "Bearer")
		writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "unauthorized"})
		return jwt.Claims{}, false
	}
	return claims, ok
}

// outcome records the result code on the request span and in the one log line per request.
// Neither ever carries the token, the message text or the search query.
func (m *Messages) outcome(r *http.Request, route, code string) {
	trace.SpanFromContext(r.Context()).SetAttributes(attribute.String("outcome", code))
	m.Log.Info("request", "route", route, "outcome", code)
}

func (m *Messages) fail(w http.ResponseWriter, r *http.Request, route string, status int, code string) {
	m.outcome(r, route, code)
	writeJSON(w, status, map[string]string{"error": code})
}

// InternalClient is the rule nexus services apply to internal endpoints: the client certificate
// chains to our CA (the handshake verified it against ca.crt), carries the clientAuth extended key
// usage, and has a DNS SAN exactly equal to an allowed name.
func InternalClient(cs *tls.ConnectionState, allowed []string) bool {
	if cs == nil || len(cs.VerifiedChains) == 0 || len(cs.PeerCertificates) == 0 {
		return false
	}
	c := cs.PeerCertificates[0]
	return slices.Contains(c.ExtKeyUsage, x509.ExtKeyUsageClientAuth) &&
		slices.ContainsFunc(c.DNSNames, func(n string) bool { return slices.Contains(allowed, n) })
}

// validText is 1 to maxTextRunes characters of valid UTF-8, not only white space, and without NUL,
// which a Postgres text column can't hold.
func validText(t string) bool {
	n := utf8.RuneCountInString(t)
	return n >= 1 && n <= maxTextRunes && utf8.ValidString(t) && !strings.ContainsRune(t, 0) &&
		strings.IndexFunc(t, func(r rune) bool { return !unicode.IsSpace(r) }) >= 0
}

// pageSize parses a limit between 1 and maxPage; empty means def.
func pageSize(v string, def int) (int, bool) {
	if v == "" {
		return def, true
	}
	n, err := strconv.Atoi(v)
	return n, err == nil && n >= 1 && n <= maxPage
}

func decodeJSON(w http.ResponseWriter, r *http.Request, v any) bool {
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, maxBodyBytes))
	if err := dec.Decode(v); err != nil {
		return false
	}
	return !dec.More()
}
