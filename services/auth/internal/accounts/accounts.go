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

// Package accounts is the account logic: creating the pending admin, issuing setup tokens,
// completing setup, and signing in. It depends only on store.UserStore.
package accounts

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"errors"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"golang.org/x/crypto/bcrypt"

	"github.com/thequantaspace/nexus/services/auth/internal/jwt"
	"github.com/thequantaspace/nexus/services/auth/internal/store"
)

// Password policy (brief A13): 12 to 72 bytes of UTF-8, not only whitespace. 72 is bcrypt's limit.
const (
	MinPasswordBytes = 12
	MaxPasswordBytes = 72
	// MaxTokenLength bounds what we hash; our tokens are 43 characters.
	MaxTokenLength = 512
	tokenBytes     = 32
)

// ErrWeakPassword means the password fails the policy. The token is left untouched.
var ErrWeakPassword = errors.New("password does not meet the policy")

// ErrBusy means every hashing slot is taken. The token is left untouched.
var ErrBusy = errors.New("too many password hashes in progress")

// ErrInvalidCredentials covers an unknown email, a pending user and a wrong password alike.
var ErrInvalidCredentials = errors.New("invalid credentials")

// MaxConcurrentHashes bounds bcrypt work, hashing and comparing alike. One hash at cost 10 takes about 0.5 s of our 0.1 CPU,
// so a burst of setup requests would otherwise starve every other request.
const MaxConcurrentHashes = 2

// NewHashing returns the semaphore for Service.Hashing.
func NewHashing() chan struct{} { return make(chan struct{}, MaxConcurrentHashes) }

// Service holds the bootstrap logic.
type Service struct {
	Store      store.UserStore
	TokenTTL   time.Duration
	BcryptCost int
	Now        func() time.Time
	// Hashing is a semaphore of bcrypt slots (NewHashing). A nil channel allows no hashing.
	Hashing chan struct{}
	// Hash hashes a password at a cost. Nil means bcrypt.GenerateFromPassword; tests replace it.
	Hash func(password []byte, cost int) ([]byte, error)
	// JWTSecret signs the session tokens, for Tenant, valid for JWTTTL.
	JWTSecret []byte
	Tenant    string
	JWTTTL    time.Duration

	dummyOnce sync.Once
	dummyHash []byte
}

// Session is a signed-in user's token. It exists only in the login response.
type Session struct {
	Token     string
	ExpiresAt time.Time
}

// Token is a freshly issued setup token. The plain value exists only in the response to the caller.
type Token struct {
	Value     string
	ExpiresAt time.Time
}

// Provisioned is the outcome of a provision call.
type Provisioned struct {
	Created bool
	State   store.UserState
	// Token is set when the call created the admin or reissued its token.
	Token *Token
}

// Provision creates the pending admin for key, or replays an earlier creation. With reissue, it
// also replaces the setup token of a pending admin, which invalidates every earlier token. Errors
// are the store's: ErrEmailTaken, ErrKeyReused, ErrAlreadyActive (only with reissue), or unavailable.
func (s *Service) Provision(ctx context.Context, u store.NewUser, key string, reissue bool) (Provisioned, error) {
	tok, rec, err := s.newToken()
	if err != nil {
		return Provisioned{}, err
	}
	user, created, err := s.Store.CreatePendingAdmin(ctx, u, key, rec)
	switch {
	case err != nil:
		return Provisioned{}, err
	case created:
		return Provisioned{Created: true, State: store.StatePending, Token: &tok}, nil
	case !reissue:
		return Provisioned{State: user.State}, nil
	case user.State == store.StateActive:
		return Provisioned{}, store.ErrAlreadyActive
	}
	if _, err := s.Store.ReissueToken(ctx, key, rec); err != nil {
		return Provisioned{}, err
	}
	return Provisioned{State: store.StatePending, Token: &tok}, nil
}

// State reports the state of the admin created with key.
func (s *Service) State(ctx context.Context, key string) (store.UserState, error) {
	return s.Store.StateByKey(ctx, key)
}

