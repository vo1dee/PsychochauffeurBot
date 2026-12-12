// Game modes beyond group challenges:
// - Bot games: casual, no time limit; the bot's side has user id 0 (BOT_ID). The engine (Stockfish)
//   runs in the player's browser, which posts the bot's moves with as_bot (see handleChess). A player
//   could fake them, but bot games are unrated and only affect their own history.
// - Random opponents from any chat: a queue (chess_queue). Seeking pairs you with the waiting player
//   closest in rating, within a window that widens the longer they wait; otherwise you wait up to 24 h.
//   Random games are rated, 1 day per move, have no group card, and are announced privately.

import type { GameRow } from "./chess";
import { ChessError, createGame, loadGame } from "./chess";
import { loadPlayer } from "./chess_ratings";
import { botApi, escapeHtml } from "./chess_telegram";
import { DEFAULT_RATING } from "./glicko";

export const BOT_ID = 0;
export const BOT_LEVELS = 8;
export const MAX_BOT_GAMES = 3;
const RANDOM_PER_MOVE_SECS = 86400;
const QUEUE_TTL_MS = 24 * 3600 * 1000;
// Rating window: ±150 at once, +50 per hour the waiting player has waited, at most ±600.
const WINDOW_BASE = 150;
const WINDOW_PER_HOUR = 50;
const WINDOW_MAX = 600;

export function botName(level: number): string {
  return `🤖 Бот · рівень ${level}`;
}

// Mini App link for new games that are not created from a group card: the newest one any game used.
async function appLink(db: D1Database): Promise<string | null> {
  const row = await db.prepare("SELECT app_link FROM chess_games WHERE app_link IS NOT NULL ORDER BY created_at DESC LIMIT 1")
    .first<{ app_link: string }>();
  return row?.app_link ?? null;
}

export async function createBotGame(db: D1Database, userId: number, userName: string, body: Record<string, unknown>): Promise<GameRow> {
  const level = typeof body.level === "number" && Number.isInteger(body.level) ? body.level : 0;
  if (level < 1 || level > BOT_LEVELS) throw new ChessError(`level must be 1..${BOT_LEVELS}`);
  const active = await db.prepare("SELECT COUNT(*) AS n FROM chess_games WHERE mode = 'bot' AND status = 'active' AND (white_id = ? OR black_id = ?)")
    .bind(userId, userId).first<{ n: number }>();
  if ((active?.n ?? 0) >= MAX_BOT_GAMES) throw new ChessError(`Не більше ${MAX_BOT_GAMES} партій з ботом одночасно. Заверши одну з них.`, 409);
  const color = body.color === "w" || body.color === "b" ? body.color : Math.random() < 0.5 ? "w" : "b";
  const human = { id: userId, name: userName };
  const bot = { id: BOT_ID, name: botName(level) };
  const [white, black] = color === "w" ? [human, bot] : [bot, human];
  const game = await createGame(db, {
    chat_id: 0, white_id: white.id, black_id: black.id, white_name: white.name, black_name: black.name,
    rated: false, app_link: await appLink(db),
  }, { allowBot: true });
  await db.prepare("UPDATE chess_games SET mode = 'bot', bot_level = ? WHERE id = ?").bind(level, game.id).run();
  return (await loadGame(db, game.id)) ?? game;
}

export function botColor(game: GameRow): "w" | "b" | null {
  if (game.mode !== "bot") return null;
  return game.white_id === BOT_ID ? "w" : "b";
}

// ── Random opponents ─────────────────────────────────────────────────────────

export interface QueueRow { user_id: number; name: string; rating: number; created_at: string; expires_at: string }

function windowFor(entry: QueueRow, now: number): number {
  const hours = Math.max(0, (now - Date.parse(entry.created_at)) / 3600000);
  return Math.min(WINDOW_MAX, WINDOW_BASE + WINDOW_PER_HOUR * hours);
}

