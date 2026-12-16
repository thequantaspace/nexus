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

package accounts_test

import (
	"context"
	"errors"
	"regexp"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/thequantaspace/nexus/services/auth/internal/accounts"
	"github.com/thequantaspace/nexus/services/auth/internal/store"
	"github.com/thequantaspace/nexus/services/auth/internal/store/memory"
	"golang.org/x/crypto/bcrypt"
)

func TestPasswordPolicy(t *testing.T) {
	for p, want := range map[string]bool{
		strings.Repeat("a", 11):              false,
		strings.Repeat("a", 12):              true,
		strings.Repeat("a", 72):              true,
		strings.Repeat("a", 73):              false,
		strings.Repeat(" ", 12):              false,
		" \t\n" + strings.Repeat(" ", 10):    false,
		"\xff\xfe" + strings.Repeat("a", 12): false,
		"pässwörd-1234":                      true,
	} {
		if got := accounts.PasswordAcceptable(p); got != want {
			t.Errorf("%q: %v, want %v", p, got, want)
		}
	}
}

// 1,000 tokens: all URL-safe, 43 characters, and all different.
func TestTokensAreRandomAndURLSafe(t *testing.T) {
	s := &accounts.Service{Store: memory.New(), TokenTTL: time.Hour, BcryptCost: 4, Now: time.Now, Hashing: accounts.NewHashing()}
	shape := regexp.MustCompile(`^[A-Za-z0-9_-]{43}$`)
	seen := map[string]bool{}
	for i := range 1000 {
		u := store.NewUser{Email: "a" + strings.Repeat("x", i%7) + time.Now().Format("150405.000000000") + "@example.com", FirstName: "J", LastName: "D", Role: "workspace-admin"}
		p, err := s.Provision(context.Background(), u, "key-"+u.Email, false)
		if err != nil || p.Token == nil {
			t.Fatalf("provision %d: %v", i, err)
		}
		if !shape.MatchString(p.Token.Value) || seen[p.Token.Value] {
			t.Fatalf("token %d has a bad shape or repeats", i)
		}
		seen[p.Token.Value] = true
	}
}

// A hash that panics still gives its slot back.
func TestPanickingHashReleasesTheSlot(t *testing.T) {
	s := &accounts.Service{Store: memory.New(), TokenTTL: time.Hour, BcryptCost: 4, Now: time.Now, Hashing: accounts.NewHashing(),
		Hash: func([]byte, int) ([]byte, error) { panic("hash exploded") }}
	u := store.NewUser{Email: "panic@example.com", FirstName: "J", LastName: "D", Role: "workspace-admin"}
	p, err := s.Provision(context.Background(), u, "key-panic", false)
	if err != nil {
		t.Fatal(err)
	}
	for range accounts.MaxConcurrentHashes + 1 {
		func() {
			defer func() {
				if recover() == nil {
					t.Fatal("the hash did not panic")
				}
			}()
			_ = s.CompleteSetup(context.Background(), p.Token.Value, "correct horse battery staple")
		}()
		if len(s.Hashing) != 0 {
			t.Fatalf("a panicking hash leaked its slot: %d held", len(s.Hashing))
		}
	}
	s.Hash = nil
	if err := s.CompleteSetup(context.Background(), p.Token.Value, "correct horse battery staple"); err != nil {
		t.Fatalf("setup after the panics: %v", err)
	}
}

// The dummy hash for unknown emails is made once at startup, so a login never pays for it.
func TestDummyHashIsPreparedAtStartup(t *testing.T) {
	var hashes atomic.Int32
	s := &accounts.Service{Store: memory.New(), TokenTTL: time.Hour, BcryptCost: 4, Now: time.Now, Hashing: accounts.NewHashing(),
		Hash: func(p []byte, cost int) ([]byte, error) { hashes.Add(1); return bcrypt.GenerateFromPassword(p, cost) }}
	s.PrepareDummyHash()
	if got := hashes.Load(); got != 1 {
		t.Fatalf("PrepareDummyHash made %d hashes, want 1", got)
	}
	for range 2 {
		if _, err := s.Login(context.Background(), "nobody@example.com", "correct horse battery staple"); !errors.Is(err, accounts.ErrInvalidCredentials) {
			t.Fatalf("login for an unknown email: %v, want ErrInvalidCredentials", err)
		}
	}
	if got := hashes.Load(); got != 1 {
		t.Fatalf("logins made %d more hashes, want 0", got-1)
	}
}
