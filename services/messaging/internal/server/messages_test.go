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
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"

	"github.com/thequantaspace/nexus/services/messaging/internal/jwt"
	"github.com/thequantaspace/nexus/services/messaging/internal/server"
	"github.com/thequantaspace/nexus/services/messaging/internal/store"
	"github.com/thequantaspace/nexus/services/messaging/internal/store/memory"
	"github.com/thequantaspace/nexus/services/messaging/internal/telemetry"
)

const (
	secret  = "unit-test-jwt-secret-for-messaging-only"
	userID  = "6f1c2b0e-8a4d-4c3e-9b7a-2d5e1f0a9c41"
	channel = "0b9f6c1e-3d2a-4f5b-8c7d-1e2f3a4b5c6d"
)

var now = time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)

type fakeChannels struct {
	mu     sync.Mutex
	ids    []string
	err    error
	tokens []string
}

func (f *fakeChannels) ChannelExists(_ context.Context, id, token string) (bool, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.tokens = append(f.tokens, token)
	if f.err != nil {
		return false, f.err
	}
	for _, c := range f.ids {
		if c == id {
			return true, nil
		}
	}
	return false, nil
}

type fakePublisher struct {
	mu   sync.Mutex
	got  []store.Message
	err  error
	ctxs []bool // whether each call had a deadline
}

func (f *fakePublisher) Publish(ctx context.Context, m store.Message) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	_, ok := ctx.Deadline()
	f.ctxs = append(f.ctxs, ok)
	f.got = append(f.got, m)
	return f.err
}

type harness struct {
	h        http.Handler
	store    *memory.Store
	channels *fakeChannels
	pub      *fakePublisher
	logs     *bytes.Buffer
	spans    *tracetest.InMemoryExporter
}

func newHarness(t *testing.T) *harness {
	t.Helper()
	exp := tracetest.NewInMemoryExporter()
	tel := telemetry.New("t1", "messaging", sdktrace.WithSyncer(exp))
	h := &harness{store: memory.New(), channels: &fakeChannels{ids: []string{channel}}, pub: &fakePublisher{},
		logs: &bytes.Buffer{}, spans: exp}
	s := server.New("messaging", server.Routes, tel)
	s.MountMessages(&server.Messages{
		Store: h.store, Channels: h.channels, Publisher: h.pub,
		Verifier:        jwt.NewVerifier(secret, "t1"),
		InternalClients: []string{"search"},
		Now:             func() time.Time { return now },
		Log:             slog.New(slog.NewJSONHandler(h.logs, nil)),
	})
	h.h = s.ServiceHandler()
	return h
}

func token(sub string, exp time.Time) string {
	return jwt.Sign([]byte(secret), jwt.Claims{Iss: "nexus-auth", Aud: "nexus", Sub: sub, Tenant: "t1",
		Role: "member", Iat: now.Add(-time.Minute).Unix(), Exp: exp.Unix()})
}

var good = token(userID, now.Add(time.Hour))

// internal marks the request as coming over mTLS from a verified client certificate.
func internal(r *http.Request, eku x509.ExtKeyUsage, san string) {
	c := &x509.Certificate{ExtKeyUsage: []x509.ExtKeyUsage{eku}, DNSNames: []string{san}}
	r.TLS = &tls.ConnectionState{PeerCertificates: []*x509.Certificate{c}, VerifiedChains: [][]*x509.Certificate{{c}}}
}

func (h *harness) do(method, path, tok, body string, opts ...func(*http.Request)) *httptest.ResponseRecorder {
	req := httptest.NewRequest(method, path, strings.NewReader(body))
	if tok != "" {
		req.Header.Set("Authorization", "Bearer "+tok)
	}
	for _, o := range opts {
		o(req)
	}
	rec := httptest.NewRecorder()
	h.h.ServeHTTP(rec, req)
	return rec
}

func post(text string) string {
	b, _ := json.Marshal(map[string]string{"channelId": channel, "text": text})
	return string(b)
}

func errorCode(t *testing.T, rec *httptest.ResponseRecorder) string {
	t.Helper()
	var body struct{ Error string }
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("body %q: %v", rec.Body, err)
	}
	return body.Error
}