// CompleteSetup looks the token up, checks the password policy, hashes the password and
// consumes the token. An unknown, used or expired token fails before bcrypt runs, so invalid
// requests cost only a lookup. That makes a dead token answer faster than a live one, which tells
// an attacker nothing useful: a token is 256 random bits, so guessing a live one is hopeless.
// At most cap(Hashing) hashes run at once; past that we return ErrBusy instead of queueing.
func (s *Service) CompleteSetup(ctx context.Context, token, password string) error {
	if token == "" || len(token) > MaxTokenLength {
		return store.ErrInvalidToken
	}
	if err := s.Store.CheckToken(ctx, HashToken(token), s.Now()); err != nil {
		return err
	}
	if !PasswordAcceptable(password) {
		return ErrWeakPassword
	}
	pw, err := s.hash(password)
	if err != nil {
		return err
	}
	return s.Store.CompleteSetup(ctx, HashToken(token), pw, s.Now())
}

// hash runs the password hash in a Hashing slot, or returns ErrBusy when none is free. The slot
// is released by defer, so a panic in the hash can't leak it.
func (s *Service) hash(password string) ([]byte, error) {
	select {
	case s.Hashing <- struct{}{}:
	default:
		return nil, ErrBusy
	}
	defer func() { <-s.Hashing }()
	h := s.Hash
	if h == nil {
		h = bcrypt.GenerateFromPassword
	}
	return h([]byte(password), s.BcryptCost)
}

// Login checks the email and password and returns a signed session token. Every refusal is
// ErrInvalidCredentials, and every attempt runs one bcrypt comparison, against a dummy hash when
// the email is unknown or the user is pending, so the timing doesn't reveal which emails exist.
// The comparison takes a Hashing slot; with none free it returns ErrBusy.
func (s *Service) Login(ctx context.Context, email, password string) (Session, error) {
	creds, err := s.Store.CredentialsByEmail(ctx, email)
	if err != nil && !errors.Is(err, store.ErrNotFound) {
		return Session{}, err
	}
	hash := creds.PasswordHash
	usable := err == nil && creds.State == store.StateActive && len(hash) > 0
	if !usable {
		hash = s.dummy()
	}
	match, err := s.compare(hash, password)
	if err != nil {
		return Session{}, err
	}
	if !match || !usable {
		return Session{}, ErrInvalidCredentials
	}
	now := s.Now().UTC().Truncate(time.Second)
	exp := now.Add(s.JWTTTL)
	tok := jwt.Sign(s.JWTSecret, jwt.Claims{
		Iss: jwt.Issuer, Aud: jwt.Audience, Sub: creds.ID, Tenant: s.Tenant, Role: creds.Role,
		Iat: now.Unix(), Exp: exp.Unix(),
	})
	return Session{Token: tok, ExpiresAt: exp}, nil
}

// compare runs one bcrypt comparison in a Hashing slot.
func (s *Service) compare(hash []byte, password string) (bool, error) {
	select {
	case s.Hashing <- struct{}{}:
	default:
		return false, ErrBusy
	}
	defer func() { <-s.Hashing }()
	return bcrypt.CompareHashAndPassword(hash, []byte(password)) == nil, nil
}

// PrepareDummyHash makes the dummy hash now. main calls it at startup, so the first login for an
// unknown email doesn't pay for a second bcrypt run outside the Hashing slots.
func (s *Service) PrepareDummyHash() { s.dummy() }

// dummy is a bcrypt hash at our cost of a random password nobody knows, made on first use.
func (s *Service) dummy() []byte {
	s.dummyOnce.Do(func() {
		b := make([]byte, tokenBytes)
		_, _ = rand.Read(b)
		h := s.Hash
		if h == nil {
			h = bcrypt.GenerateFromPassword
		}
		s.dummyHash, _ = h([]byte(base64.RawURLEncoding.EncodeToString(b)), s.BcryptCost)
	})
	return s.dummyHash
}

// PasswordAcceptable applies the password policy.
func PasswordAcceptable(p string) bool {
	return len(p) >= MinPasswordBytes && len(p) <= MaxPasswordBytes && utf8.ValidString(p) && strings.TrimSpace(p) != ""
}

// HashToken is the stored form of a token.
func HashToken(token string) []byte {
	h := sha256.Sum256([]byte(token))
	return h[:]
}

func (s *Service) newToken() (Token, store.TokenRecord, error) {
	b := make([]byte, tokenBytes)
	if _, err := rand.Read(b); err != nil {
		return Token{}, store.TokenRecord{}, err
	}
	v := base64.RawURLEncoding.EncodeToString(b)
	exp := s.Now().Add(s.TokenTTL).UTC().Truncate(time.Second)
	return Token{Value: v, ExpiresAt: exp}, store.TokenRecord{Hash: HashToken(v), ExpiresAt: exp}, nil
}
