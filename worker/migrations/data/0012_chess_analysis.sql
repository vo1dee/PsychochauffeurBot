-- Engine analysis of finished games, computed once in a player's browser (Stockfish) and shared:
-- the opponent and anyone else who opens the game sees it without running the engine again.
CREATE TABLE IF NOT EXISTS chess_analyses (
    game_id TEXT PRIMARY KEY REFERENCES chess_games(id),
    evals TEXT NOT NULL,             -- JSON: [{ cp, mate, best, bestSan }] per position, white's view
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
