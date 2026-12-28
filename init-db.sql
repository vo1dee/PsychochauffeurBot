-- Database initialization script for PsychochauffeurBot
-- This script creates all necessary tables and indexes

-- Create extensions (required for text search and composite GIN indexes)
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS btree_gin;

-- Create chats table
CREATE TABLE IF NOT EXISTS chats (
    chat_id BIGINT PRIMARY KEY,
    chat_type VARCHAR(50) NOT NULL,
    title TEXT,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

-- Create users table
CREATE TABLE IF NOT EXISTS users (
    user_id BIGINT PRIMARY KEY,
    first_name TEXT NOT NULL,
    last_name TEXT,
    username TEXT,
    is_bot BOOLEAN DEFAULT FALSE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

-- Create messages table
CREATE TABLE IF NOT EXISTS messages (
    internal_message_id BIGSERIAL PRIMARY KEY,
    message_id BIGINT NOT NULL,
    chat_id BIGINT NOT NULL REFERENCES chats(chat_id),
    user_id BIGINT REFERENCES users(user_id),
    timestamp TIMESTAMP WITH TIME ZONE NOT NULL,
    text TEXT,
    is_command BOOLEAN DEFAULT FALSE,
    command_name VARCHAR(255),
    is_gpt_reply BOOLEAN DEFAULT FALSE,
    replied_to_message_id BIGINT,
    gpt_context_message_ids JSONB,
    raw_telegram_message JSONB,
    UNIQUE(chat_id, message_id)
);

-- Create analysis_cache table
CREATE TABLE IF NOT EXISTS analysis_cache (
    chat_id BIGINT NOT NULL,
    time_period TEXT NOT NULL,
    message_content_hash TEXT NOT NULL,
    result TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    PRIMARY KEY (chat_id, time_period, message_content_hash)
);

-- Create indexes
CREATE INDEX IF NOT EXISTS idx_messages_chat_id ON messages(chat_id);
CREATE INDEX IF NOT EXISTS idx_messages_user_id ON messages(user_id);
CREATE INDEX IF NOT EXISTS idx_messages_timestamp ON messages(timestamp);
CREATE INDEX IF NOT EXISTS idx_messages_is_command ON messages(is_command);
CREATE INDEX IF NOT EXISTS idx_messages_is_gpt_reply ON messages(is_gpt_reply);

-- Composite trigram GIN index for fast chat-scoped /count regex searches
CREATE INDEX IF NOT EXISTS idx_messages_chat_text_trgm
    ON messages USING GIN(chat_id, text gin_trgm_ops)
    WHERE text IS NOT NULL;

-- Composite indexes for chat timeline, per-user stats, and text queries
CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON messages(chat_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_messages_chat_user_ts ON messages(chat_id, user_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_messages_chat_text ON messages(chat_id) WHERE text IS NOT NULL;

-- Bot events tracking (url_modification, video_download)
CREATE TABLE IF NOT EXISTS bot_events (
    id BIGSERIAL PRIMARY KEY,
    event_type VARCHAR(50) NOT NULL,
    chat_id BIGINT NOT NULL,
    user_id BIGINT,
    timestamp TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_bot_events_type_chat_ts ON bot_events(event_type, chat_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_bot_events_user_chat ON bot_events(user_id, chat_id);

-- Current reactions of each user (or anonymous chat) on each message; 0 once all are removed.
-- Recap highlights only, not mirrored to D1.
CREATE TABLE IF NOT EXISTS message_reactions (
    chat_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    reaction_count SMALLINT NOT NULL,
    emojis TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (chat_id, message_id, user_id)
);

-- Pictures posted in groups. description is filled in only for the few the recap looks at.
-- Recap only, not mirrored to D1.
CREATE TABLE IF NOT EXISTS message_images (
    chat_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    user_id BIGINT,
    file_id TEXT NOT NULL,
    file_unique_id TEXT NOT NULL,
    caption TEXT,
    sent_at TIMESTAMP WITH TIME ZONE NOT NULL,
    description TEXT,
    PRIMARY KEY (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_message_images_described
    ON message_images(file_unique_id) WHERE description IS NOT NULL;

-- Private mode (/private): scope 'user' = a user in every chat, 'chat' = everybody in a chat
CREATE TABLE IF NOT EXISTS privacy_settings (
    scope VARCHAR(10) NOT NULL CHECK (scope IN ('user', 'chat')),
    target_id BIGINT NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    PRIMARY KEY (scope, target_id)
);

-- Topics the bot follows for a chat (modules/follow.py). known_facts is what the chat has already
-- been told, so that a check reports only what is new. Not mirrored to D1.
CREATE TABLE IF NOT EXISTS follows (
    id BIGSERIAL PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    thread_id BIGINT,
    kind VARCHAR(10) NOT NULL CHECK (kind IN ('news', 'event')),
    topic TEXT NOT NULL,
    query TEXT NOT NULL,
    known_facts TEXT NOT NULL DEFAULT '',
    duration_minutes INTEGER NOT NULL,
    fixed_term BOOLEAN NOT NULL DEFAULT FALSE,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    failures SMALLINT NOT NULL DEFAULT 0,
    started_at TIMESTAMP WITH TIME ZONE NOT NULL,
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
    next_check_at TIMESTAMP WITH TIME ZONE NOT NULL,
    last_update_at TIMESTAMP WITH TIME ZONE
);
CREATE INDEX IF NOT EXISTS idx_follows_due ON follows(next_check_at) WHERE active;
