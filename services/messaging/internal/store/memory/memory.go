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

// Package memory is the in-memory MessageStore, for unit tests and STORE_BACKEND=memory.
package memory

import (
	"context"
	"crypto/rand"
	"fmt"
	"slices"
	"strings"
	"sync"
	"time"
	"unicode"

	"github.com/thequantaspace/nexus/services/messaging/internal/store"
)

// Store is safe for concurrent use. Messages are kept oldest first.
type Store struct {
	mu   sync.Mutex
	msgs []store.Message
	last time.Time
}

// New returns an empty store.
func New() *Store { return &Store{} }

var _ store.MessageStore = (*Store)(nil)

// Create implements store.MessageStore. Creation times strictly increase, as they do in practice
// in Postgres, so newest-first order is well defined.
func (s *Store) Create(_ context.Context, m store.NewMessage) (store.Message, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	now := time.Now().UTC().Truncate(time.Microsecond)
	if !now.After(s.last) {
		now = s.last.Add(time.Microsecond)
	}
	s.last = now
	msg := store.Message{ID: newID(), ChannelID: m.ChannelID, AuthorID: m.AuthorID, Text: m.Text, CreatedAt: now}
	s.msgs = append(s.msgs, msg)
	return msg, nil
}

// List implements store.MessageStore.
func (s *Store) List(_ context.Context, channelID string, before time.Time, limit int) ([]store.Message, error) {
	return s.newest(limit, func(m store.Message) bool {
		return m.ChannelID == channelID && (before.IsZero() || m.CreatedAt.Before(before))
	}), nil
}

// Search implements store.MessageStore.
func (s *Store) Search(_ context.Context, query string, limit int) ([]store.Message, error) {
	want := words(query)
	if len(want) == 0 {
		return []store.Message{}, nil
	}
	return s.newest(limit, func(m store.Message) bool {
		have := words(m.Text)
		for _, w := range want {
			if !slices.Contains(have, w) {
				return false
			}
		}
		return true
	}), nil
}

func (s *Store) newest(limit int, match func(store.Message) bool) []store.Message {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := []store.Message{}
	for i := len(s.msgs) - 1; i >= 0 && len(out) < limit; i-- {
		if match(s.msgs[i]) {
			out = append(out, s.msgs[i])
		}
	}
	return out
}

// words splits text the way the 'simple' configuration does for plain words: lower case, split on
// anything that is not a letter or a digit.
func words(text string) []string {
	return strings.FieldsFunc(strings.ToLower(text), func(r rune) bool { return !unicode.IsLetter(r) && !unicode.IsDigit(r) })
}

func newID() string {
	b := make([]byte, 16)
	_, _ = rand.Read(b)
	b[6] = b[6]&0x0f | 0x40
	b[8] = b[8]&0x3f | 0x80
	return fmt.Sprintf("%x-%x-%x-%x-%x", b[0:4], b[4:6], b[6:8], b[8:10], b[10:])
}
