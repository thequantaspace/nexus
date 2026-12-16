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

// Package postgres is the UserStore on the tenant's Postgres, through pgx.
package postgres

import (
	"context"
	"embed"
	"errors"
	"fmt"
	"io/fs"
	"net"
	"net/url"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/thequantaspace/nexus/services/auth/internal/store"
)

//go:embed migrations/*.sql
var migrations embed.FS

// migrationLock is the advisory lock key that serialises migrations across replicas.
const migrationLock = 0x6e657875_61757468 // "nexuauth"

const (
	uniqueViolation  = "23505"
	emailConstraint  = "users_email_key"
	keyConstraint    = "users_idempotency_key_key"
	maxConns         = 4
	connectTimeout   = 5 * time.Second
	maxCreateRetries = 3
)

// Options are the connection settings, from the Secret that CloudNativePG creates.
type Options struct {
	Host, Database, User, Password, SSLMode string
	Port                                    int
}

// Store is the Postgres UserStore.
type Store struct{ pool *pgxpool.Pool }

var _ store.UserStore = (*Store)(nil)

// Open connects, runs the embedded migrations under an advisory lock, and returns the store.
func Open(ctx context.Context, o Options) (*Store, error) {
	u := url.URL{
		Scheme:   "postgres",
		User:     url.UserPassword(o.User, o.Password),
		Host:     net.JoinHostPort(o.Host, strconv.Itoa(o.Port)),
		Path:     "/" + o.Database,
		RawQuery: url.Values{"sslmode": {o.SSLMode}}.Encode(),
	}
	cfg, err := pgxpool.ParseConfig(u.String())
	if err != nil {
		// The parse error can quote the URL, which holds the password.
		return nil, errors.New("postgres: invalid connection settings")
	}
	cfg.MaxConns = maxConns
	cfg.ConnConfig.ConnectTimeout = connectTimeout
	pool, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		return nil, safe("connect", err)
	}
	s := &Store{pool: pool}
	if err := s.migrate(ctx); err != nil {
		pool.Close()
		return nil, err
	}
	return s, nil
}

// Close releases the pool.
func (s *Store) Close() { s.pool.Close() }

// Ping checks the database for readiness.
func (s *Store) Ping(ctx context.Context) error {
	if err := s.pool.Ping(ctx); err != nil {
		return safe("ping", err)
	}
	return nil
}

func (s *Store) migrate(ctx context.Context) error {
	conn, err := s.pool.Acquire(ctx)
	if err != nil {
		return safe("migrate: acquire", err)
	}
	defer conn.Release()
	if _, err := conn.Exec(ctx, "SELECT pg_advisory_lock($1)", int64(migrationLock)); err != nil {
		return safe("migrate: lock", err)
	}
	defer func() {
		_, _ = conn.Exec(context.WithoutCancel(ctx), "SELECT pg_advisory_unlock($1)", int64(migrationLock))
	}()
	if _, err := conn.Exec(ctx, `CREATE TABLE IF NOT EXISTS schema_migrations (
		version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())`); err != nil {
		return safe("migrate: bookkeeping", err)
	}
	names, err := fs.Glob(migrations, "migrations/*.sql")
	if err != nil {
		return err
	}
	sort.Strings(names)
	for _, name := range names {
		version := strings.TrimSuffix(strings.TrimPrefix(name, "migrations/"), ".sql")
		var done bool
		if err := conn.QueryRow(ctx, "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE version = $1)", version).Scan(&done); err != nil {
			return safe("migrate: check "+version, err)
		}
		if done {
			continue
		}
		sql, err := migrations.ReadFile(name)
		if err != nil {
			return err
		}
		err = pgx.BeginFunc(ctx, conn, func(tx pgx.Tx) error {
			if _, err := tx.Exec(ctx, string(sql)); err != nil {
				return err
			}
			_, err := tx.Exec(ctx, "INSERT INTO schema_migrations (version) VALUES ($1)", version)
			return err
		})
		if err != nil {
			return safe("migrate: apply "+version, err)
		}
	}
	return nil
}

// CreatePendingAdmin implements store.UserStore.
func (s *Store) CreatePendingAdmin(ctx context.Context, nu store.NewUser, key string, tok store.TokenRecord) (store.User, bool, error) {
	email := strings.ToLower(nu.Email)
	// A concurrent create with the same key can win the race between our read and our insert.
	// Its unique violation may name either constraint, so after any violation we read by key
	// again: finding the user makes this a replay, and only then is the email someone else's.
	emailTaken := false
	for range maxCreateRetries {
		u, err := s.userByKey(ctx, s.pool, key)
		switch {
		case err == nil:
			if u.Email != email {
				return store.User{}, false, store.ErrKeyReused
			}
			return u, false, nil
		case !errors.Is(err, store.ErrNotFound):
			return store.User{}, false, err
		case emailTaken:
			return store.User{}, false, store.ErrEmailTaken
		}
		u, err = s.insertPending(ctx, nu, email, key, tok)
		var pgErr *pgconn.PgError
		switch {
		case err == nil:
			return u, true, nil
		case errors.As(err, &pgErr) && pgErr.Code == uniqueViolation && pgErr.ConstraintName == emailConstraint:
			emailTaken = true
		case errors.As(err, &pgErr) && pgErr.Code == uniqueViolation && pgErr.ConstraintName == keyConstraint:
		default:
			return store.User{}, false, safe("create user", err)
		}
	}
	return store.User{}, false, errors.New("postgres: create user: idempotency key kept conflicting")
}

