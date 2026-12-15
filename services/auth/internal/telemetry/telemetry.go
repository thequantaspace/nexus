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

// Package telemetry holds the metric registry and the tracer provider.
package telemetry

import (
	"github.com/prometheus/client_golang/prometheus"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/trace"
)

// Telemetry bundles the two metric families and the tracer for one service.
type Telemetry struct {
	Tenant   string
	Registry *prometheus.Registry
	Requests *prometheus.CounterVec
	Duration *prometheus.HistogramVec
	Tracer   trace.Tracer
	Provider *sdktrace.TracerProvider
}

// New builds a registry with exactly two families, so every series carries tenant.
// Span processors come in through opts, which keeps the exporter out of this package.
func New(tenant, service string, opts ...sdktrace.TracerProviderOption) *Telemetry {
	reg := prometheus.NewRegistry()
	labels := prometheus.Labels{"tenant": tenant}
	requests := prometheus.NewCounterVec(prometheus.CounterOpts{
		Name:        "http_requests_total",
		Help:        "HTTP requests served on the service port.",
		ConstLabels: labels,
	}, []string{"method", "route", "code"})
	duration := prometheus.NewHistogramVec(prometheus.HistogramOpts{
		Name:        "http_request_duration_seconds",
		Help:        "HTTP request latency on the service port.",
		ConstLabels: labels,
		Buckets:     []float64{0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5},
	}, []string{"method", "route"})
	reg.MustRegister(requests, duration)

	res := resource.NewSchemaless(
		attribute.String("service.name", service),
		attribute.String("tenant", tenant),
	)
	tp := sdktrace.NewTracerProvider(append(opts, sdktrace.WithResource(res))...)
	return &Telemetry{
		Tenant: tenant, Registry: reg, Requests: requests, Duration: duration,
		Tracer: tp.Tracer(service), Provider: tp,
	}
}
