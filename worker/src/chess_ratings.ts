// Ratings, profiles, history and leaderboards for chess (tables chess_players, chess_rating_history).
//
// Ratings are applied to finished rated games in the order they finished (applyPendingRatings),
// called when a game ends, by the bot's clock every 10 minutes, and before stats are read. Games
// from before ratings existed are rated the same way, so the first call backfills them.

import type { GameRow, GameSummary } from "./chess";
import { summarize } from "./chess";
import { DEFAULT_RATING, isProvisional, type Rating, ratingLabel, updateRating } from "./glicko";

export interface PlayerRow {
  user_id: number;
  name: string;
  rating: number;
  rd: number;
  volatility: number;
  rated_games: number;
}

const APPLY_BATCH = 50;
const LOCK_MS = 30_000;
const PROFILE_GAMES_LIMIT = 1000;
const HISTORY_PAGE = 20;

export async function loadPlayer(db: D1Database, userId: number): Promise<PlayerRow | null> {
  return db.prepare("SELECT user_id, name, rating, rd, volatility, rated_games FROM chess_players WHERE user_id = ?").bind(userId).first<PlayerRow>();
}

// ── Bot level ─────────────────────────────────────────────────────────
// A separate ladder for games against the bot (they stay unrated: the engine runs in the player's
// browser, so results could be faked). Win: next level, loss: previous one, draw: the same.

export const BOT_LEVELS = 8;
const BOT_START_LEVEL = 3;
// Rating thresholds for the first bot level of a player who has rated games: below 900 → 1, … 2100+ → 8.
const BOT_LEVEL_RATINGS = [900, 1100, 1300, 1500, 1700, 1900, 2100];

function clampLevel(level: number): number {
  return Math.min(BOT_LEVELS, Math.max(1, Math.round(level)));
}

export async function botLevel(db: D1Database, userId: number): Promise<number> {
  const row = await db.prepare("SELECT level FROM chess_bot_levels WHERE user_id = ?").bind(userId).first<{ level: number }>();
  if (row) return clampLevel(row.level);
  const player = await loadPlayer(db, userId);
  if (!player || player.rated_games === 0) return BOT_START_LEVEL;
  return 1 + BOT_LEVEL_RATINGS.filter((threshold) => player.rating >= threshold).length;
}

// Moves the player's bot level after a finished bot game; does nothing for other games, aborted
// games and games already counted. Returns the new level, or null when nothing changed.
export async function applyBotLadder(db: D1Database, game: GameRow): Promise<number | null> {
  if (game.mode !== "bot" || game.status !== "finished" || game.bot_ladder_applied || !game.bot_level) return null;
  const claim = await db.prepare("UPDATE chess_games SET bot_ladder_applied = 1 WHERE id = ? AND bot_ladder_applied = 0").bind(game.id).run();
  if (!claim.meta.changes) return null;
  const humanId = game.white_id === 0 ? game.black_id : game.white_id;
  const outcome = summarize(game, humanId).outcome;
  if (outcome !== "win" && outcome !== "loss" && outcome !== "draw") return null;
  const level = clampLevel(game.bot_level + (outcome === "win" ? 1 : outcome === "loss" ? -1 : 0));
  await db.prepare(`INSERT INTO chess_bot_levels (user_id, level, updated_at) VALUES (?, ?, ?)
    ON CONFLICT(user_id) DO UPDATE SET level = excluded.level, updated_at = excluded.updated_at`)
    .bind(humanId, level, new Date().toISOString()).run();
  return level;
}

function asRating(player: PlayerRow | null): Rating {
  return player ? { rating: player.rating, rd: player.rd, volatility: player.volatility } : DEFAULT_RATING;
}

// Current ratings of both players, for a new game's card.
export async function currentRatings(db: D1Database, whiteId: number, blackId: number): Promise<{ white: number; black: number }> {
  const [white, black] = await Promise.all([loadPlayer(db, whiteId), loadPlayer(db, blackId)]);
  return { white: asRating(white).rating, black: asRating(black).rating };
}