func (s *Store) insertPending(ctx context.Context, nu store.NewUser, email, key string, tok store.TokenRecord) (store.User, error) {
	u := store.User{Email: email, FirstName: nu.FirstName, LastName: nu.LastName, Role: nu.Role, State: store.StatePending}
	err := pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		err := tx.QueryRow(ctx, `INSERT INTO users (email, first_name, last_name, role, state, idempotency_key)
			VALUES ($1, $2, $3, $4, 'pending', $5) RETURNING id::text`,
			email, nu.FirstName, nu.LastName, nu.Role, key).Scan(&u.ID)
		if err != nil {
			return err
		}
		_, err = tx.Exec(ctx, "INSERT INTO setup_tokens (user_id, token_hash, expires_at) VALUES ($1, $2, $3)",
			u.ID, tok.Hash, tok.ExpiresAt)
		return err
	})
	return u, err
}

type querier interface {
	QueryRow(ctx context.Context, sql string, args ...any) pgx.Row
}

func (s *Store) userByKey(ctx context.Context, q querier, key string, suffix ...string) (store.User, error) {
	var u store.User
	sql := `SELECT id::text, email, first_name, last_name, role, state FROM users WHERE idempotency_key = $1 ` +
		strings.Join(suffix, " ")
	err := q.QueryRow(ctx, sql, key).Scan(&u.ID, &u.Email, &u.FirstName, &u.LastName, &u.Role, &u.State)
	if errors.Is(err, pgx.ErrNoRows) {
		return store.User{}, store.ErrNotFound
	}
	if err != nil {
		return store.User{}, safe("read user", err)
	}
	return u, nil
}

// ReissueToken implements store.UserStore.
func (s *Store) ReissueToken(ctx context.Context, key string, tok store.TokenRecord) (store.User, error) {
	var u store.User
	err := pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		var err error
		if u, err = s.userByKey(ctx, tx, key, "FOR UPDATE"); err != nil {
			return err
		}
		if u.State == store.StateActive {
			return store.ErrAlreadyActive
		}
		_, err = tx.Exec(ctx, `INSERT INTO setup_tokens (user_id, token_hash, expires_at) VALUES ($1, $2, $3)
			ON CONFLICT (user_id) DO UPDATE
			SET token_hash = EXCLUDED.token_hash, expires_at = EXCLUDED.expires_at, used_at = NULL, created_at = now()`,
			u.ID, tok.Hash, tok.ExpiresAt)
		return err
	})
	if err != nil {
		return store.User{}, passThrough("reissue token", err)
	}
	return u, nil
}

// StateByKey implements store.UserStore.
func (s *Store) StateByKey(ctx context.Context, key string) (store.UserState, error) {
	u, err := s.userByKey(ctx, s.pool, key)
	return u.State, err
}

// CheckToken implements store.UserStore.
func (s *Store) CheckToken(ctx context.Context, tokenHash []byte, now time.Time) error {
	var live bool
	err := s.pool.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM setup_tokens
		WHERE token_hash = $1 AND used_at IS NULL AND expires_at > $2)`, tokenHash, now).Scan(&live)
	if err == nil && !live {
		return store.ErrInvalidToken
	}
	return passThrough("check token", err)
}

// CompleteSetup implements store.UserStore.
func (s *Store) CompleteSetup(ctx context.Context, tokenHash, passwordHash []byte, now time.Time) error {
	err := pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		// FOR UPDATE makes a concurrent use of the same token wait, then re-check used_at and skip it.
		var userID string
		err := tx.QueryRow(ctx, `SELECT user_id::text FROM setup_tokens
			WHERE token_hash = $1 AND used_at IS NULL AND expires_at > $2 FOR UPDATE`, tokenHash, now).Scan(&userID)
		if errors.Is(err, pgx.ErrNoRows) {
			return store.ErrInvalidToken
		}
		if err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, "UPDATE users SET password_hash = $1, state = 'active', activated_at = $2 WHERE id = $3",
			passwordHash, now, userID); err != nil {
			return err
		}
		_, err = tx.Exec(ctx, "UPDATE setup_tokens SET used_at = $1 WHERE user_id = $2", now, userID)
		return err
	})
	return passThrough("complete setup", err)
}

// CredentialsByEmail implements store.UserStore.
func (s *Store) CredentialsByEmail(ctx context.Context, email string) (store.Credentials, error) {
	var c store.Credentials
	err := s.pool.QueryRow(ctx, "SELECT id::text, role, state, password_hash FROM users WHERE email = $1",
		strings.ToLower(email)).Scan(&c.ID, &c.Role, &c.State, &c.PasswordHash)
	if errors.Is(err, pgx.ErrNoRows) {
		return store.Credentials{}, store.ErrNotFound
	}
	if err != nil {
		return store.Credentials{}, safe("read credentials", err)
	}
	return c, nil
}

// passThrough keeps the store's own errors and turns anything else into a value-free error.
func passThrough(op string, err error) error {
	for _, known := range []error{store.ErrNotFound, store.ErrAlreadyActive, store.ErrInvalidToken} {
		if errors.Is(err, known) {
			return known
		}
	}
	if err == nil {
		return nil
	}
	return safe(op, err)
}

// safe describes a database error by its class only. Postgres error details can quote row
// values, such as an email in a unique violation, so we never keep the original text.
func safe(op string, err error) error {
	var pgErr *pgconn.PgError
	switch {
	case errors.As(err, &pgErr):
		return fmt.Errorf("postgres: %s: sqlstate %s", op, pgErr.Code)
	case errors.Is(err, context.DeadlineExceeded):
		return fmt.Errorf("postgres: %s: timeout", op)
	case errors.Is(err, context.Canceled):
		return fmt.Errorf("postgres: %s: canceled", op)
	case pgconn.Timeout(err):
		return fmt.Errorf("postgres: %s: timeout", op)
	}
	return fmt.Errorf("postgres: %s: unavailable", op)
}
