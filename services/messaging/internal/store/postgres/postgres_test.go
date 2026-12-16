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

package postgres_test

import (
	"context"
	"os"
	"strconv"
	"strings"
	"testing"

	"github.com/thequantaspace/nexus/services/messaging/internal/store"
	"github.com/thequantaspace/nexus/services/messaging/internal/store/postgres"
	"github.com/thequantaspace/nexus/services/messaging/internal/store/storetest"
)

// The suite needs a throwaway database. hack/store-contract-test.sh starts one and sets
// MESSAGING_TEST_PG_HOST, MESSAGING_TEST_PG_PORT, MESSAGING_TEST_PG_DATABASE, MESSAGING_TEST_PG_USER and MESSAGING_TEST_PG_PASSWORD.
// MESSAGING_TEST_PG_REQUIRED=1 turns a missing database into a failure instead of a skip.
func options(t *testing.T) postgres.Options {
	t.Helper()
	host := os.Getenv("MESSAGING_TEST_PG_HOST")
	if host == "" {
		if os.Getenv("MESSAGING_TEST_PG_REQUIRED") == "1" {
			t.Fatal("MESSAGING_TEST_PG_HOST is not set and MESSAGING_TEST_PG_REQUIRED=1")
		}
		t.Skip("no test database: run hack/store-contract-test.sh")
	}
	port, err := strconv.Atoi(os.Getenv("MESSAGING_TEST_PG_PORT"))
	if err != nil {
		t.Fatalf("MESSAGING_TEST_PG_PORT: %v", err)
	}
	return postgres.Options{
		Host: host, Port: port, Database: os.Getenv("MESSAGING_TEST_PG_DATABASE"),
		User: os.Getenv("MESSAGING_TEST_PG_USER"), Password: os.Getenv("MESSAGING_TEST_PG_PASSWORD"), SSLMode: "disable",
	}
}

func TestContract(t *testing.T) {
	o := options(t)
	ctx := context.Background()
	s, err := postgres.Open(ctx, o)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(s.Close)
	storetest.Run(t, func(*testing.T) store.MessageStore { return s })
}

// Two replicas starting at once both run the migrations; the advisory lock serialises them.
func TestConcurrentOpenMigratesOnce(t *testing.T) {
	o := options(t)
	ctx := context.Background()
	errs := make(chan error, 3)
	for range 3 {
		go func() {
			s, err := postgres.Open(ctx, o)
			if err == nil {
				err = s.Ping(ctx)
				s.Close()
			}
			errs <- err
		}()
	}
	for range 3 {
		if err := <-errs; err != nil {
			t.Fatal(err)
		}
	}
}

func TestErrorsCarryNoValues(t *testing.T) {
	o := options(t)
	o.Password = "not-the-password-" + strconv.Itoa(os.Getpid())
	_, err := postgres.Open(context.Background(), o)
	if err == nil {
		t.Fatal("open with a wrong password succeeded")
	}
	for _, v := range []string{o.Password, o.User} {
		if v != "" && strings.Contains(err.Error(), v) {
			t.Fatalf("error %q leaks %q", err, v)
		}
	}
}
