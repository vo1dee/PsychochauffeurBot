-- Bot games: instead of picking 1..8 each time, every player has a bot level that moves with
-- results (win +1, loss -1, draw stays). Separate from the Glicko rating: bot games stay unrated.
CREATE TABLE IF NOT EXISTS chess_bot_levels (
    user_id INTEGER PRIMARY KEY,
    level INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);

-- Set when a finished bot game has moved the player's level (guards against doing it twice).
ALTER TABLE chess_games ADD COLUMN bot_ladder_applied INTEGER NOT NULL DEFAULT 0;

-- Bot games finished before the ladder existed don't move anyone's level.
UPDATE chess_games SET bot_ladder_applied = 1 WHERE mode = 'bot' AND status = 'finished';

-- Players who already played the bot start at the level of their latest bot game.
INSERT OR IGNORE INTO chess_bot_levels (user_id, level, updated_at)
SELECT user_id, bot_level, created_at FROM (
    SELECT CASE WHEN white_id = 0 THEN black_id ELSE white_id END AS user_id, bot_level, created_at,
           ROW_NUMBER() OVER (PARTITION BY CASE WHEN white_id = 0 THEN black_id ELSE white_id END ORDER BY created_at DESC) AS rn
    FROM chess_games WHERE mode = 'bot' AND bot_level IS NOT NULL
) WHERE rn = 1;
