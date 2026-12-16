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
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"

	"github.com/thequantaspace/nexus/services/search/internal/jwt"
	"github.com/thequantaspace/nexus/services/search/internal/server"
	"github.com/thequantaspace/nexus/services/search/internal/telemetry"
)

const secret = "unit-test-jwt-secret-for-search-only"

var now = time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)

type fakeMessages struct {
	query, token string
	limit        int
	err          error
}

func (f *fakeMessages) Search(_ context.Context, query string, limit int, token string) ([]map[string]any, error) {
	f.query, f.limit, f.token = query, limit, token
	if f.err != nil {
		return nil, f.err
	}
	return []map[string]any{{"id": "m1", "text": "launch plan"}}, nil
}

func setupSearch(t *testing.T) (http.Handler, *fakeMessages, *bytes.Buffer, *tracetest.InMemoryExporter) {
	t.Helper()
	exp := tracetest.NewInMemoryExporter()
	tel := telemetry.New("t1", "search", sdktrace.WithSyncer(exp))
	s := server.New("search", server.Routes, tel)
	msgs, logs := &fakeMessages{}, &bytes.Buffer{}
	s.MountSearch(&server.Search{Messages: msgs, Verifier: jwt.NewVerifier(secret, "t1"),
		Now: func() time.Time { return now }, Log: slog.New(slog.NewJSONHandler(logs, nil))})
	return s.ServiceHandler(), msgs, logs, exp
}

var good = jwt.Sign([]byte(secret), jwt.Claims{Iss: "nexus-auth", Aud: "nexus", Sub: "6f1c2b0e-8a4d-4c3e-9b7a-2d5e1f0a9c41",
	Tenant: "t1", Role: "member", Iat: now.Add(-time.Minute).Unix(), Exp: now.Add(time.Hour).Unix()})

func get(h http.Handler, path, tok string) *httptest.ResponseRecorder {
	req := httptest.NewRequest("GET", path, nil)
	if tok != "" {
		req.Header.Set("Authorization", "Bearer "+tok)
	}
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	return rec
}

func TestSearchForwardsToMessaging(t *testing.T) {
	h, msgs, _, _ := setupSearch(t)
	rec := get(h, "/search?q=launch+plan", good)
	if rec.Code != 200 || rec.Header().Get(server.ServiceHeader) != "search" {
		t.Fatalf("search = %d %s", rec.Code, rec.Body)
	}
	var body struct {
		Query   string
		Results []map[string]any
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil || body.Query != "launch plan" || len(body.Results) != 1 {
		t.Fatalf("body %s", rec.Body)
	}
	if msgs.query != "launch plan" || msgs.limit != 20 || msgs.token != good {
		t.Fatalf("forwarded %q %d token-forwarded=%v", msgs.query, msgs.limit, msgs.token == good)
	}
	get(h, "/search?q=x&limit=100", good)
	if msgs.limit != 100 {
		t.Fatalf("limit %d", msgs.limit)
	}
}

func TestSearchRefusals(t *testing.T) {
	h, _, _, _ := setupSearch(t)
	for path, code := range map[string]int{
		"/search":                               400,
		"/search?q=":                            400,
		"/search?q=+%09+":                       400,
		"/search?q=" + strings.Repeat("a", 201): 400,
		"/search?q=x&limit=0":                   400,
		"/search?q=x&limit=101":                 400,
		"/search?q=" + strings.Repeat("a", 200): 200,
	} {
		if rec := get(h, path, good); rec.Code != code {
			t.Errorf("%s: %d", path[:min(len(path), 30)], rec.Code)
		}
	}
	for _, tok := range []string{"", "not-a-token"} {
		rec := get(h, "/search?q=x", tok)
		if rec.Code != 401 || rec.Header().Get("WWW-Authenticate") != "Bearer" {
			t.Errorf("token %q: %d", tok, rec.Code)
		}
	}
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest("POST", "/index", nil))
	if rec.Code != 404 || rec.Header().Get(server.ServiceHeader) != "search" {
		t.Errorf("POST /index = %d, want the mux's 404", rec.Code)
	}
}

func TestSearchWhenMessagingIsDown(t *testing.T) {
	h, msgs, _, _ := setupSearch(t)
	msgs.err = errors.New("messaging: unreachable")
	rec := get(h, "/search?q=x", good)
	if rec.Code != 503 || !strings.Contains(rec.Body.String(), `"unavailable"`) {
		t.Fatalf("search = %d %s", rec.Code, rec.Body)
	}
}

func TestNoTokenOrQueryInLogsOrSpans(t *testing.T) {
	h, msgs, logs, exp := setupSearch(t)
	get(h, "/search?q=zebra", good)
	get(h, "/search?q=zebra", "not-a-token")
	msgs.err = errors.New("messaging: status 503")
	get(h, "/search?q=zebra", good)
	var spans strings.Builder
	for _, s := range exp.GetSpans() {
		fmt.Fprintf(&spans, "%s %v\n", s.Name, s.Attributes)
	}
	for where, out := range map[string]string{"logs": logs.String(), "spans": spans.String()} {
		for _, leak := range []string{"zebra", "not-a-token", "eyJ"} {
			if strings.Contains(out, leak) {
				t.Errorf("%s carry %q:\n%s", where, leak, out)
			}
		}
	}
}
