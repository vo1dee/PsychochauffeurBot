-- Mirror of PostgreSQL privacy_settings (/private mode).
-- scope 'user' = a user in every chat, 'chat' = everybody in a chat.
CREATE TABLE IF NOT EXISTS privacy_settings (
    scope TEXT NOT NULL CHECK (scope IN ('user', 'chat')),
    target_id INTEGER NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (scope, target_id)
);
