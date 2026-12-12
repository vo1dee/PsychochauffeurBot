-- Chess games played in group chats (/chess). The worker owns this data:
-- the bot creates a game when a challenge is accepted, the Mini App plays moves.
CREATE TABLE IF NOT EXISTS chess_games (
    id TEXT PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    card_message_id INTEGER,          -- the chat message the worker edits after every move
    app_link TEXT,                    -- t.me/<bot>/<app> link, the card's "open board" button
    white_id INTEGER NOT NULL,
    black_id INTEGER NOT NULL,
    white_name TEXT NOT NULL,
    black_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'finished')),
    result TEXT CHECK (result IN ('1-0', '0-1', '1/2-1/2')),
    termination TEXT,                 -- checkmate|resign|stalemate|repetition|fifty_moves|insufficient_material|agreement
    fen TEXT NOT NULL,
    ply INTEGER NOT NULL DEFAULT 0,   -- half-moves played; a move must name the ply it expects
    last_san TEXT,
    draw_offer_by INTEGER,
    rated INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_chess_games_white ON chess_games(white_id, status);
CREATE INDEX IF NOT EXISTS idx_chess_games_black ON chess_games(black_id, status);
CREATE INDEX IF NOT EXISTS idx_chess_games_chat ON chess_games(chat_id, status);

-- One row per half-move. The primary key is the guard against two moves at once:
-- a second move for the same ply fails to insert and its whole batch is rolled back.
CREATE TABLE IF NOT EXISTS chess_moves (
    game_id TEXT NOT NULL,
    ply INTEGER NOT NULL,             -- 1 = white's first move
    uci TEXT NOT NULL,
    san TEXT NOT NULL,
    fen_after TEXT NOT NULL,
    played_by INTEGER NOT NULL,
    played_at TEXT NOT NULL,
    PRIMARY KEY (game_id, ply)
);
