CREATE TABLE IF NOT EXISTS dynamic_commands (
    name        TEXT PRIMARY KEY,
    reply_text  TEXT NOT NULL
);
-- Added later: what the command does. reply_text holds the action payload.
ALTER TABLE dynamic_commands ADD COLUMN IF NOT EXISTS action_type TEXT NOT NULL DEFAULT 'reply';
-- Role IDs allowed to use the command (empty = everyone).
ALTER TABLE dynamic_commands ADD COLUMN IF NOT EXISTS required_roles BIGINT[] NOT NULL DEFAULT '{}';
-- NULL = works in every server; otherwise only in that server.
ALTER TABLE dynamic_commands ADD COLUMN IF NOT EXISTS guild_id BIGINT;
ALTER TABLE dynamic_commands ADD COLUMN IF NOT EXISTS channel_ids BIGINT[] NOT NULL DEFAULT '{}';

CREATE TABLE IF NOT EXISTS dynamic_triggers (
    id          BIGSERIAL PRIMARY KEY,
    guild_id    BIGINT      NOT NULL,
    match_type  TEXT        NOT NULL,
    pattern     TEXT        NOT NULL,
    action_type TEXT        NOT NULL,
    payload     TEXT        NOT NULL,
    created_by  BIGINT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS dynamic_triggers_guild_idx ON dynamic_triggers (guild_id);
ALTER TABLE dynamic_triggers ADD COLUMN IF NOT EXISTS required_roles BIGINT[] NOT NULL DEFAULT '{}';
ALTER TABLE dynamic_triggers ADD COLUMN IF NOT EXISTS channel_ids BIGINT[] NOT NULL DEFAULT '{}';

CREATE TABLE IF NOT EXISTS bot_logs (
    id         BIGSERIAL PRIMARY KEY,
    level      TEXT        NOT NULL,
    command    TEXT,
    user_id    BIGINT,
    timestamp  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS bot_logs_timestamp_idx ON bot_logs (timestamp DESC);

CREATE TABLE IF NOT EXISTS bot_admins (
    user_id   BIGINT PRIMARY KEY,
    added_by  BIGINT,
    added_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