func TestPostThenListAndPublish(t *testing.T) {
	h := newHarness(t)
	rec := h.do("POST", "/messages", good, post("hello from the test"))
	if rec.Code != http.StatusCreated || rec.Header().Get(server.ServiceHeader) != "messaging" {
		t.Fatalf("post = %d %s", rec.Code, rec.Body)
	}
	var m store.Message
	if err := json.Unmarshal(rec.Body.Bytes(), &m); err != nil {
		t.Fatal(err)
	}
	if m.ChannelID != channel || m.AuthorID != userID || m.Text != "hello from the test" || len(m.ID) != 36 {
		t.Fatalf("created %+v", m)
	}
	if len(h.pub.got) != 1 || h.pub.got[0] != m || !h.pub.ctxs[0] {
		t.Fatalf("published %+v (deadline %v)", h.pub.got, h.pub.ctxs)
	}
	if len(h.channels.tokens) != 1 || h.channels.tokens[0] != good {
		t.Fatal("the caller's token was not forwarded to workspace")
	}
	h.do("POST", "/messages", good, post("second"))
	rec = h.do("GET", "/channels/"+channel+"/messages", good, "")
	var list struct{ Messages []store.Message }
	if err := json.Unmarshal(rec.Body.Bytes(), &list); err != nil || rec.Code != 200 {
		t.Fatalf("list = %d %s", rec.Code, rec.Body)
	}
	if len(list.Messages) != 2 || list.Messages[0].Text != "second" || list.Messages[1].ID != m.ID {
		t.Fatalf("list %+v", list.Messages)
	}
}

func TestPostIsStoredWhenPublishFails(t *testing.T) {
	h := newHarness(t)
	h.pub.err = errors.New("realtime: status 503")
	if rec := h.do("POST", "/messages", good, post("still stored")); rec.Code != http.StatusCreated {
		t.Fatalf("post = %d", rec.Code)
	}
	if got, _ := h.store.List(context.Background(), channel, time.Time{}, 10); len(got) != 1 {
		t.Fatal("message not stored")
	}
	if !strings.Contains(h.logs.String(), `"outcome":"publish_failed"`) {
		t.Fatalf("publish failure not logged:\n%s", h.logs)
	}
}

func TestPostRefusals(t *testing.T) {
	h := newHarness(t)
	long := strings.Repeat("é", 4001)
	for name, c := range map[string]struct {
		tok, body string
		code      int
		err       string
	}{
		"no token":         {"", post("x"), 401, "unauthorized"},
		"expired token":    {token(userID, now.Add(-time.Hour)), post("x"), 401, "unauthorized"},
		"non-uuid subject": {token("admin", now.Add(time.Hour)), post("x"), 401, "unauthorized"},
		"not json":         {good, "text=x", 400, "invalid_request"},
		"two documents":    {good, post("x") + "{}", 400, "invalid_request"},
		"bad channel id":   {good, `{"channelId":"general","text":"x"}`, 400, "invalid_request"},
		"empty text":       {good, post(""), 400, "invalid_request"},
		"blank text":       {good, post(" \n\t "), 400, "invalid_request"},
		"nul in text":      {good, post("a\x00b"), 400, "invalid_request"},
		"text too long":    {good, post(long), 400, "invalid_request"},
		"unknown channel":  {good, `{"channelId":"11111111-2222-4333-8444-555555555555","text":"x"}`, 404, "channel_not_found"},
	} {
		rec := h.do("POST", "/messages", c.tok, c.body)
		if rec.Code != c.code || errorCode(t, rec) != c.err {
			t.Errorf("%s: %d %s", name, rec.Code, rec.Body)
		}
		if c.code == 401 && rec.Header().Get("WWW-Authenticate") != "Bearer" {
			t.Errorf("%s: no WWW-Authenticate", name)
		}
	}
	if rec := h.do("POST", "/messages", good, post(strings.Repeat("é", 4000))); rec.Code != http.StatusCreated {
		t.Errorf("4000 characters: %d", rec.Code)
	}
	if len(h.pub.got) != 1 {
		t.Errorf("refused posts were published: %d", len(h.pub.got))
	}
}

func TestPostWhenWorkspaceIsDown(t *testing.T) {
	h := newHarness(t)
	h.channels.err = errors.New("workspace: unreachable")
	rec := h.do("POST", "/messages", good, post("x"))
	if rec.Code != http.StatusServiceUnavailable || errorCode(t, rec) != "unavailable" {
		t.Fatalf("post = %d %s", rec.Code, rec.Body)
	}
}

