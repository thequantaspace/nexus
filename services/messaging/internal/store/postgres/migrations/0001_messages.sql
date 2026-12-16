-- Copyright 2026 The Nexus Authors
-- SPDX-License-Identifier: Apache-2.0
-- Messages, with a full-text index for search. Channels live in workspace, so channel_id has no
-- foreign key. The 'simple' configuration lowercases words and does no stemming or stop words.
CREATE TABLE messages (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    channel_id uuid NOT NULL,
    author_id  uuid NOT NULL,
    text       text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    tsv        tsvector GENERATED ALWAYS AS (to_tsvector('simple', text)) STORED
);

CREATE INDEX messages_channel_created_idx ON messages (channel_id, created_at DESC);
CREATE INDEX messages_tsv_idx ON messages USING GIN (tsv);
