-- AI review of an analysed game (chess_review.ts): summary, turning point and tips, as JSON.
-- review_started_at claims the review while the model writes it, so it is asked only once.
ALTER TABLE chess_analyses ADD COLUMN review TEXT;
ALTER TABLE chess_analyses ADD COLUMN review_started_at TEXT;
