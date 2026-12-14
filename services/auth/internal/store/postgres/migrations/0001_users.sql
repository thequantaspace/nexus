-- Copyright 2026 The Nexus Authors
-- SPDX-License-Identifier: Apache-2.0
-- Users and their setup tokens. A token is stored only as its SHA-256.
CREATE TABLE users (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email           text NOT NULL,
    first_name      text NOT NULL,
    last_name       text NOT NULL,
    role            text NOT NULL,
    state           text NOT NULL CHECK (state IN ('pending', 'active')),
    password_hash   bytea,
    idempotency_key text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    activated_at    timestamptz,
    CONSTRAINT users_email_key UNIQUE (email),
    CONSTRAINT users_idempotency_key_key UNIQUE (idempotency_key)
);

CREATE TABLE setup_tokens (
    user_id    uuid PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
    token_hash bytea NOT NULL,
    expires_at timestamptz NOT NULL,
    used_at    timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT setup_tokens_token_hash_key UNIQUE (token_hash)
);
