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

// Command auth is the Nexus auth service: the admin bootstrap (POST /users, GET /users/status,
// GET and POST /setup), sign-in (POST /login, which issues the HS256 session token) and
// GET /validate.
package main

import (
	"context"
	"errors"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"syscall"
	"time"

	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"

	"github.com/thequantaspace/nexus/services/auth/internal/accounts"
	"github.com/thequantaspace/nexus/services/auth/internal/config"
	"github.com/thequantaspace/nexus/services/auth/internal/jwt"
	"github.com/thequantaspace/nexus/services/auth/internal/server"
	"github.com/thequantaspace/nexus/services/auth/internal/store"
	"github.com/thequantaspace/nexus/services/auth/internal/store/memory"
	"github.com/thequantaspace/nexus/services/auth/internal/store/postgres"
	"github.com/thequantaspace/nexus/services/auth/internal/telemetry"
)

const (
	storeOpenTimeout = 30 * time.Second
	drainDelay       = 5 * time.Second
	shutdownGrace    = 10 * time.Second
	flushGrace       = 3 * time.Second
)

func main() {
	log := slog.New(slog.NewJSONHandler(os.Stdout, nil))
	if err := run(log); err != nil {
		log.Error("fatal", "error", err.Error())
		os.Exit(1)
	}
}

func run(log *slog.Logger) error {
	cfg, err := config.Parse(os.LookupEnv)
	if err != nil {
		return err
	}
	log.Info("config", "config", cfg.LogFields())

	exp, err := otlptracehttp.New(context.Background(), otlptracehttp.WithEndpointURL(cfg.OTLPEndpoint+"/v1/traces"))
	if err != nil {
		return err
	}
	tel := telemetry.New(cfg.Tenant, config.Service, sdktrace.WithBatcher(exp))
	tlsCfg, err := server.LoadTLS(cfg.TLSDir)
	if err != nil {
		return err
	}
	srv := server.New(config.Service, server.Routes, tel)
	users, closeStore, err := openStore(cfg, srv)
	if err != nil {
		return err
	}
	defer closeStore()
	svcAccounts := &accounts.Service{Store: users, TokenTTL: cfg.SetupTokenTTL, BcryptCost: cfg.BcryptCost, Now: time.Now,
		Hashing: accounts.NewHashing(), JWTSecret: []byte(cfg.JWTSecret), Tenant: cfg.Tenant, JWTTTL: cfg.JWTTTL}
	// Before the listeners open, so no login pays for this hash outside a Hashing slot.
	svcAccounts.PrepareDummyHash()
	srv.MountAccounts(&server.Accounts{
		Service:         svcAccounts,
		Verifier:        jwt.NewVerifier(cfg.JWTSecret, cfg.Tenant),
		InternalClients: cfg.InternalClients,
		Log:             log,
	})

	svcLn, err := net.Listen("tcp", ":"+strconv.Itoa(cfg.Port))
	if err != nil {
		return err
	}
	adminLn, err := net.Listen("tcp", ":"+strconv.Itoa(cfg.AdminPort))
	if err != nil {
		return err
	}
	svc := &http.Server{Handler: srv.ServiceHandler(), TLSConfig: tlsCfg, ReadHeaderTimeout: 10 * time.Second,
		ErrorLog: slog.NewLogLogger(log.Handler(), slog.LevelWarn)}
	admin := &http.Server{Handler: srv.AdminHandler(), ReadHeaderTimeout: 10 * time.Second}

	errc := make(chan error, 2)
	go func() { errc <- svc.ServeTLS(svcLn, "", "") }()
	go func() { errc <- admin.Serve(adminLn) }()
	log.Info("listening", "https", svcLn.Addr().String(), "admin", adminLn.Addr().String())
	srv.SetReady(true)

	sig := make(chan os.Signal, 1)
	signal.Notify(sig, syscall.SIGTERM, syscall.SIGINT)
	select {
	case err := <-errc:
		return err
	case s := <-sig:
		log.Info("shutting down", "signal", s.String())
	}

	srv.SetReady(false)
	time.Sleep(drainDelay)
	ctx, cancel := context.WithTimeout(context.Background(), shutdownGrace)
	defer cancel()
	for _, s := range []*http.Server{svc, admin} {
		if err := s.Shutdown(ctx); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Error("shutdown", "error", err.Error())
		}
	}
	flushCtx, flushCancel := context.WithTimeout(context.Background(), flushGrace)
	defer flushCancel()
	if err := tel.Provider.Shutdown(flushCtx); err != nil {
		log.Warn("flush spans", "error", err.Error())
	}
	log.Info("stopped")
	return nil
}

// openStore picks the UserStore for STORE_BACKEND. The Postgres store also gates /readyz on a ping.
func openStore(cfg config.Config, srv *server.Server) (store.UserStore, func(), error) {
	if cfg.StoreBackend == config.BackendMemory {
		return memory.New(), func() {}, nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), storeOpenTimeout)
	defer cancel()
	pg, err := postgres.Open(ctx, postgres.Options{
		Host: cfg.DB.Host, Port: cfg.DB.Port, Database: cfg.DB.Name,
		User: cfg.DB.User, Password: cfg.DB.Password, SSLMode: cfg.DB.SSLMode,
	})
	if err != nil {
		return nil, nil, err
	}
	srv.SetReadinessCheck(pg.Ping)
	return pg, pg.Close, nil
}
