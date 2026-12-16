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

// Package storetest is the UserStore contract suite. Every implementation runs it, so the
// memory store used in unit tests behaves like the Postgres store in production.
package storetest

import (
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/thequantaspace/nexus/services/auth/internal/store"
)

// Factory returns an empty store. The suite calls it once per subtest.
type Factory func(t *testing.T) store.UserStore

var (
	base = time.Date(2026, 12, 1, 12, 0, 0, 0, time.UTC)
	seq  atomic.Int64
)

func tok(s string, expires time.Time) store.TokenRecord {
	h := sha256.Sum256([]byte(s))
	return store.TokenRecord{Hash: h[:], ExpiresAt: expires}
}

func hash(s string) []byte { h := sha256.Sum256([]byte(s)); return h[:] }

// unique gives each subtest its own key, email and tokens, so a shared database can't leak
// state between subtests.
func unique(prefix string) string {
	return fmt.Sprintf("%s-%d-%d", prefix, time.Now().UnixNano(), seq.Add(1))
}

func admin(email string) store.NewUser {
	return store.NewUser{Email: email, FirstName: "Jane", LastName: "Doe", Role: "workspace-admin"}
}

// Run runs the contract suite against stores made by newStore.
func Run(t *testing.T, newStore Factory) {
	ctx := context.Background()
	exp := base.Add(72 * time.Hour)

	t.Run("CreateThenReplayIsIdempotent", func(t *testing.T) {
		s, key, email, t1 := newStore(t), unique("key"), unique("a")+"@example.com", unique("tok")
		u, created, err := s.CreatePendingAdmin(ctx, admin(email), key, tok(t1, exp))
		if err != nil || !created {
			t.Fatalf("create: created=%v err=%v", created, err)
		}
		if u.State != store.StatePending || u.Role != "workspace-admin" || u.Email != email || u.ID == "" {
			t.Fatalf("created user = %+v", u)
		}
		again, created, err := s.CreatePendingAdmin(ctx, admin(email), key, tok(unique("tok"), exp))
		if err != nil || created || again.ID != u.ID {
			t.Fatalf("replay: created=%v id=%q want %q err=%v", created, again.ID, u.ID, err)
		}
		// The replay left the first token in place.
		if err := s.CompleteSetup(ctx, hash(t1), []byte("pw"), base); err != nil {
			t.Fatalf("first token after replay: %v", err)
		}
	})

	t.Run("EmailIsCaseInsensitive", func(t *testing.T) {
		s, local := newStore(t), unique("b")
		if _, _, err := s.CreatePendingAdmin(ctx, admin(local+"@Example.com"), unique("key"), tok(unique("tok"), exp)); err != nil {
			t.Fatal(err)
		}
		_, _, err := s.CreatePendingAdmin(ctx, admin(local+"@example.COM"), unique("key"), tok(unique("tok"), exp))
		if !errors.Is(err, store.ErrEmailTaken) {
			t.Fatalf("err = %v, want ErrEmailTaken", err)
		}
	})

	t.Run("KeyReusedWithAnotherEmail", func(t *testing.T) {
		s, key := newStore(t), unique("key")
		if _, _, err := s.CreatePendingAdmin(ctx, admin(unique("c")+"@example.com"), key, tok(unique("tok"), exp)); err != nil {
			t.Fatal(err)
		}
		_, _, err := s.CreatePendingAdmin(ctx, admin(unique("d")+"@example.com"), key, tok(unique("tok"), exp))
		if !errors.Is(err, store.ErrKeyReused) {
			t.Fatalf("err = %v, want ErrKeyReused", err)
		}
	})

	t.Run("EmailTakenUnderAnotherKey", func(t *testing.T) {
		s, email := newStore(t), unique("e")+"@example.com"
		if _, _, err := s.CreatePendingAdmin(ctx, admin(email), unique("key"), tok(unique("tok"), exp)); err != nil {
			t.Fatal(err)
		}
		_, _, err := s.CreatePendingAdmin(ctx, admin(email), unique("key"), tok(unique("tok"), exp))
		if !errors.Is(err, store.ErrEmailTaken) {
			t.Fatalf("err = %v, want ErrEmailTaken", err)
		}
	})

	t.Run("ConcurrentCreatesWithOneKeyMakeOneUser", func(t *testing.T) {
		s, key, email := newStore(t), unique("key"), unique("f")+"@example.com"
		var wg sync.WaitGroup
		var createdCount atomic.Int32
		ids := make([]string, 8)
		errs := make([]error, 8)
		for i := range ids {
			wg.Go(func() {
				u, created, err := s.CreatePendingAdmin(ctx, admin(email), key, tok(unique("tok"), exp))
				ids[i], errs[i] = u.ID, err
				if created {
					createdCount.Add(1)
				}
			})
		}
		wg.Wait()
		for i := range ids {
			if errs[i] != nil || ids[i] != ids[0] {
				t.Fatalf("call %d: id=%q want %q err=%v", i, ids[i], ids[0], errs[i])
			}
		}
		if createdCount.Load() != 1 {
			t.Fatalf("created %d times", createdCount.Load())
		}
	})

	t.Run("ReissueInvalidatesTheOldToken", func(t *testing.T) {
		s, key, old, fresh := newStore(t), unique("key"), unique("tok"), unique("tok")
		if _, _, err := s.CreatePendingAdmin(ctx, admin(unique("g")+"@example.com"), key, tok(old, exp)); err != nil {
			t.Fatal(err)
		}
		u, err := s.ReissueToken(ctx, key, tok(fresh, exp))
		if err != nil || u.State != store.StatePending {
			t.Fatalf("reissue: %+v %v", u, err)
		}
		if err := s.CompleteSetup(ctx, hash(old), []byte("pw"), base); !errors.Is(err, store.ErrInvalidToken) {
			t.Fatalf("old token: %v, want ErrInvalidToken", err)
		}
		if err := s.CompleteSetup(ctx, hash(fresh), []byte("pw"), base); err != nil {
			t.Fatalf("new token: %v", err)
		}
	})

	t.Run("ReissueErrors", func(t *testing.T) {
		s, key, t1 := newStore(t), unique("key"), unique("tok")
		if _, err := s.ReissueToken(ctx, unique("key"), tok(unique("tok"), exp)); !errors.Is(err, store.ErrNotFound) {
			t.Fatalf("unknown key: %v, want ErrNotFound", err)
		}
		if _, _, err := s.CreatePendingAdmin(ctx, admin(unique("h")+"@example.com"), key, tok(t1, exp)); err != nil {
			t.Fatal(err)
		}
		if err := s.CompleteSetup(ctx, hash(t1), []byte("pw"), base); err != nil {
			t.Fatal(err)
		}
		if _, err := s.ReissueToken(ctx, key, tok(unique("tok"), exp)); !errors.Is(err, store.ErrAlreadyActive) {
			t.Fatalf("active user: %v, want ErrAlreadyActive", err)
		}
	})

	t.Run("StateFollowsSetup", func(t *testing.T) {
		s, key, t1, email := newStore(t), unique("key"), unique("tok"), unique("i")+"@example.com"
		if _, err := s.StateByKey(ctx, key); !errors.Is(err, store.ErrNotFound) {
			t.Fatalf("unknown key: %v", err)
		}
		if _, _, err := s.CreatePendingAdmin(ctx, admin(email), key, tok(t1, exp)); err != nil {
			t.Fatal(err)
		}
		if st, err := s.StateByKey(ctx, key); err != nil || st != store.StatePending {
			t.Fatalf("before setup: %q %v", st, err)
		}
		if err := s.CompleteSetup(ctx, hash(t1), []byte("pw"), base); err != nil {
			t.Fatal(err)
		}
		if st, err := s.StateByKey(ctx, key); err != nil || st != store.StateActive {
			t.Fatalf("after setup: %q %v", st, err)
		}
		// Replaying the create on an active user returns it, active, and creates nothing.
		u, created, err := s.CreatePendingAdmin(ctx, admin(email), key, tok(unique("tok"), exp))
		if err != nil || created || u.State != store.StateActive {
			t.Fatalf("replay on active user: %+v created=%v err=%v", u, created, err)
		}
	})

	t.Run("TokenWorksOnce", func(t *testing.T) {
		s, t1 := newStore(t), unique("tok")
		if _, _, err := s.CreatePendingAdmin(ctx, admin(unique("j")+"@example.com"), unique("key"), tok(t1, exp)); err != nil {
			t.Fatal(err)
		}
		if err := s.CompleteSetup(ctx, hash(t1), []byte("pw"), base); err != nil {
			t.Fatal(err)
		}
		if err := s.CompleteSetup(ctx, hash(t1), []byte("pw2"), base); !errors.Is(err, store.ErrInvalidToken) {
			t.Fatalf("second use: %v", err)
		}
	})

	t.Run("ConcurrentSetupsSucceedOnce", func(t *testing.T) {
		s, t1 := newStore(t), unique("tok")
		if _, _, err := s.CreatePendingAdmin(ctx, admin(unique("k")+"@example.com"), unique("key"), tok(t1, exp)); err != nil {
			t.Fatal(err)
		}
		var wg sync.WaitGroup
		var ok, invalid atomic.Int32
		for range 8 {
			wg.Go(func() {
				switch err := s.CompleteSetup(ctx, hash(t1), []byte("pw"), base); {
				case err == nil:
					ok.Add(1)
				case errors.Is(err, store.ErrInvalidToken):
					invalid.Add(1)
				default:
					t.Errorf("unexpected error: %v", err)
				}
			})
		}
		wg.Wait()
		if ok.Load() != 1 || invalid.Load() != 7 {
			t.Fatalf("ok=%d invalid=%d, want 1 and 7", ok.Load(), invalid.Load())
		}
	})

	t.Run("ExpiryUsesTheGivenClock", func(t *testing.T) {
		s, key, t1 := newStore(t), unique("key"), unique("tok")
		if _, _, err := s.CreatePendingAdmin(ctx, admin(unique("l")+"@example.com"), key, tok(t1, base.Add(time.Minute))); err != nil {
			t.Fatal(err)
		}
		if err := s.CompleteSetup(ctx, hash(t1), []byte("pw"), base.Add(time.Minute)); !errors.Is(err, store.ErrInvalidToken) {
			t.Fatalf("at expiry: %v, want ErrInvalidToken", err)
		}
		if st, _ := s.StateByKey(ctx, key); st != store.StatePending {
			t.Fatalf("an expired token changed the state to %q", st)
		}
		if err := s.CompleteSetup(ctx, hash(t1), []byte("pw"), base.Add(time.Minute-time.Second)); err != nil {
			t.Fatalf("before expiry: %v", err)
		}
	})

	t.Run("InvalidTokenIsOneError", func(t *testing.T) {
		s, used, expired := newStore(t), unique("tok"), unique("tok")
		if _, _, err := s.CreatePendingAdmin(ctx, admin(unique("m")+"@example.com"), unique("key"), tok(used, exp)); err != nil {
			t.Fatal(err)
		}
		if _, _, err := s.CreatePendingAdmin(ctx, admin(unique("n")+"@example.com"), unique("key"), tok(expired, base)); err != nil {
			t.Fatal(err)
		}
		if err := s.CompleteSetup(ctx, hash(used), []byte("pw"), base); err != nil {
			t.Fatal(err)
		}
		causes := map[string][]byte{"unknown": hash(unique("tok")), "used": hash(used), "expired": hash(expired)}
		var texts []string
		for cause, h := range causes {
			err := s.CompleteSetup(ctx, h, []byte("pw"), base)
			if err != store.ErrInvalidToken { //nolint:errorlint // the contract is the exact sentinel, unwrapped
				t.Errorf("%s token: %v, want exactly ErrInvalidToken", cause, err)
			}
			texts = append(texts, fmt.Sprint(err))
		}
		for _, s := range texts {
			if s != texts[0] {
				t.Errorf("error texts differ: %q", texts)
			}
		}
	})

	t.Run("CheckTokenMatchesCompleteSetup", func(t *testing.T) {
		s, key, used, old, fresh, short := newStore(t), unique("key"), unique("tok"), unique("tok"), unique("tok"), unique("tok")
		if _, _, err := s.CreatePendingAdmin(ctx, admin(unique("o")+"@example.com"), unique("key"), tok(used, exp)); err != nil {
			t.Fatal(err)
		}
		if err := s.CompleteSetup(ctx, hash(used), []byte("pw"), base); err != nil {
			t.Fatal(err)
		}
		if _, _, err := s.CreatePendingAdmin(ctx, admin(unique("p")+"@example.com"), key, tok(old, exp)); err != nil {
			t.Fatal(err)
		}
		if _, err := s.ReissueToken(ctx, key, tok(fresh, exp)); err != nil {
			t.Fatal(err)
		}
		if _, _, err := s.CreatePendingAdmin(ctx, admin(unique("q")+"@example.com"), unique("key"), tok(short, base.Add(time.Minute))); err != nil {
			t.Fatal(err)
		}
		for name, c := range map[string]struct {
			hash []byte
			now  time.Time
			live bool
		}{
			"unknown": {hash(unique("tok")), base, false}, "used": {hash(used), base, false},
			"reissued": {hash(old), base, false}, "expired": {hash(short), base.Add(time.Minute), false},
			"live": {hash(fresh), base, true}, "before expiry": {hash(short), base.Add(time.Minute - time.Second), true},
		} {
			err := s.CheckToken(ctx, c.hash, c.now)
			if c.live && err != nil || !c.live && err != store.ErrInvalidToken { //nolint:errorlint // exact sentinel
				t.Errorf("%s: CheckToken = %v, live %v", name, err, c.live)
			}
		}
		if st, _ := s.StateByKey(ctx, key); st != store.StatePending {
			t.Fatalf("CheckToken changed the state to %q", st)
		}
		if err := s.CompleteSetup(ctx, hash(fresh), []byte("pw"), base); err != nil {
			t.Fatalf("CheckToken consumed the token: %v", err)
		}
	})

	t.Run("CredentialsFollowSetup", func(t *testing.T) {
		s, t1, local := newStore(t), unique("tok"), unique("r")
		email := local + "@example.com"
		if _, err := s.CredentialsByEmail(ctx, email); !errors.Is(err, store.ErrNotFound) {
			t.Fatalf("unknown email: %v, want ErrNotFound", err)
		}
		u, _, err := s.CreatePendingAdmin(ctx, admin(email), unique("key"), tok(t1, exp))
		if err != nil {
			t.Fatal(err)
		}
		c, err := s.CredentialsByEmail(ctx, local+"@EXAMPLE.com")
		if err != nil || c.ID != u.ID || c.Role != "workspace-admin" || c.State != store.StatePending || len(c.PasswordHash) != 0 {
			t.Fatalf("pending: %+v %v", c, err)
		}
		if err := s.CompleteSetup(ctx, hash(t1), []byte("pw-hash"), base); err != nil {
			t.Fatal(err)
		}
		c, err = s.CredentialsByEmail(ctx, email)
		if err != nil || c.ID != u.ID || c.State != store.StateActive || string(c.PasswordHash) != "pw-hash" {
			t.Fatalf("active: %+v %v", c, err)
		}
	})
}
