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

// Package postgres is the MessageStore on the tenant's Postgres, through pgx.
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

	"github.com/thequantaspace/nexus/services/messaging/internal/store"
)

//go:embed migrations/*.sql
var migrations embed.FS

// migrationLock is the advisory lock key that serialises migrations across replicas.
const migrationLock = 0x6e657875_6d736773 // "nexumsgs"

const (
	maxConns       = 4
	connectTimeout = 5 * time.Second
	columns        = "id::text, channel_id::text, author_id::text, text, created_at"
)

// Options are the connection settings, from the Secret that CloudNativePG creates.
type Options struct {
	Host, Database, User, Password, SSLMode string
	Port                                    int
}

// Store is the Postgres MessageStore.
type Store struct{ pool *pgxpool.Pool }

var _ store.MessageStore = (*Store)(nil)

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

// Create implements store.MessageStore.
func (s *Store) Create(ctx context.Context, m store.NewMessage) (store.Message, error) {
	msg := store.Message{ChannelID: m.ChannelID, AuthorID: m.AuthorID, Text: m.Text}
	err := s.pool.QueryRow(ctx, `INSERT INTO messages (channel_id, author_id, text) VALUES ($1, $2, $3)
		RETURNING id::text, created_at`, m.ChannelID, m.AuthorID, m.Text).Scan(&msg.ID, &msg.CreatedAt)
	if err != nil {
		return store.Message{}, safe("create message", err)
	}
	msg.CreatedAt = msg.CreatedAt.UTC()
	return msg, nil
}

// List implements store.MessageStore.
func (s *Store) List(ctx context.Context, channelID string, before time.Time, limit int) ([]store.Message, error) {
	var bound *time.Time
	if !before.IsZero() {
		bound = &before
	}
	return s.query(ctx, "list messages", `SELECT `+columns+` FROM messages
		WHERE channel_id = $1 AND ($2::timestamptz IS NULL OR created_at < $2)
		ORDER BY created_at DESC, id DESC LIMIT $3`, channelID, bound, limit)
}

// Search implements store.MessageStore. The GIN index on tsv serves the match.
func (s *Store) Search(ctx context.Context, query string, limit int) ([]store.Message, error) {
	return s.query(ctx, "search messages", `SELECT `+columns+` FROM messages
		WHERE tsv @@ plainto_tsquery('simple', $1)
		ORDER BY created_at DESC, id DESC LIMIT $2`, query, limit)
}

func (s *Store) query(ctx context.Context, op, sql string, args ...any) ([]store.Message, error) {
	rows, err := s.pool.Query(ctx, sql, args...)
	if err != nil {
		return nil, safe(op, err)
	}
	out, err := pgx.CollectRows(rows, func(row pgx.CollectableRow) (store.Message, error) {
		var m store.Message
		err := row.Scan(&m.ID, &m.ChannelID, &m.AuthorID, &m.Text, &m.CreatedAt)
		m.CreatedAt = m.CreatedAt.UTC()
		return m, err
	})
	if err != nil {
		return nil, safe(op, err)
	}
	if out == nil {
		out = []store.Message{}
	}
	return out, nil
}

// safe describes a database error by its class only. Postgres error details can quote row
// values, such as message text in a check violation, so we never keep the original text.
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