// Applies ratings to finished rated games that don't have them yet, oldest first.
// Returns the ids of the games it rated.
export async function applyPendingRatings(db: D1Database): Promise<string[]> {
  // Two runs at once could both read a player's old rating and lose one update, so runs take a
  // short lock; a run that finds it taken skips (the holder or the next clock run rates the game).
  const now = new Date();
  const until = new Date(now.getTime() + LOCK_MS).toISOString();
  await db.prepare("INSERT OR IGNORE INTO chess_locks (name, until) VALUES ('ratings', '')").run();
  const lock = await db.prepare("UPDATE chess_locks SET until = ? WHERE name = 'ratings' AND until < ?").bind(until, now.toISOString()).run();
  if (!lock.meta.changes) return [];
  try {
    return await applyLocked(db);
  } finally {
    await db.prepare("UPDATE chess_locks SET until = '' WHERE name = 'ratings' AND until = ?").bind(until).run();
  }
}

async function applyLocked(db: D1Database): Promise<string[]> {
  const pending = await db.prepare(`SELECT * FROM chess_games WHERE rating_applied = 0 AND status = 'finished' AND rated = 1
    AND result IS NOT NULL ORDER BY finished_at LIMIT ?`).bind(APPLY_BATCH).all<GameRow>();
  const done: string[] = [];
  for (const game of pending.results) {
    // Claim the game first so two callers never rate it twice.
    const claim = await db.prepare("UPDATE chess_games SET rating_applied = 1 WHERE id = ? AND rating_applied = 0").bind(game.id).run();
    if (!claim.meta.changes) continue;
    await rateGame(db, game);
    done.push(game.id);
  }
  return done;
}

async function rateGame(db: D1Database, game: GameRow): Promise<void> {
  const [whitePlayer, blackPlayer] = await Promise.all([loadPlayer(db, game.white_id), loadPlayer(db, game.black_id)]);
  const white = asRating(whitePlayer);
  const black = asRating(blackPlayer);
  const whiteScore = game.result === "1-0" ? 1 : game.result === "0-1" ? 0 : 0.5;
  const newWhite = updateRating(white, black, whiteScore);
  const newBlack = updateRating(black, white, 1 - whiteScore);
  const now = new Date().toISOString();
  const playedAt = game.finished_at ?? now;
  const upsert = `INSERT INTO chess_players (user_id, name, rating, rd, volatility, rated_games, created_at, updated_at)
    VALUES (?, ?, ?, ?, ?, 1, ?, ?) ON CONFLICT(user_id) DO UPDATE SET name = excluded.name, rating = excluded.rating, rd = excluded.rd,
    volatility = excluded.volatility, rated_games = chess_players.rated_games + 1, updated_at = excluded.updated_at`;
  await db.batch([
    db.prepare(upsert).bind(game.white_id, game.white_name, newWhite.rating, newWhite.rd, newWhite.volatility, now, now),
    db.prepare(upsert).bind(game.black_id, game.black_name, newBlack.rating, newBlack.rd, newBlack.volatility, now, now),
    db.prepare(`INSERT OR REPLACE INTO chess_rating_history (game_id, user_id, rating_before, rating_after, rd_after, played_at)
      VALUES (?, ?, ?, ?, ?, ?), (?, ?, ?, ?, ?, ?)`).bind(
      game.id, game.white_id, white.rating, newWhite.rating, newWhite.rd, playedAt,
      game.id, game.black_id, black.rating, newBlack.rating, newBlack.rd, playedAt),
    db.prepare(`UPDATE chess_games SET white_rating_before = ?, black_rating_before = ?, white_delta = ?, black_delta = ? WHERE id = ?`)
      .bind(white.rating, black.rating, newWhite.rating - white.rating, newBlack.rating - black.rating, game.id),
  ]);
}

// ── Profile ──────────────────────────────────────────────────────────────────

interface Record3 { wins: number; losses: number; draws: number }

function emptyRecord(): Record3 {
  return { wins: 0, losses: 0, draws: 0 };
}

function add(record: Record3, outcome: GameSummary["outcome"]): void {
  if (outcome === "win") record.wins++;
  else if (outcome === "loss") record.losses++;
  else if (outcome === "draw") record.draws++;
}

