-- Step 2: time per move. A player who does not move before turn_deadline loses on time
-- (a game is aborted instead if a side never made its first move).
-- per_move_secs NULL = no limit. reminder_sent is reset on every move.
ALTER TABLE chess_games ADD COLUMN per_move_secs INTEGER;
ALTER TABLE chess_games ADD COLUMN turn_deadline TEXT;
ALTER TABLE chess_games ADD COLUMN reminder_sent INTEGER NOT NULL DEFAULT 0;
-- Group title for private notifications ("your move in <chat>").
ALTER TABLE chess_games ADD COLUMN chat_title TEXT;

CREATE INDEX IF NOT EXISTS idx_chess_games_deadline ON chess_games(status, turn_deadline);