func TestHistoryPagingAndRefusals(t *testing.T) {
	h := newHarness(t)
	var made []store.Message
	for i := range 3 {
		var m store.Message
		_ = json.Unmarshal(h.do("POST", "/messages", good, post(fmt.Sprint("m", i))).Body.Bytes(), &m)
		made = append(made, m)
	}
	list := func(query string) (int, []string) {
		rec := h.do("GET", "/channels/"+channel+"/messages"+query, good, "")
		var body struct{ Messages []store.Message }
		_ = json.Unmarshal(rec.Body.Bytes(), &body)
		var texts []string
		for _, m := range body.Messages {
			texts = append(texts, m.Text)
		}
		return rec.Code, texts
	}
	if code, got := list("?limit=2"); code != 200 || fmt.Sprint(got) != "[m2 m1]" {
		t.Errorf("limit=2: %d %v", code, got)
	}
	if code, got := list("?before=" + made[1].CreatedAt.Format(time.RFC3339Nano)); code != 200 || fmt.Sprint(got) != "[m0]" {
		t.Errorf("before m1: %d %v", code, got)
	}
	rec := h.do("GET", "/channels/11111111-2222-4333-8444-555555555555/messages", good, "")
	if rec.Code != 200 || strings.TrimSpace(rec.Body.String()) != `{"messages":[]}` {
		t.Errorf("empty channel: %d %s", rec.Code, rec.Body)
	}
	for _, q := range []string{"?limit=0", "?limit=101", "?limit=x", "?before=yesterday"} {
		if code, _ := list(q); code != 400 {
			t.Errorf("%s: %d", q, code)
		}
	}
	if rec := h.do("GET", "/channels/general/messages", good, ""); rec.Code != 400 {
		t.Errorf("non-uuid channel: %d", rec.Code)
	}
	if rec := h.do("GET", "/channels/"+channel+"/messages", "", ""); rec.Code != 401 {
		t.Errorf("no token: %d", rec.Code)
	}
}

func TestSearchIsInternalAndNeedsAToken(t *testing.T) {
	h := newHarness(t)
	h.do("POST", "/messages", good, post("Launch plan ready"))
	h.do("POST", "/messages", good, post("lunch at noon"))
	fromSearch := func(r *http.Request) { internal(r, x509.ExtKeyUsageClientAuth, "search") }
	for name, c := range map[string]struct {
		opt  func(*http.Request)
		tok  string
		code int
	}{
		"no client cert":    {func(*http.Request) {}, good, 403},
		"other client":      {func(r *http.Request) { internal(r, x509.ExtKeyUsageClientAuth, "workspace") }, good, 403},
		"server-only cert":  {func(r *http.Request) { internal(r, x509.ExtKeyUsageServerAuth, "search") }, good, 403},
		"search, no token":  {fromSearch, "", 401},
		"search with token": {fromSearch, good, 200},
	} {
		rec := h.do("GET", "/messages/search?q=launch", c.tok, "", c.opt)
		if rec.Code != c.code {
			t.Errorf("%s: %d %s", name, rec.Code, rec.Body)
		}
	}
	rec := h.do("GET", "/messages/search?q=LAUNCH+plan&limit=5", good, "", fromSearch)
	var body struct{ Results []store.Message }
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil || len(body.Results) != 1 || body.Results[0].Text != "Launch plan ready" {
		t.Fatalf("results %s", rec.Body)
	}
	for _, q := range []string{"", "?q=", "?q=+++", "?q=" + strings.Repeat("a", 201), "?q=x&limit=101"} {
		if rec := h.do("GET", "/messages/search"+q, good, "", fromSearch); rec.Code != 400 {
			t.Errorf("%q: %d", q, rec.Code)
		}
	}
}

// TestNoSecretsOrContentInLogsOrSpans checks the rule that tokens, message text and search queries
// never reach a log line or a span.
func TestNoSecretsOrContentInLogsOrSpans(t *testing.T) {
	h := newHarness(t)
	text, query := "zebra-secret-plans", "zebra"
	fromSearch := func(r *http.Request) { internal(r, x509.ExtKeyUsageClientAuth, "search") }
	h.do("POST", "/messages", good, post(text))
	h.do("GET", "/channels/"+channel+"/messages", good, "")
	h.do("GET", "/messages/search?q="+query, good, "", fromSearch)
	h.do("POST", "/messages", "not-a-token", post(text))
	var spans strings.Builder
	for _, s := range h.spans.GetSpans() {
		fmt.Fprintf(&spans, "%s %v\n", s.Name, s.Attributes)
	}
	for where, out := range map[string]string{"logs": h.logs.String(), "spans": spans.String()} {
		for _, leak := range []string{text, query, good, "not-a-token", "eyJ"} {
			if strings.Contains(out, leak) {
				t.Errorf("%s carry %q:\n%s", where, leak, out)
			}
		}
	}
	if !strings.Contains(spans.String(), "auth_outcome") {
		t.Error("spans do not record auth_outcome")
	}
}
