-- Step 4: games against the bot and cross-chat random opponents.
-- mode: 'chat' (a challenge in a group), 'random' (paired from the queue, no group), 'bot'.
ALTER TABLE chess_games ADD COLUMN mode TEXT NOT NULL DEFAULT 'chat';
-- 1..8 for games against the bot (its side has user id 0; the engine runs in the player's browser).
ALTER TABLE chess_games ADD COLUMN bot_level INTEGER;

-- Players waiting for a random opponent from any chat.
CREATE TABLE IF NOT EXISTS chess_queue (
    user_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    rating REAL NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chess_queue_expires ON chess_queue(expires_at);
