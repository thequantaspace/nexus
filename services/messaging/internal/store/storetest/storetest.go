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

// Package storetest is the MessageStore contract suite. Every implementation runs it, so the
// memory store used in unit tests behaves like the Postgres store in production.
package storetest

import (
	"context"
	"crypto/rand"
	"fmt"
	"sync/atomic"
	"testing"
	"time"

	"github.com/thequantaspace/nexus/services/messaging/internal/store"
)

// Factory returns a store. The suite calls it once per subtest. Subtests use their own channels
// and words, so a shared database can't leak state between them.
type Factory func(t *testing.T) store.MessageStore

var seq atomic.Int64

func uuid() string {
	b := make([]byte, 16)
	_, _ = rand.Read(b)
	b[6] = b[6]&0x0f | 0x40
	b[8] = b[8]&0x3f | 0x80
	return fmt.Sprintf("%x-%x-%x-%x-%x", b[0:4], b[4:6], b[6:8], b[8:10], b[10:])
}

// word is a search term no other subtest or run uses.
func word() string { return fmt.Sprintf("w%dx%d", time.Now().UnixNano(), seq.Add(1)) }

func texts(ms []store.Message) []string {
	out := make([]string, len(ms))
	for i, m := range ms {
		out[i] = m.Text
	}
	return out
}

// Run runs the contract suite against stores made by newStore.
func Run(t *testing.T, newStore Factory) {
	ctx := context.Background()

	t.Run("CreateReturnsTheStoredMessage", func(t *testing.T) {
		s, ch, author := newStore(t), uuid(), uuid()
		before := time.Now().Add(-time.Minute)
		m, err := s.Create(ctx, store.NewMessage{ChannelID: ch, AuthorID: author, Text: "hello"})
		if err != nil {
			t.Fatal(err)
		}
		if len(m.ID) != 36 || m.ChannelID != ch || m.AuthorID != author || m.Text != "hello" ||
			m.CreatedAt.Before(before) || m.CreatedAt.Location() != time.UTC {
			t.Fatalf("created %+v", m)
		}
		got, err := s.List(ctx, ch, time.Time{}, 10)
		if err != nil || len(got) != 1 || got[0].ID != m.ID || !got[0].CreatedAt.Equal(m.CreatedAt) {
			t.Fatalf("list %+v %v", got, err)
		}
	})

	t.Run("ListIsNewestFirstPerChannelWithLimitAndBefore", func(t *testing.T) {
		s, ch, other := newStore(t), uuid(), uuid()
		var made []store.Message
		for i := range 4 {
			m, err := s.Create(ctx, store.NewMessage{ChannelID: ch, AuthorID: uuid(), Text: fmt.Sprint("m", i)})
			if err != nil {
				t.Fatal(err)
			}
			made = append(made, m)
		}
		if _, err := s.Create(ctx, store.NewMessage{ChannelID: other, AuthorID: uuid(), Text: "elsewhere"}); err != nil {
			t.Fatal(err)
		}
		got, err := s.List(ctx, ch, time.Time{}, 3)
		if err != nil || fmt.Sprint(texts(got)) != "[m3 m2 m1]" {
			t.Fatalf("newest three: %v %v", texts(got), err)
		}
		got, err = s.List(ctx, ch, made[2].CreatedAt, 10)
		if err != nil || fmt.Sprint(texts(got)) != "[m1 m0]" {
			t.Fatalf("before m2: %v %v", texts(got), err)
		}
		got, err = s.List(ctx, uuid(), time.Time{}, 10)
		if err != nil || got == nil || len(got) != 0 {
			t.Fatalf("unknown channel: %#v %v", got, err)
		}
	})

	t.Run("SearchMatchesEveryWordCaseInsensitively", func(t *testing.T) {
		s, a, b := newStore(t), word(), word()
		for _, text := range []string{"Launch " + a + " today", a + ", " + b + "!", "nothing here " + b} {
			if _, err := s.Create(ctx, store.NewMessage{ChannelID: uuid(), AuthorID: uuid(), Text: text}); err != nil {
				t.Fatal(err)
			}
		}
		for q, want := range map[string]int{a: 2, "  " + a + "  ": 2, a + " " + b: 1, b: 2, word(): 0, "?!": 0} {
			got, err := s.Search(ctx, q, 10)
			if err != nil || len(got) != want || got == nil {
				t.Errorf("search %q: %d results %v, want %d", q, len(got), err, want)
			}
		}
		got, err := s.Search(ctx, a, 1)
		if err != nil || len(got) != 1 || got[0].Text != a+", "+b+"!" {
			t.Fatalf("newest match first, limit 1: %v %v", texts(got), err)
		}
		upper := []rune(a)
		upper[0] = 'W'
		if got, _ := s.Search(ctx, string(upper), 10); len(got) != 2 {
			t.Fatalf("case-insensitive search found %d", len(got))
		}
	})
}
