-- SQLite schema: same tables as schema.sql, using SQLite types.
-- Lists are stored as JSON text (see db.py's list adapter / JSON converter).
CREATE TABLE IF NOT EXISTS dynamic_commands (
    name           TEXT PRIMARY KEY,
    reply_text     TEXT NOT NULL,
    action_type    TEXT NOT NULL DEFAULT 'reply',
    required_roles JSON NOT NULL DEFAULT '[]',
    guild_id       INTEGER,
    channel_ids    JSON NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS dynamic_triggers (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id       INTEGER     NOT NULL,
    match_type     TEXT        NOT NULL,
    pattern        TEXT        NOT NULL,
    action_type    TEXT        NOT NULL,
    payload        TEXT        NOT NULL,
    created_by     INTEGER,
    created_at     TEXT        NOT NULL DEFAULT CURRENT_TIMESTAMP,
    required_roles JSON        NOT NULL DEFAULT '[]',
    channel_ids    JSON        NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS dynamic_triggers_guild_idx ON dynamic_triggers (guild_id);

CREATE TABLE IF NOT EXISTS bot_logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    level      TEXT NOT NULL,
    command    TEXT,
    user_id    INTEGER,
    timestamp  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS bot_logs_timestamp_idx ON bot_logs (timestamp DESC);

CREATE TABLE IF NOT EXISTS bot_admins (
    user_id   INTEGER PRIMARY KEY,
    added_by  INTEGER,
    added_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS schedules (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id         INTEGER NOT NULL,
    slot             INTEGER NOT NULL CHECK (slot BETWEEN 1 AND 20),
    channel_id       INTEGER NOT NULL,
    created_by       INTEGER NOT NULL,
    action_type      TEXT NOT NULL,
    payload          TEXT NOT NULL,
    cadence          TEXT NOT NULL,
    daily_minute     INTEGER,
    offset_minutes   INTEGER NOT NULL DEFAULT 0,
    interval_seconds INTEGER,
    next_due         INTEGER NOT NULL,
    enabled          INTEGER NOT NULL DEFAULT 1,
    last_claimed     INTEGER,
    claimed_at       INTEGER,
    outcome          TEXT NOT NULL DEFAULT 'never run',
    missed_count     INTEGER NOT NULL DEFAULT 0,
    last_unknown     INTEGER,
    UNIQUE (guild_id, slot)
);
CREATE INDEX IF NOT EXISTS schedules_due_idx ON schedules (enabled, next_due);
