-- MySQL / MariaDB schema: same tables as schema.sql, using MySQL types.
-- Lists are stored as JSON text (see db.py's list encoding / JSON decoding).
CREATE TABLE IF NOT EXISTS dynamic_commands (
    name           VARCHAR(32)  NOT NULL PRIMARY KEY,
    reply_text     TEXT         NOT NULL,
    action_type    VARCHAR(32)  NOT NULL DEFAULT 'reply',
    required_roles JSON         NOT NULL,
    guild_id       BIGINT       NULL,
    channel_ids    JSON         NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dynamic_triggers (
    id             BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,
    guild_id       BIGINT       NOT NULL,
    match_type     VARCHAR(16)  NOT NULL,
    pattern        VARCHAR(100) NOT NULL,
    action_type    VARCHAR(32)  NOT NULL,
    payload        TEXT         NOT NULL,
    created_by     BIGINT       NULL,
    created_at     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    required_roles JSON         NOT NULL,
    channel_ids    JSON         NOT NULL,
    INDEX dynamic_triggers_guild_idx (guild_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS bot_logs (
    id         BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,
    level      VARCHAR(16)  NOT NULL,
    command    TEXT         NULL,
    user_id    BIGINT       NULL,
    timestamp  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    INDEX bot_logs_timestamp_idx (timestamp)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS bot_admins (
    user_id  BIGINT   NOT NULL PRIMARY KEY,
    added_by BIGINT   NULL,
    added_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS schedules (
    id               BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    guild_id         BIGINT NOT NULL,
    slot             INT NOT NULL CHECK (slot BETWEEN 1 AND 20),
    channel_id       BIGINT NOT NULL,
    created_by       BIGINT NOT NULL,
    action_type      VARCHAR(32) NOT NULL,
    payload          TEXT NOT NULL,
    cadence          VARCHAR(16) NOT NULL,
    daily_minute     INT,
    offset_minutes   INT NOT NULL DEFAULT 0,
    interval_seconds INT,
    next_due         BIGINT NOT NULL,
    enabled          SMALLINT NOT NULL DEFAULT 1,
    last_claimed     BIGINT,
    claimed_at       BIGINT,
    outcome          VARCHAR(128) NOT NULL DEFAULT 'never run',
    missed_count     BIGINT NOT NULL DEFAULT 0,
    last_unknown     BIGINT,
    UNIQUE (guild_id, slot),
    INDEX schedules_due_idx (enabled, next_due)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
