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

// Package store defines the UserStore interface that the auth logic depends on. The memory and
// postgres packages implement it, and storetest holds the contract suite both must pass.
package store

import (
	"context"
	"errors"
	"time"
)

// UserState is an account's lifecycle state.
type UserState string

// The two states. An admin is created pending, with no password, and turns active on setup.
const (
	StatePending UserState = "pending"
	StateActive  UserState = "active"
)

// Errors the store returns. Callers match them with errors.Is. Every other error means the
// store is unavailable, and its text never carries a stored value.
var (
	ErrEmailTaken    = errors.New("email belongs to another user")
	ErrKeyReused     = errors.New("idempotency key was used with another email")
	ErrAlreadyActive = errors.New("user is already active")
	ErrNotFound      = errors.New("user not found")
	// ErrInvalidToken covers unknown, used and expired tokens alike, so callers can't tell them apart.
	ErrInvalidToken = errors.New("invalid setup token")
)

// NewUser is a user to create. Email is compared and stored in lower case.
type NewUser struct {
	Email     string
	FirstName string
	LastName  string
	Role      string
}

// User is a stored user, without its password hash.
type User struct {
	ID        string
	Email     string
	FirstName string
	LastName  string
	Role      string
	State     UserState
}

// Credentials are what login needs: never the email or the names. PasswordHash is empty until
// setup completes.
type Credentials struct {
	ID           string
	Role         string
	State        UserState
	PasswordHash []byte
}

// TokenRecord is the stored form of a setup token: its SHA-256 and its expiry, never the token.
type TokenRecord struct {
	Hash      []byte
	ExpiresAt time.Time
}

// UserStore holds users and their setup tokens. Each user has at most one live token.
type UserStore interface {
	// CreatePendingAdmin creates the user and its setup token in one transaction, or returns the
	// existing user for the same idempotency key (created=false) without touching its token.
	// It returns ErrEmailTaken when another key owns the email, and ErrKeyReused when the key
	// already belongs to a user with another email.
	CreatePendingAdmin(ctx context.Context, u NewUser, key string, tok TokenRecord) (user User, created bool, err error)
	// ReissueToken replaces the user's token, so every earlier token stops working.
	// It returns ErrNotFound or ErrAlreadyActive.
	ReissueToken(ctx context.Context, key string, tok TokenRecord) (User, error)
	// StateByKey returns the state of the user created with this key, or ErrNotFound.
	StateByKey(ctx context.Context, key string) (UserState, error)
	// CheckToken returns nil when the token is live (unused and not expired at now), and
	// ErrInvalidToken otherwise. It changes nothing; CompleteSetup checks again when it consumes.
	CheckToken(ctx context.Context, tokenHash []byte, now time.Time) error
	// CompleteSetup consumes the token and sets the password hash and state=active in one
	// transaction. A token works once, and only before its expiry, compared with now.
	CompleteSetup(ctx context.Context, tokenHash, passwordHash []byte, now time.Time) error
	// CredentialsByEmail returns the login data of the user with this email, compared in lower
	// case, or ErrNotFound.
	CredentialsByEmail(ctx context.Context, email string) (Credentials, error)
}
