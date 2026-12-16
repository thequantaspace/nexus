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
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"

	"github.com/thequantaspace/nexus/services/messaging/internal/server"
	"github.com/thequantaspace/nexus/services/messaging/internal/telemetry"
)

const svcName = "messaging"

func setup(t *testing.T) (*server.Server, *telemetry.Telemetry, *tracetest.InMemoryExporter) {
	t.Helper()
	exp := tracetest.NewInMemoryExporter()
	tel := telemetry.New("t1", svcName, sdktrace.WithSyncer(exp))
	s := server.New(svcName, server.Routes, tel)
	for _, r := range server.Routes {
		s.Handle(r, func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusTeapot) })
	}
	return s, tel, exp
}

func do(h http.Handler, method, path string) *httptest.ResponseRecorder {
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(method, path, nil))
	return rec
}

func TestHealthz(t *testing.T) {
	s, _, _ := setup(t)
	if c := do(s.AdminHandler(), "GET", "/healthz").Code; c != 200 {
		t.Fatalf("healthz = %d", c)
	}
}

func TestReadyzLifecycle(t *testing.T) {
	s, _, _ := setup(t)
	h := s.AdminHandler()
	if c := do(h, "GET", "/readyz").Code; c != 503 {
		t.Fatalf("before ready = %d", c)
	}
	s.SetReady(true)
	if c := do(h, "GET", "/readyz").Code; c != 200 {
		t.Fatalf("ready = %d", c)
	}
	s.SetReady(false)
	if c := do(h, "GET", "/readyz").Code; c != 503 {
		t.Fatalf("after shutdown = %d", c)
	}
}

func TestMetricsCarryTenant(t *testing.T) {
	s, _, _ := setup(t)
	do(s.AdminHandler(), "GET", "/healthz")
	r := server.Routes[0]
	do(s.ServiceHandler(), r.Method, r.Path)
	do(s.ServiceHandler(), "GET", "/nope")

	body, _ := io.ReadAll(do(s.AdminHandler(), "GET", "/metrics").Body)
	text := string(body)
	want := `http_requests_total{code="418",method="` + r.Method + `",route="` + r.Path + `",tenant="t1"} 1`
	if !strings.Contains(text, want) {
		t.Fatalf("missing %s in:\n%s", want, text)
	}
	if !strings.Contains(text, `route="unmatched"`) {
		t.Fatalf("404 not counted as unmatched:\n%s", text)
	}
	if strings.Contains(text, `route="/healthz"`) && !strings.Contains(text, `code="200"`) {
		t.Fatal("unexpected admin instrumentation")
	}
	for _, line := range strings.Split(text, "\n") {
		if line != "" && !strings.HasPrefix(line, "#") && !strings.Contains(line, `tenant="t1"`) {
			t.Errorf("sample without tenant: %s", line)
		}
	}
}

func TestAdminPortNotInstrumented(t *testing.T) {
	s, _, _ := setup(t)
	do(s.AdminHandler(), "GET", "/healthz")
	body, _ := io.ReadAll(do(s.AdminHandler(), "GET", "/metrics").Body)
	if strings.Contains(string(body), "http_requests_total{") {
		t.Fatalf("admin request was counted:\n%s", body)
	}
}

func TestOneSpanPerRequest(t *testing.T) {
	s, tel, exp := setup(t)
	r := server.Routes[0]
	req := httptest.NewRequest(r.Method, r.Path, nil)
	req.Header.Set("traceparent", "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01")
	s.ServiceHandler().ServeHTTP(httptest.NewRecorder(), req)
	_ = tel.Provider.ForceFlush(req.Context())

	spans := exp.GetSpans()
	if len(spans) != 1 {
		t.Fatalf("got %d spans", len(spans))
	}
	sp := spans[0]
	if sp.Name != r.Method+" "+r.Path {
		t.Errorf("span name %q", sp.Name)
	}
	if sp.SpanContext.TraceID().String() != "0af7651916cd43dd8448eb211c80319c" {
		t.Errorf("traceparent not extracted: %s", sp.SpanContext.TraceID())
	}
	res := map[string]string{}
	for _, kv := range sp.Resource.Attributes() {
		res[string(kv.Key)] = kv.Value.String()
	}
	if res["tenant"] != "t1" || res["service.name"] != svcName {
		t.Errorf("resource = %v", res)
	}
	attrs := map[string]string{}
	for _, kv := range sp.Attributes {
		attrs[string(kv.Key)] = kv.Value.String()
	}
	if attrs["http.route"] != r.Path || attrs["http.response.status_code"] != "418" || attrs["http.request.method"] != r.Method {
		t.Errorf("attributes = %v", attrs)
	}
}

func TestEveryServiceResponseNamesTheService(t *testing.T) {
	s, _, _ := setup(t)
	h := s.ServiceHandler()
	for _, c := range []struct{ method, path string }{
		{server.Routes[0].Method, server.Routes[0].Path},
		{"DELETE", server.Routes[0].Path}, // the mux's 405
		{"GET", "/nope"},                  // the mux's 404
		{"GET", "/healthz"},
		{"GET", "/readyz"},
	} {
		rec := do(h, c.method, c.path)
		if got := rec.Header().Get(server.ServiceHeader); got != svcName {
			t.Errorf("%s %s (%d): %s = %q", c.method, c.path, rec.Code, server.ServiceHeader, got)
		}
	}
	if got := do(s.AdminHandler(), "GET", "/healthz").Header().Get(server.ServiceHeader); got != "" {
		t.Errorf("admin port sets %s", server.ServiceHeader)
	}
}

func TestRouteWithoutHandlerPanics(t *testing.T) {
	tel := telemetry.New("t1", svcName)
	s := server.New(svcName, server.Routes, tel)
	defer func() {
		if recover() == nil {
			t.Fatal("ServiceHandler accepted a route without a handler")
		}
	}()
	s.ServiceHandler()
}

func TestWrongMethodIsLabelledWithTheTemplate(t *testing.T) {
	s, _, _ := setup(t)
	r := server.Routes[0]
	wrong := "DELETE"
	if rec := do(s.ServiceHandler(), wrong, r.Path); rec.Code != http.StatusMethodNotAllowed {
		t.Fatalf("wrong method got %d, want 405", rec.Code)
	}
	body, _ := io.ReadAll(do(s.AdminHandler(), "GET", "/metrics").Body)
	want := `http_requests_total{code="405",method="DELETE",route="` + r.Path + `",tenant="t1"} 1`
	if !strings.Contains(string(body), want) {
		t.Fatalf("missing %s in:\n%s", want, body)
	}
}
