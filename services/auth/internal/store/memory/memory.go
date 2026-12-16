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

// Package memory is the in-memory UserStore, for unit tests and STORE_BACKEND=memory.
package memory

import (
	"context"
	"crypto/rand"
	"fmt"
	"strings"
	"sync"
	"time"

	"github.com/thequantaspace/nexus/services/auth/internal/store"
)

type user struct {
	store.User
	key          string
	passwordHash []byte
}

type token struct {
	hash      string
	expiresAt time.Time
	used      bool
}

// Store is safe for concurrent use. One mutex guards everything, which is the in-memory form of
// a transaction.
type Store struct {
	mu      sync.Mutex
	byKey   map[string]*user
	byEmail map[string]*user
	tokens  map[string]*token // by user ID
}

// New returns an empty store.
func New() *Store {
	return &Store{byKey: map[string]*user{}, byEmail: map[string]*user{}, tokens: map[string]*token{}}
}

var _ store.UserStore = (*Store)(nil)

// CreatePendingAdmin implements store.UserStore.
func (s *Store) CreatePendingAdmin(_ context.Context, nu store.NewUser, key string, tok store.TokenRecord) (store.User, bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	email := strings.ToLower(nu.Email)
	if u, ok := s.byKey[key]; ok {
		if u.Email != email {
			return store.User{}, false, store.ErrKeyReused
		}
		return u.User, false, nil
	}
	if _, ok := s.byEmail[email]; ok {
		return store.User{}, false, store.ErrEmailTaken
	}
	u := &user{User: store.User{
		ID: newID(), Email: email, FirstName: nu.FirstName, LastName: nu.LastName, Role: nu.Role, State: store.StatePending,
	}, key: key}
	s.byKey[key], s.byEmail[email] = u, u
	s.tokens[u.ID] = &token{hash: string(tok.Hash), expiresAt: tok.ExpiresAt}
	return u.User, true, nil
}

// ReissueToken implements store.UserStore.
func (s *Store) ReissueToken(_ context.Context, key string, tok store.TokenRecord) (store.User, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	u, ok := s.byKey[key]
	if !ok {
		return store.User{}, store.ErrNotFound
	}
	if u.State == store.StateActive {
		return store.User{}, store.ErrAlreadyActive
	}
	s.tokens[u.ID] = &token{hash: string(tok.Hash), expiresAt: tok.ExpiresAt}
	return u.User, nil
}

// StateByKey implements store.UserStore.
func (s *Store) StateByKey(_ context.Context, key string) (store.UserState, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	u, ok := s.byKey[key]
	if !ok {
		return "", store.ErrNotFound
	}
	return u.State, nil
}

// CheckToken implements store.UserStore.
func (s *Store) CheckToken(_ context.Context, tokenHash []byte, now time.Time) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, t := range s.tokens {
		if t.hash == string(tokenHash) && !t.used && now.Before(t.expiresAt) {
			return nil
		}
	}
	return store.ErrInvalidToken
}

// CompleteSetup implements store.UserStore.
func (s *Store) CompleteSetup(_ context.Context, tokenHash, passwordHash []byte, now time.Time) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	for id, t := range s.tokens {
		if t.hash != string(tokenHash) {
			continue
		}
		if t.used || !now.Before(t.expiresAt) {
			return store.ErrInvalidToken
		}
		u := s.userByID(id)
		t.used = true
		u.passwordHash = append([]byte(nil), passwordHash...)
		u.State = store.StateActive
		return nil
	}
	return store.ErrInvalidToken
}

// CredentialsByEmail implements store.UserStore.
func (s *Store) CredentialsByEmail(_ context.Context, email string) (store.Credentials, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	u, ok := s.byEmail[strings.ToLower(email)]
	if !ok {
		return store.Credentials{}, store.ErrNotFound
	}
	return store.Credentials{ID: u.ID, Role: u.Role, State: u.State, PasswordHash: append([]byte(nil), u.passwordHash...)}, nil
}

func (s *Store) userByID(id string) *user {
	for _, u := range s.byKey {
		if u.ID == id {
			return u
		}
	}
	panic("memory store: token without user")
}

func newID() string {
	b := make([]byte, 16)
	_, _ = rand.Read(b)
	b[6] = b[6]&0x0f | 0x40
	b[8] = b[8]&0x3f | 0x80
	return fmt.Sprintf("%x-%x-%x-%x-%x", b[0:4], b[4:6], b[6:8], b[8:10], b[10:])
}