export async function queueStatus(db: D1Database, userId: number): Promise<{ since: string; expires_at: string } | null> {
  const row = await db.prepare("SELECT created_at, expires_at FROM chess_queue WHERE user_id = ? AND expires_at > ?")
    .bind(userId, new Date().toISOString()).first<{ created_at: string; expires_at: string }>();
  return row ? { since: row.created_at, expires_at: row.expires_at } : null;
}

export type SeekResult = { status: "matched"; game: GameRow } | { status: "waiting"; since: string; expires_at: string; waiting: number };

// Pairs the player with someone waiting, or puts them in the queue.
export async function seek(db: D1Database, userId: number, userName: string): Promise<SeekResult> {
  const now = new Date();
  const iso = now.toISOString();
  const name = userName.trim().slice(0, 64) || "Гравець";
  const rating = (await loadPlayer(db, userId))?.rating ?? DEFAULT_RATING.rating;
  // Already in a random game with someone waiting? Pairing again is fine (several games at once).
  const waiting = await db.prepare("SELECT * FROM chess_queue WHERE user_id != ? AND expires_at > ? ORDER BY created_at")
    .bind(userId, iso).all<QueueRow>();
  const candidates = waiting.results
    .filter((entry) => Math.abs(entry.rating - rating) <= windowFor(entry, now.getTime()))
    .sort((a, b) => Math.abs(a.rating - rating) - Math.abs(b.rating - rating));
  for (const opponent of candidates) {
    // Claim the waiting player; a parallel seek that got there first leaves nothing to delete.
    const claim = await db.prepare("DELETE FROM chess_queue WHERE user_id = ? AND created_at = ?").bind(opponent.user_id, opponent.created_at).run();
    if (!claim.meta.changes) continue;
    await db.prepare("DELETE FROM chess_queue WHERE user_id = ?").bind(userId).run();
    const me = { id: userId, name };
    const them = { id: opponent.user_id, name: opponent.name };
    const [white, black] = Math.random() < 0.5 ? [me, them] : [them, me];
    const game = await createGame(db, {
      chat_id: 0, white_id: white.id, black_id: black.id, white_name: white.name, black_name: black.name,
      per_move_secs: RANDOM_PER_MOVE_SECS, rated: true, app_link: await appLink(db),
    });
    await db.prepare("UPDATE chess_games SET mode = 'random' WHERE id = ?").bind(game.id).run();
    return { status: "matched", game: (await loadGame(db, game.id)) ?? game };
  }
  const expires = new Date(now.getTime() + QUEUE_TTL_MS).toISOString();
  await db.prepare(`INSERT INTO chess_queue (user_id, name, rating, created_at, expires_at) VALUES (?, ?, ?, ?, ?)
    ON CONFLICT(user_id) DO UPDATE SET name = excluded.name, rating = excluded.rating`).bind(userId, name, rating, iso, expires).run();
  const row = await queueStatus(db, userId);
  const others = waiting.results.length;
  return { status: "waiting", since: row?.since ?? iso, expires_at: row?.expires_at ?? expires, waiting: others };
}

export async function cancelSeek(db: D1Database, userId: number): Promise<boolean> {
  const result = await db.prepare("DELETE FROM chess_queue WHERE user_id = ?").bind(userId).run();
  return result.meta.changes > 0;
}

// Drops expired queue entries and tells those players nobody was found.
export async function expireQueue(db: D1Database, token: string | undefined): Promise<number> {
  const iso = new Date().toISOString();
  const expired = await db.prepare("SELECT * FROM chess_queue WHERE expires_at <= ? LIMIT 50").bind(iso).all<QueueRow>();
  let count = 0;
  for (const entry of expired.results) {
    const removed = await db.prepare("DELETE FROM chess_queue WHERE user_id = ? AND expires_at = ?").bind(entry.user_id, entry.expires_at).run();
    if (!removed.meta.changes) continue;
    count++;
    if (token) {
      await botApi(token, "sendMessage", {
        chat_id: entry.user_id,
        text: `🌍 За добу не знайшлося суперника, ${escapeHtml(entry.name)}. Спробуй ще раз пізніше або зіграй з ботом.`,
        parse_mode: "HTML",
      });
    }
  }
  return count;
}
