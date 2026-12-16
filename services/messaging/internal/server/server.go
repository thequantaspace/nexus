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

// Package server wires the routes, the middleware and the two listeners' handlers.
package server

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"time"

	"github.com/prometheus/client_golang/prometheus/promhttp"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"

	"github.com/thequantaspace/nexus/services/messaging/internal/telemetry"
)

// Route is one documented endpoint, registered with its exact method and path template.
type Route struct{ Method, Path string }

// readinessTimeout bounds the dependency check behind /readyz, such as the database ping.
const readinessTimeout = time.Second

// Server owns the readiness flag and builds the two handlers.
type Server struct {
	service  string
	routes   []Route
	tel      *telemetry.Telemetry
	ready    atomic.Bool
	check    func(context.Context) error
	handlers map[Route]http.HandlerFunc
}

// New returns a Server that is not ready until SetReady(true). Every route needs a handler (Handle)
// before ServiceHandler is called.
func New(service string, routes []Route, tel *telemetry.Telemetry) *Server {
	return &Server{service: service, routes: routes, tel: tel, handlers: map[Route]http.HandlerFunc{}}
}

// SetReady flips readiness. Main sets it once listeners and TLS are up, and clears it on SIGTERM.
func (s *Server) SetReady(v bool) { s.ready.Store(v) }

// SetReadinessCheck adds a dependency check to /readyz. Call it before serving.
func (s *Server) SetReadinessCheck(check func(context.Context) error) { s.check = check }

// Handle implements one of the routes. Call it before ServiceHandler.
func (s *Server) Handle(r Route, h http.HandlerFunc) { s.handlers[r] = h }

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

func (s *Server) health(w http.ResponseWriter, _ *http.Request) {
	writeJSON(w, http.StatusOK, map[string]string{"status": "ok"})
}

func (s *Server) readiness(w http.ResponseWriter, r *http.Request) {
	if !s.ready.Load() {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{"status": "not ready"})
		return
	}
	if s.check != nil {
		ctx, cancel := context.WithTimeout(r.Context(), readinessTimeout)
		defer cancel()
		if err := s.check(ctx); err != nil {
			writeJSON(w, http.StatusServiceUnavailable, map[string]string{"status": "not ready"})
			return
		}
	}
	writeJSON(w, http.StatusOK, map[string]string{"status": "ready"})
}

// ServiceHandler is the mTLS port: the doc routes plus health and readiness, instrumented. It
// panics when a doc route has no handler, so a missing endpoint fails at startup, not per request.
func (s *Server) ServiceHandler() http.Handler {
	mux := http.NewServeMux()
	// paths holds each template once, without a method, so a 405 can still name its route.
	paths := http.NewServeMux()
	seen := map[string]bool{}
	register := func(method, path string, h http.HandlerFunc) {
		mux.HandleFunc(method+" "+path, h)
		if !seen[path] {
			seen[path] = true
			paths.HandleFunc(path, func(http.ResponseWriter, *http.Request) {})
		}
	}
	register("GET", "/healthz", s.health)
	register("GET", "/readyz", s.readiness)
	for _, r := range s.routes {
		h, ok := s.handlers[r]
		if !ok {
			panic("server: no handler for " + r.Method + " " + r.Path)
		}
		register(r.Method, r.Path, h)
	}
	return s.instrument(mux, paths)
}

// AdminHandler is the plain port: health, readiness and metrics only, not instrumented.
func (s *Server) AdminHandler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", s.health)
	mux.HandleFunc("GET /readyz", s.readiness)
	mux.Handle("GET /metrics", promhttp.HandlerFor(s.tel.Registry, promhttp.HandlerOpts{}))
	return mux
}

type statusRecorder struct {
	http.ResponseWriter
	code int
}

func (r *statusRecorder) WriteHeader(code int) {
	r.code = code
	r.ResponseWriter.WriteHeader(code)
}

