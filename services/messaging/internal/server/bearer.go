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
	"errors"
	"net/http"
	"strings"
	"time"

	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/trace"

	"github.com/thequantaspace/nexus/services/messaging/internal/jwt"
)

// ServiceHeader names the service on every response of the service port: the routing proof.
const ServiceHeader = "X-Nexus-Service"

// Authenticate returns the claims of the request's bearer token. Otherwise it answers
// 401 {"error":"unauthorized"} with WWW-Authenticate: Bearer, and returns false. Either way it
// records auth_outcome on the request span; the token itself is never recorded.
func Authenticate(w http.ResponseWriter, r *http.Request, v *jwt.Verifier, now time.Time) (jwt.Claims, bool) {
	outcome, token := "ok", bearer(r)
	claims, err := v.Verify(token, now)
	switch {
	case err == nil:
	case token == "":
		outcome = "missing"
	case errors.Is(err, jwt.ErrExpired):
		outcome = "expired"
	default:
		outcome = "invalid"
	}
	trace.SpanFromContext(r.Context()).SetAttributes(attribute.String("auth_outcome", outcome))
	if err != nil {
		w.Header().Set("WWW-Authenticate", "Bearer")
		writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "unauthorized"})
		return jwt.Claims{}, false
	}
	return claims, true
}

func bearer(r *http.Request) string {
	scheme, token, ok := strings.Cut(r.Header.Get("Authorization"), " ")
	if !ok || !strings.EqualFold(scheme, "Bearer") {
		return ""
	}
	return strings.TrimSpace(token)
}
