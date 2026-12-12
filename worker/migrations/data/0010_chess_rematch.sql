-- Step 5: rematches. On a finished game: who offered one, and the new game once accepted.
ALTER TABLE chess_games ADD COLUMN rematch_offer_by INTEGER;
ALTER TABLE chess_games ADD COLUMN rematch_game_id TEXT;
-- On the new game: the game it is a rematch of.
ALTER TABLE chess_games ADD COLUMN rematch_of TEXT;
