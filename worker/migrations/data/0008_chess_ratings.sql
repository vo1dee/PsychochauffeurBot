-- Step 3: Glicko-2 ratings. Ratings are global (not per chat) and change only in rated games.
CREATE TABLE IF NOT EXISTS chess_players (
    user_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,               -- latest display name from a game
    rating REAL NOT NULL DEFAULT 1500,
    rd REAL NOT NULL DEFAULT 350,     -- rating deviation: high = provisional
    volatility REAL NOT NULL DEFAULT 0.06,
    rated_games INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- One row per player per rated game, for the rating graph.
CREATE TABLE IF NOT EXISTS chess_rating_history (
    game_id TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    rating_before REAL NOT NULL,
    rating_after REAL NOT NULL,
    rd_after REAL NOT NULL,
    played_at TEXT NOT NULL,
    PRIMARY KEY (game_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_chess_rating_history_user ON chess_rating_history(user_id, played_at);

-- Ratings applied to a game (filled when it ends; rating_applied guards against doing it twice).
ALTER TABLE chess_games ADD COLUMN white_rating_before REAL;
ALTER TABLE chess_games ADD COLUMN black_rating_before REAL;
ALTER TABLE chess_games ADD COLUMN white_delta REAL;
ALTER TABLE chess_games ADD COLUMN black_delta REAL;
ALTER TABLE chess_games ADD COLUMN rating_applied INTEGER NOT NULL DEFAULT 0;

-- Games played before ratings existed count as rated; they are rated in the order they finished
-- the first time the worker applies ratings.
UPDATE chess_games SET rated = 1;

-- Only one worker applies ratings at a time (Glicko updates read the previous rating).
CREATE TABLE IF NOT EXISTS chess_locks (
    name TEXT PRIMARY KEY,
    until TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chess_games_rating_queue ON chess_games(rating_applied, status, finished_at);
