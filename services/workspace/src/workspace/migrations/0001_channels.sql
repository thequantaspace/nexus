-- Copyright 2026 The Nexus Authors
-- SPDX-License-Identifier: Apache-2.0
-- One tenant is one workspace, so channels need no workspace column. Every channel is public.
CREATE TABLE channels (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name       text NOT NULL UNIQUE,
    topic      text,
    created_by uuid,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE channel_members (
    channel_id uuid NOT NULL REFERENCES channels (id) ON DELETE CASCADE,
    user_id    uuid NOT NULL,
    joined_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (channel_id, user_id)
);

CREATE INDEX channel_members_user_id ON channel_members (user_id);

-- Every authenticated call joins its caller here, which covers the tenant's admin.
INSERT INTO channels (name, topic) VALUES ('general', 'Everyone in the workspace');
