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

// Package store defines the MessageStore interface that the messaging logic depends on. The memory
// and postgres packages implement it, and storetest holds the contract suite both must pass.
package store

import (
	"context"
	"time"
)

// Message is a stored message. Channel and author IDs are UUIDs; CreatedAt has microsecond precision.
type Message struct {
	ID        string    `json:"id"`
	ChannelID string    `json:"channelId"`
	AuthorID  string    `json:"authorId"`
	Text      string    `json:"text"`
	CreatedAt time.Time `json:"createdAt"`
}

// NewMessage is a message to store.
type NewMessage struct {
	ChannelID string
	AuthorID  string
	Text      string
}

// MessageStore holds the tenant's messages. Every error means the store is unavailable, and its
// text never carries a stored value.
type MessageStore interface {
	// Create stores the message and returns it with its ID and creation time.
	Create(ctx context.Context, m NewMessage) (Message, error)
	// List returns up to limit messages of the channel created before before (no bound when
	// before is zero), newest first.
	List(ctx context.Context, channelID string, before time.Time, limit int) ([]Message, error)
	// Search returns up to limit messages, newest first, that contain every word of query, matched
	// case-insensitively as Postgres's 'simple' text search configuration does.
	Search(ctx context.Context, query string, limit int) ([]Message, error)
}