export async function profile(db: D1Database, userId: number) {
  await applyPendingRatings(db);
  const player = await loadPlayer(db, userId);
  const games = await db.prepare(`SELECT * FROM chess_games WHERE (white_id = ? OR black_id = ?) AND status = 'finished' AND result IS NOT NULL
    AND mode != 'bot' ORDER BY finished_at DESC LIMIT ?`).bind(userId, userId, PROFILE_GAMES_LIMIT).all<GameRow>();
  const history = await db.prepare("SELECT rating_after, played_at FROM chess_rating_history WHERE user_id = ? ORDER BY played_at")
    .bind(userId).all<{ rating_after: number; played_at: string }>();
  const active = await db.prepare("SELECT COUNT(*) AS n FROM chess_games WHERE (white_id = ? OR black_id = ?) AND status = 'active' AND mode != 'bot'")
    .bind(userId, userId).first<{ n: number }>();

  const total = emptyRecord();
  const asWhite = emptyRecord();
  const asBlack = emptyRecord();
  const opponents = new Map<number, Record3 & { id: number; name: string; last: string }>();
  let name: string | null = player?.name ?? null;
  const summaries = games.results.map((game) => summarize(game, userId));
  games.results.forEach((game, i) => {
    const s = summaries[i];
    if (!name) name = s.color === "w" ? game.white_name : game.black_name;
    add(total, s.outcome);
    add(s.color === "w" ? asWhite : asBlack, s.outcome);
    const opponentId = s.color === "w" ? game.black_id : game.white_id;
    const entry = opponents.get(opponentId) ?? { id: opponentId, name: s.opponent_name, last: game.finished_at ?? "", ...emptyRecord() };
    add(entry, s.outcome);
    opponents.set(opponentId, entry);
  });

  // Current streak: same outcome in a row, newest first.
  let streak: { outcome: "win" | "loss" | "draw"; count: number } | null = null;
  for (const s of summaries) {
    if (s.outcome !== "win" && s.outcome !== "loss" && s.outcome !== "draw") continue;
    if (!streak) streak = { outcome: s.outcome, count: 1 };
    else if (streak.outcome === s.outcome) streak.count++;
    else break;
  }

  const rating = asRating(player);
  const level = await botLevel(db, userId);
  return {
    user_id: userId,
    name: name ?? "Гравець",
    rating: Math.round(rating.rating),
    rd: Math.round(rating.rd),
    provisional: isProvisional(rating.rd),
    rating_label: ratingLabel(rating.rating, rating.rd),
    rated_games: player?.rated_games ?? 0,
    bot_level: level,
    games: total.wins + total.losses + total.draws,
    active_games: active?.n ?? 0,
    ...total,
    as_white: asWhite,
    as_black: asBlack,
    streak,
    best_rating: history.results.length ? Math.round(Math.max(...history.results.map((h) => h.rating_after))) : null,
    rating_history: history.results.map((h) => ({ rating: Math.round(h.rating_after), at: h.played_at })),
    opponents: Array.from(opponents.values())
      .sort((a, b) => (b.wins + b.losses + b.draws) - (a.wins + a.losses + a.draws) || b.last.localeCompare(a.last))
      .slice(0, 10)
      .map(({ last: _last, ...rest }) => rest),
  };
}

// Finished games of a player, newest first; `before` is the finished_at of the last game shown.
export async function history(db: D1Database, userId: number, before: string | null) {
  const rows = await db.prepare(`SELECT * FROM chess_games WHERE (white_id = ? OR black_id = ?) AND status = 'finished'
    AND (? IS NULL OR finished_at < ?) ORDER BY finished_at DESC LIMIT ?`).bind(userId, userId, before, before, HISTORY_PAGE + 1).all<GameRow>();
  const page = rows.results.slice(0, HISTORY_PAGE);
  return {
    games: page.map((game) => summarize(game, userId)),
    next_before: rows.results.length > HISTORY_PAGE ? page.at(-1)?.finished_at ?? null : null,
  };
}

// Players who finished a rated game in this chat, best rating first.
export async function leaderboard(db: D1Database, chatId: number, limit = 10) {
  await applyPendingRatings(db);
  const rows = await db.prepare(`SELECT p.user_id, p.name, p.rating, p.rd, COUNT(g.id) AS games FROM chess_players p
    JOIN chess_games g ON (g.white_id = p.user_id OR g.black_id = p.user_id)
    WHERE g.chat_id = ? AND g.status = 'finished' AND g.rated = 1 AND g.result IS NOT NULL
    GROUP BY p.user_id ORDER BY p.rating DESC LIMIT ?`).bind(chatId, limit).all<{ user_id: number; name: string; rating: number; rd: number; games: number }>();
  return {
    players: rows.results.map((row) => ({
      user_id: row.user_id, name: row.name, rating: Math.round(row.rating), rating_label: ratingLabel(row.rating, row.rd),
      provisional: isProvisional(row.rd), games: row.games,
    })),
  };
}