func (s *Server) instrument(next http.Handler, paths *http.ServeMux) http.Handler {
	prop := propagation.TraceContext{}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		w.Header().Set(ServiceHeader, s.service)
		ctx := prop.Extract(r.Context(), propagation.HeaderCarrier(r.Header))
		ctx, span := s.tel.Tracer.Start(ctx, r.Method, trace.WithSpanKind(trace.SpanKindServer))
		defer span.End()

		rec := &statusRecorder{ResponseWriter: w, code: http.StatusOK}
		// We keep the request we hand to the mux: ServeMux sets Pattern on it, not on our copy.
		req := r.WithContext(ctx)
		next.ServeHTTP(rec, req)
		route := routeLabel(req.Pattern, rec.code, r, paths)
		code := strconv.Itoa(rec.code)
		s.tel.Requests.WithLabelValues(r.Method, route, code).Inc()
		s.tel.Duration.WithLabelValues(r.Method, route).Observe(time.Since(start).Seconds())

		span.SetName(r.Method + " " + route)
		attrs := []attribute.KeyValue{
			attribute.String("tenant", s.tel.Tenant),
			attribute.String("http.request.method", r.Method),
			attribute.String("http.route", route),
			attribute.Int("http.response.status_code", rec.code),
		}
		if san := clientSAN(r); san != "" {
			attrs = append(attrs, attribute.String("tls.client.san", san))
		}
		span.SetAttributes(attrs...)
		if rec.code >= 500 {
			span.SetStatus(codes.Error, "")
		}
	})
}

// routeLabel is the matched path template. ServeMux leaves Pattern empty for a 405, so we
// look the path up without a method. A path that matches nothing is "unmatched".
func routeLabel(pattern string, code int, r *http.Request, paths *http.ServeMux) string {
	if _, path, ok := strings.Cut(pattern, " "); ok {
		return path
	}
	if code == http.StatusMethodNotAllowed {
		if _, p := paths.Handler(r); p != "" {
			return p
		}
	}
	return "unmatched"
}

func clientSAN(r *http.Request) string {
	if r.TLS == nil || len(r.TLS.PeerCertificates) == 0 {
		return ""
	}
	c := r.TLS.PeerCertificates[0]
	switch {
	case len(c.DNSNames) > 0:
		return c.DNSNames[0]
	case len(c.URIs) > 0:
		return c.URIs[0].String()
	case len(c.EmailAddresses) > 0:
		return c.EmailAddresses[0]
	case len(c.IPAddresses) > 0:
		return c.IPAddresses[0].String()
	}
	return ""
}

// LoadTLS builds the mTLS server config: TLS 1.3 only, client certificate required and
// verified against ca.crt. Files are read once.
func LoadTLS(dir string) (*tls.Config, error) {
	cert, err := tls.LoadX509KeyPair(filepath.Join(dir, "tls.crt"), filepath.Join(dir, "tls.key"))
	if err != nil {
		return nil, fmt.Errorf("load server certificate: %w", err)
	}
	caPEM, err := os.ReadFile(filepath.Join(dir, "ca.crt"))
	if err != nil {
		return nil, fmt.Errorf("read ca.crt: %w", err)
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(caPEM) {
		return nil, fmt.Errorf("ca.crt holds no certificate")
	}
	return &tls.Config{
		MinVersion:   tls.VersionTLS13,
		Certificates: []tls.Certificate{cert},
		ClientAuth:   tls.RequireAndVerifyClientCert,
		ClientCAs:    pool,
	}, nil
}

// LoadClientTLS builds the mTLS client config for calls to other services: TLS 1.3 only, our own
// certificate as the client certificate, and only ca.crt trusted. Files are read once.
func LoadClientTLS(dir string) (*tls.Config, error) {
	cert, err := tls.LoadX509KeyPair(filepath.Join(dir, "tls.crt"), filepath.Join(dir, "tls.key"))
	if err != nil {
		return nil, fmt.Errorf("load client certificate: %w", err)
	}
	caPEM, err := os.ReadFile(filepath.Join(dir, "ca.crt"))
	if err != nil {
		return nil, fmt.Errorf("read ca.crt: %w", err)
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(caPEM) {
		return nil, fmt.Errorf("ca.crt holds no certificate")
	}
	return &tls.Config{MinVersion: tls.VersionTLS13, Certificates: []tls.Certificate{cert}, RootCAs: pool}, nil
}
