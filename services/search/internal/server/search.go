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
	"log/slog"
	"net/http"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/trace"

	"github.com/thequantaspace/nexus/services/search/internal/jwt"
)

const (
	maxQueryBytes  = 200
	defaultResults = 20
	maxResults     = 100
)

// Messages runs a full-text query in messaging, as the caller (token). Results are messages exactly
// as messaging returns them; search passes them through.
type Messages interface {
	Search(ctx context.Context, query string, limit int, token string) ([]map[string]any, error)
}

// Search serves GET /search (docs/search.md).
type Search struct {
	Messages Messages
	Verifier *jwt.Verifier
	Now      func() time.Time
	Log      *slog.Logger
}

// MountSearch implements every search route.
func (s *Server) MountSearch(a *Search) {
	s.Handle(Route{"GET", "/search"}, a.search)
}

func (a *Search) search(w http.ResponseWriter, r *http.Request) {
	const route = "/search"
	if _, ok := Authenticate(w, r, a.Verifier, a.Now()); !ok {
		return
	}
	q := r.URL.Query()
	query := q.Get("q")
	limit, ok := defaultResults, true
	if v := q.Get("limit"); v != "" {
		var err error
		limit, err = strconv.Atoi(v)
		ok = err == nil && limit >= 1 && limit <= maxResults
	}
	if !ok || strings.TrimSpace(query) == "" || len(query) > maxQueryBytes || !utf8.ValidString(query) {
		a.fail(w, r, route, http.StatusBadRequest, "invalid_request")
		return
	}
	results, err := a.Messages.Search(r.Context(), query, limit, bearer(r))
	if err != nil {
		a.Log.Error("messaging", "route", route, "error", err.Error())
		a.fail(w, r, route, http.StatusServiceUnavailable, "unavailable")
		return
	}
	a.outcome(r, route, "searched")
	writeJSON(w, http.StatusOK, map[string]any{"query": query, "results": results})
}

// outcome records the result code on the request span and in the one log line per request.
// Neither ever carries the token or the query.
func (a *Search) outcome(r *http.Request, route, code string) {
	trace.SpanFromContext(r.Context()).SetAttributes(attribute.String("outcome", code))
	a.Log.Info("request", "route", route, "outcome", code)
}

func (a *Search) fail(w http.ResponseWriter, r *http.Request, route string, status int, code string) {
	a.outcome(r, route, code)
	writeJSON(w, status, map[string]string{"error": code})
}
