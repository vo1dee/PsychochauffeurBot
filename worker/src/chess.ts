// Chess games for group chats (/chess).
//
// The worker owns the games (tables chess_games, chess_moves): it checks every move with
// chess.js, stores it, edits the game's card in the chat and messages the players privately
// (chess_telegram.ts).
// - The bot creates a game when a challenge is accepted: POST /v1/chess/create (bearer token).
// - The Mini App (GET /chess) plays: POST /chess/api/{game,move,resign,draw,abort}, stores engine
//   analysis of finished games: POST /chess/api/analysis (chess_analysis.ts), asks an LLM to review
//   an analysed game: POST /chess/api/review (chess_review.ts), and lists the
//   player's games: POST /chess/api/games; all authenticated by Telegram initData.
// - The bot lists a player's games for /chess: POST /v1/chess/games.
// - Ratings (chess_ratings.ts): profile, history and leaderboard via POST /chess/api/{profile,history}
//   and POST /v1/chess/{stats,top}.
// - The bot calls POST /v1/chess/clock every 10 minutes (runChessClock): it ends games whose time
//   ran out and sends reminders. (Not a Cloudflare cron trigger: the free plan allows 5 per
//   account and they are taken.) A game opened after its deadline is settled on the spot as well.

import { Chess } from "chess.js";
import { loadAnalysis, saveAnalysis } from "./chess_analysis";
import { CHESS_PAGE } from "./chess_page";
import { aiConfigured, createReview, loadReview } from "./chess_review";
import { applyBotLadder, applyPendingRatings, botLevel, currentRatings, history as gameHistory, leaderboard, profile } from "./chess_ratings";
import { BOT_ID, botColor, cancelSeek, createBotGame, expireQueue, queueStatus, rematch, seek } from "./chess_modes";
import { announce, announcePrivate, type ChessEvent, TERMINATION_LABELS, timeControlLabel, turnOf, updateCard } from "./chess_telegram";
import { authenticate, type WebAppEnv } from "./webapp";

type Color = "w" | "b";
type Result = "1-0" | "0-1" | "1/2-1/2";

export interface GameRow {
  id: string;
  chat_id: number;
  chat_title: string | null;
  card_message_id: number | null;
  app_link: string | null;
  white_id: number;
  black_id: number;
  white_name: string;
  black_name: string;
  status: "active" | "finished";
  result: Result | null;           // null on a finished game = aborted
  termination: string | null;
  fen: string;
  ply: number;
  last_san: string | null;
  draw_offer_by: number | null;
  per_move_secs: number | null;    // null = no time limit
  turn_deadline: string | null;
  reminder_sent: number;
  rated: number;                   // 1 = the result changes ratings
  white_rating_before: number | null;
  black_rating_before: number | null;
  white_delta: number | null;      // set when ratings are applied after the game
  black_delta: number | null;
  rating_applied: number;
  mode: "chat" | "random" | "bot";
  bot_level: number | null;
  bot_ladder_applied: number;      // 1 = this bot game has moved the player's bot level
  rematch_offer_by: number | null;
  rematch_game_id: string | null;  // 'pending' while being created
  rematch_of: string | null;
  created_at: string;
  updated_at: string;
  finished_at: string | null;
}

interface MoveRow {
  ply: number;
  uci: string;
  san: string;
}

const MAX_NAME_LENGTH = 64;
const MAX_TITLE_LENGTH = 128;
const MIN_PER_MOVE_SECS = 3600;
const MAX_PER_MOVE_SECS = 14 * 86400;
const REMINDER_FRACTION = 0.2;     // remind the player when 20% of their time is left
const CLOCK_BATCH = 50;
const UCI_PATTERN = /^[a-h][1-8][a-h][1-8][qrbn]?$/;

export class ChessError extends Error {
  constructor(message: string, readonly status = 400) {
    super(message);
  }
}

function newGameId(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(8));
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

function cleanName(value: unknown, field: string): string {
  if (typeof value !== "string" || !value.trim()) throw new ChessError(`${field} must be a non-empty string`);
  return value.trim().slice(0, MAX_NAME_LENGTH);
}

function positiveInteger(value: unknown, field: string): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value <= 0) throw new ChessError(`${field} must be a positive integer`);
  return value;
}

function deadlineAfter(now: Date, perMoveSecs: number | null): string | null {
  return perMoveSecs ? new Date(now.getTime() + perMoveSecs * 1000).toISOString() : null;
}

export function colorOf(game: GameRow, userId: number): Color | null {
  if (userId === game.white_id) return "w";
  if (userId === game.black_id) return "b";
  return null;
}

// The final state after a move, or null while the game goes on.
export function gameOutcome(chess: Chess): { result: Result; termination: string } | null {
  if (chess.isCheckmate()) return { result: chess.turn() === "w" ? "0-1" : "1-0", termination: "checkmate" };
  if (chess.isStalemate()) return { result: "1/2-1/2", termination: "stalemate" };
  if (chess.isInsufficientMaterial()) return { result: "1/2-1/2", termination: "insufficient_material" };
  if (chess.isThreefoldRepetition()) return { result: "1/2-1/2", termination: "repetition" };
  if (chess.isDrawByFiftyMoves()) return { result: "1/2-1/2", termination: "fifty_moves" };
  return null;
}

// Whether a side has anything to mate with: more than a lone king, or a king and one minor piece.
export function canMate(fen: string, color: Color): boolean {
  const pieces = fen.split(" ")[0].split("").filter((ch) => /[a-zA-Z]/.test(ch) && (ch === ch.toUpperCase()) === (color === "w"));
  const others = pieces.map((ch) => ch.toLowerCase()).filter((ch) => ch !== "k");
  if (others.length === 0) return false;
  return !(others.length === 1 && (others[0] === "b" || others[0] === "n"));
}

// What happens when the side to move runs out of time: an abort while a side has not made its
// first move yet, otherwise a loss (a draw if the opponent has nothing to mate with).
export function timeoutOutcome(game: GameRow): { result: Result | null; termination: string } {
  if (game.ply < 2) return { result: null, termination: "abort" };
  const loser = turnOf(game.fen);
  const winner: Color = loser === "w" ? "b" : "w";
  if (!canMate(game.fen, winner)) return { result: "1/2-1/2", termination: "timeout_insufficient" };
  return { result: winner === "w" ? "1-0" : "0-1", termination: "timeout" };
}

// Replays the stored moves so threefold repetition sees the whole history.
export function replay(moves: MoveRow[]): Chess {
  const chess = new Chess();
  for (const move of moves) chess.move({ from: move.uci.slice(0, 2), to: move.uci.slice(2, 4), promotion: move.uci[4] });
  return chess;
}

export async function loadGame(db: D1Database, id: string): Promise<GameRow | null> {
  return db.prepare("SELECT * FROM chess_games WHERE id = ?").bind(id).first<GameRow>();
}

async function loadMoves(db: D1Database, id: string): Promise<MoveRow[]> {
  const result = await db.prepare("SELECT ply, uci, san FROM chess_moves WHERE game_id = ? ORDER BY ply").bind(id).all<MoveRow>();
  return result.results;
}

export async function createGame(db: D1Database, body: Record<string, unknown>, options: { allowBot?: boolean } = {}): Promise<GameRow> {
  const playerId = (value: unknown, field: string) => (options.allowBot && value === BOT_ID ? BOT_ID : positiveInteger(value, field));
  const whiteId = playerId(body.white_id, "white_id");
  const blackId = playerId(body.black_id, "black_id");
  if (whiteId === blackId) throw new ChessError("white_id and black_id must differ");
  if (typeof body.chat_id !== "number" || !Number.isSafeInteger(body.chat_id)) throw new ChessError("chat_id must be an integer");
  const cardMessageId = body.card_message_id === undefined || body.card_message_id === null ? null : positiveInteger(body.card_message_id, "card_message_id");
  let perMoveSecs: number | null = null;
  if (body.per_move_secs !== undefined && body.per_move_secs !== null) {
    perMoveSecs = positiveInteger(body.per_move_secs, "per_move_secs");
    if (perMoveSecs < MIN_PER_MOVE_SECS || perMoveSecs > MAX_PER_MOVE_SECS) throw new ChessError("per_move_secs must be between 1 hour and 14 days");
  }
  const appLink = typeof body.app_link === "string" && body.app_link.startsWith("https://t.me/") ? body.app_link : null;
  const chatTitle = typeof body.chat_title === "string" && body.chat_title.trim() ? body.chat_title.trim().slice(0, MAX_TITLE_LENGTH) : null;
  const rated = body.rated === undefined ? true : body.rated === true;
  const ratings = await currentRatings(db, whiteId, blackId);
  const now = new Date();
  const iso = now.toISOString();
  const game: GameRow = {
    id: newGameId(), chat_id: body.chat_id, chat_title: chatTitle, card_message_id: cardMessageId, app_link: appLink,
    white_id: whiteId, black_id: blackId, white_name: cleanName(body.white_name, "white_name"), black_name: cleanName(body.black_name, "black_name"),
    status: "active", result: null, termination: null, fen: new Chess().fen(), ply: 0, last_san: null, draw_offer_by: null,
    per_move_secs: perMoveSecs, turn_deadline: deadlineAfter(now, perMoveSecs), reminder_sent: 0,
    rated: rated ? 1 : 0, white_rating_before: ratings.white, black_rating_before: ratings.black, white_delta: null, black_delta: null,
    rating_applied: 0, mode: "chat", bot_level: null, bot_ladder_applied: 0, rematch_offer_by: null, rematch_game_id: null, rematch_of: null, created_at: iso, updated_at: iso, finished_at: null,
  };
  await db.prepare(`INSERT INTO chess_games (id, chat_id, chat_title, card_message_id, app_link, white_id, black_id, white_name, black_name, fen,
    per_move_secs, turn_deadline, rated, white_rating_before, black_rating_before, created_at, updated_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`).bind(
    game.id, game.chat_id, game.chat_title, game.card_message_id, game.app_link, game.white_id, game.black_id,
    game.white_name, game.black_name, game.fen, game.per_move_secs, game.turn_deadline, game.rated,
    game.white_rating_before, game.black_rating_before, iso, iso).run();
  return game;
}

function isOverdue(game: GameRow, now: Date): boolean {
  return game.status === "active" && game.turn_deadline !== null && Date.parse(game.turn_deadline) <= now.getTime();
}

// Ends a game whose time ran out. Returns true when this call ended it (a move or another
// settle that got there first leaves it alone: the update needs the same ply, still active).
export async function settleTimeout(db: D1Database, game: GameRow, now = new Date()): Promise<boolean> {
  if (!isOverdue(game, now)) return false;
  const outcome = timeoutOutcome(game);
  const iso = now.toISOString();
  const update = await db.prepare(`UPDATE chess_games SET status = 'finished', result = ?, termination = ?, draw_offer_by = NULL,
    turn_deadline = NULL, updated_at = ?, finished_at = ? WHERE id = ? AND ply = ? AND status = 'active'`)
    .bind(outcome.result, outcome.termination, iso, iso, game.id, game.ply).run();
  return update.meta.changes > 0;
}

export async function playMove(db: D1Database, game: GameRow, userId: number, expectedPly: number, uci: string): Promise<void> {
  if (game.status !== "active") throw new ChessError("Партію завершено", 409);
  const color = colorOf(game, userId);
  if (!color) throw new ChessError("Ви не граєте в цій партії", 403);
  if (expectedPly !== game.ply) throw new ChessError("Позиція змінилася, оновіть дошку", 409);
  if (turnOf(game.fen) !== color) throw new ChessError("Зараз не ваш хід", 409);
  if (!UCI_PATTERN.test(uci)) throw new ChessError("Неправильний формат ходу");

  const chess = replay(await loadMoves(db, game.id));
  let san: string;
  try {
    san = chess.move({ from: uci.slice(0, 2), to: uci.slice(2, 4), promotion: uci[4] }).san;
  } catch {
    throw new ChessError("Неможливий хід");
  }
  const outcome = gameOutcome(chess);
  const now = new Date();
  const iso = now.toISOString();
  const ply = game.ply + 1;
  // The insert only happens while the game is still at the expected ply; two moves at
  // once cannot both land, and the update below runs in the same transaction.
  const [inserted] = await db.batch([
    db.prepare(`INSERT INTO chess_moves (game_id, ply, uci, san, fen_after, played_by, played_at)
      SELECT ?, ?, ?, ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM chess_games WHERE id = ? AND ply = ? AND status = 'active')`)
      .bind(game.id, ply, uci, san, chess.fen(), userId, iso, game.id, game.ply),
    db.prepare(`UPDATE chess_games SET fen = ?, ply = ?, last_san = ?, draw_offer_by = NULL, status = ?, result = ?, termination = ?,
      turn_deadline = ?, reminder_sent = 0, updated_at = ?, finished_at = ? WHERE id = ? AND ply = ? AND status = 'active'`)
      .bind(chess.fen(), ply, san, outcome ? "finished" : "active", outcome?.result ?? null, outcome?.termination ?? null,
        outcome ? null : deadlineAfter(now, game.per_move_secs), iso, outcome ? iso : null, game.id, game.ply),
  ]);
  if (!inserted.meta.changes) throw new ChessError("Позиція змінилася, оновіть дошку", 409);
}

export async function resign(db: D1Database, game: GameRow, userId: number): Promise<void> {
  const color = colorOf(game, userId);
  if (!color) throw new ChessError("Ви не граєте в цій партії", 403);
  const now = new Date().toISOString();
  const update = await db.prepare(`UPDATE chess_games SET status = 'finished', result = ?, termination = 'resign', draw_offer_by = NULL,
    turn_deadline = NULL, updated_at = ?, finished_at = ? WHERE id = ? AND status = 'active'`).bind(color === "w" ? "0-1" : "1-0", now, now, game.id).run();
  if (!update.meta.changes) throw new ChessError("Партію завершено", 409);
}

// Either player may call the game off while a side has not made its first move yet.
export async function abort(db: D1Database, game: GameRow, userId: number): Promise<void> {
  if (!colorOf(game, userId)) throw new ChessError("Ви не граєте в цій партії", 403);
  if (game.ply >= 2) throw new ChessError("Скасувати можна лише до першого ходу обох гравців", 409);
  const now = new Date().toISOString();
  const update = await db.prepare(`UPDATE chess_games SET status = 'finished', result = NULL, termination = 'abort', draw_offer_by = NULL,
    turn_deadline = NULL, updated_at = ?, finished_at = ? WHERE id = ? AND status = 'active' AND ply < 2`).bind(now, now, game.id).run();
  if (!update.meta.changes) throw new ChessError("Партію вже не можна скасувати", 409);
}

export async function draw(db: D1Database, game: GameRow, userId: number, action: unknown): Promise<ChessEvent> {
  const color = colorOf(game, userId);
  if (!color) throw new ChessError("Ви не граєте в цій партії", 403);
  if (game.status !== "active") throw new ChessError("Партію завершено", 409);
  if (game.mode === "bot") throw new ChessError("Бот не погоджується на нічию — грай до кінця або здавайся 🙂", 409);
  const opponentId = color === "w" ? game.black_id : game.white_id;
  const now = new Date().toISOString();
  let update: D1Result;
  let event: ChessEvent;
  if (action === "offer") {
    if (game.draw_offer_by === userId) throw new ChessError("Ви вже запропонували нічию", 409);
    update = await db.prepare("UPDATE chess_games SET draw_offer_by = ?, updated_at = ? WHERE id = ? AND status = 'active' AND draw_offer_by IS NULL")
      .bind(userId, now, game.id).run();
    event = "draw_offer";
  } else if (action === "accept") {
    update = await db.prepare(`UPDATE chess_games SET status = 'finished', result = '1/2-1/2', termination = 'agreement', draw_offer_by = NULL,
      turn_deadline = NULL, updated_at = ?, finished_at = ? WHERE id = ? AND status = 'active' AND draw_offer_by = ?`).bind(now, now, game.id, opponentId).run();
    event = "draw_accept";
  } else if (action === "decline") {
    update = await db.prepare("UPDATE chess_games SET draw_offer_by = NULL, updated_at = ? WHERE id = ? AND status = 'active' AND draw_offer_by = ?")
      .bind(now, game.id, opponentId).run();
    event = "draw_decline";
  } else {
    throw new ChessError("action must be offer, accept or decline");
  }
  if (!update.meta.changes) throw new ChessError("Пропозиція вже неактуальна, оновіть дошку", 409);
  return event;
}

function roundOrNull(value: number | null): number | null {
  return value === null ? null : Math.round(value);
}

// What the Mini App needs to draw the board, for a player or a spectator.
export async function gameView(db: D1Database, game: GameRow, userId: number) {
  const moves = await loadMoves(db, game.id);
  const last = moves.at(-1);
  const you = colorOf(game, userId);
  return {
    id: game.id,
    white: { id: game.white_id, name: game.white_name, rating: roundOrNull(game.white_rating_before), delta: roundOrNull(game.white_delta) },
    black: { id: game.black_id, name: game.black_name, rating: roundOrNull(game.black_rating_before), delta: roundOrNull(game.black_delta) },
    rated: game.rated === 1,
    mode: game.mode ?? "chat",
    bot_level: game.bot_level ?? null,
    bot_color: botColor(game),
    // The player's bot level now (moved by this game once it finished), for "play again".
    next_bot_level: game.mode === "bot" && you ? await botLevel(db, userId) : null,
    rematch_offer_by: game.rematch_offer_by ?? null,
    rematch_game_id: game.rematch_game_id && game.rematch_game_id !== "pending" ? game.rematch_game_id : null,
    status: game.status,
    result: game.result,
    termination: game.termination,
    termination_label: game.termination ? TERMINATION_LABELS[game.termination] ?? game.termination : null,
    fen: game.fen,
    ply: game.ply,
    turn: turnOf(game.fen),
    in_check: game.status === "active" && new Chess(game.fen).inCheck(),
    moves: moves.map((move) => move.san),
    uci_moves: moves.map((move) => move.uci),
    last_move: last ? [last.uci.slice(0, 2), last.uci.slice(2, 4)] : null,
    draw_offer_by: game.draw_offer_by,
    per_move_secs: game.per_move_secs,
    time_control: timeControlLabel(game.per_move_secs),
    turn_deadline: game.status === "active" ? game.turn_deadline : null,
    server_time: new Date().toISOString(),
    can_abort: game.status === "active" && you !== null && game.ply < 2,
    // Stored engine analysis of a finished game (chess_analysis.ts), null until a player has run it.
    analysis: game.status === "finished" && game.ply > 0 ? await loadAnalysis(db, game.id) : null,
    // The AI's summary and tips for an analysed game (chess_review.ts).
    ai_review: game.status === "finished" && game.ply > 0 ? await loadReview(db, game.id) : null,
    you,
  };
}

// ── A player's games ─────────────────────────────────────────────────────────

const ACTIVE_LIMIT = 20;
const FINISHED_LIMIT = 5;

export interface GameSummary {
  id: string;
  chat_id: number;
  chat_title: string | null;
  status: "active" | "finished";
  color: Color;
  opponent_id: number;
  opponent_name: string;
  your_turn: boolean;
  turn_deadline: string | null;
  ply: number;
  result: Result | null;
  outcome: "win" | "loss" | "draw" | "aborted" | null;   // for finished games, from the player's side
  termination_label: string | null;
  time_control: string;
  rated: boolean;
  rating_delta: number | null;     // your rating change, once applied
  mode: GameRow["mode"];
  bot_level: number | null;
}

export function summarize(game: GameRow, userId: number): GameSummary {
  const color: Color = userId === game.white_id ? "w" : "b";
  let outcome: GameSummary["outcome"] = null;
  if (game.status === "finished") {
    if (!game.result) outcome = "aborted";
    else if (game.result === "1/2-1/2") outcome = "draw";
    else outcome = (game.result === "1-0") === (color === "w") ? "win" : "loss";
  }
  return {
    id: game.id,
    chat_id: game.chat_id,
    chat_title: game.chat_title,
    status: game.status,
    color,
    opponent_id: color === "w" ? game.black_id : game.white_id,
    opponent_name: color === "w" ? game.black_name : game.white_name,
    your_turn: game.status === "active" && turnOf(game.fen) === color,
    turn_deadline: game.status === "active" ? game.turn_deadline : null,
    ply: game.ply,
    result: game.result,
    outcome,
    termination_label: game.termination ? TERMINATION_LABELS[game.termination] ?? game.termination : null,
    time_control: timeControlLabel(game.per_move_secs),
    rated: game.rated === 1,
    mode: game.mode ?? "chat",
    bot_level: game.bot_level ?? null,
    rating_delta: (color === "w" ? game.white_delta : game.black_delta) === null ? null
      : Math.round((color === "w" ? game.white_delta : game.black_delta) as number),
  };
}

// Active games (yours to move first, then the nearest deadline) and the latest finished ones.
// chatId narrows both lists to one group.
export async function listGames(db: D1Database, userId: number, chatId: number | null) {
  const chatFilter = chatId === null ? "" : " AND chat_id = ?";
  const params: (number | string)[] = chatId === null ? [userId, userId] : [userId, userId, chatId];
  const active = await db.prepare(`SELECT * FROM chess_games WHERE (white_id = ? OR black_id = ?)${chatFilter} AND status = 'active'
    ORDER BY updated_at DESC LIMIT ?`).bind(...params, ACTIVE_LIMIT).all<GameRow>();
  const finished = await db.prepare(`SELECT * FROM chess_games WHERE (white_id = ? OR black_id = ?)${chatFilter} AND status = 'finished'
    ORDER BY finished_at DESC LIMIT ?`).bind(...params, FINISHED_LIMIT).all<GameRow>();
  const activeSummaries = active.results.map((game) => summarize(game, userId));
  activeSummaries.sort((a, b) => {
    if (a.your_turn !== b.your_turn) return a.your_turn ? -1 : 1;
    const da = a.turn_deadline ? Date.parse(a.turn_deadline) : Infinity;
    const dbb = b.turn_deadline ? Date.parse(b.turn_deadline) : Infinity;
    return da - dbb;
  });
  return { active: activeSummaries, finished: finished.results.map((game) => summarize(game, userId)) };
}

// ── Clock ─────────────────────────────────────────────────────────────

// Ends overdue games and reminds players whose time is running out. The bot calls it every 10 minutes.
export async function runChessClock(env: WebAppEnv): Promise<{ timeouts: number; reminders: number; rated: number; expired: number }> {
  const db = env.DATA_DB;
  const token = env.TELEGRAM_BOT_TOKEN;
  let timeouts = 0;
  let reminders = 0;

  const overdue = await db.prepare(`SELECT * FROM chess_games WHERE status = 'active' AND turn_deadline IS NOT NULL
    AND julianday(turn_deadline) <= julianday('now') ORDER BY turn_deadline LIMIT ?`).bind(CLOCK_BATCH).all<GameRow>();
  for (const game of overdue.results) {
    if (!(await settleTimeout(db, game))) continue;
    timeouts++;
    await applyPendingRatings(db);
    const finished = await loadGame(db, game.id);
    if (finished && token) await announce(token, finished, "timeout", null, env.CHESS_PAGE_URL);
  }

  const due = await db.prepare(`SELECT * FROM chess_games WHERE status = 'active' AND per_move_secs IS NOT NULL AND reminder_sent = 0
    AND turn_deadline IS NOT NULL AND julianday(turn_deadline) > julianday('now')
    AND (julianday(turn_deadline) - julianday('now')) * 86400 <= per_move_secs * ? LIMIT ?`).bind(REMINDER_FRACTION, CLOCK_BATCH).all<GameRow>();
  for (const game of due.results) {
    const claimed = await db.prepare("UPDATE chess_games SET reminder_sent = 1 WHERE id = ? AND ply = ? AND reminder_sent = 0 AND status = 'active'")
      .bind(game.id, game.ply).run();
    if (!claimed.meta.changes) continue;
    reminders++;
    if (token) await announce(token, game, "reminder", null, env.CHESS_PAGE_URL);
  }
  // Also rates games from before ratings existed (the first run after the upgrade) and any game
  // whose rating did not get applied when it ended.
  const rated = (await applyPendingRatings(db)).length;
  const expired = await expireQueue(db, env.TELEGRAM_BOT_TOKEN);
  return { timeouts, reminders, rated, expired };
}

// ── Routes ───────────────────────────────────────────────────────────────────

// POST /v1/chess/* for the bot (already authorized with the bearer token).
export async function chessBotOperation(path: string, body: Record<string, unknown>, env: WebAppEnv): Promise<unknown> {
  if (path === "/v1/chess/create") {
    if (!env.TELEGRAM_BOT_TOKEN) throw new ChessError("TELEGRAM_BOT_TOKEN secret is not set on the worker", 503);
    const game = await createGame(env.DATA_DB, body);
    const cardError = await updateCard(env.TELEGRAM_BOT_TOKEN, game);
    if (cardError) console.error(`chess ${game.id}: card update failed: ${cardError}`);
    return { id: game.id, card_updated: cardError === null, card_error: cardError };
  }
  if (path === "/v1/chess/clock") return runChessClock(env);
  if (path === "/v1/chess/stats") return profile(env.DATA_DB, positiveInteger(body.user_id, "user_id"));
  if (path === "/v1/chess/top") {
    if (typeof body.chat_id !== "number" || !Number.isSafeInteger(body.chat_id)) throw new ChessError("chat_id must be an integer");
    return leaderboard(env.DATA_DB, body.chat_id);
  }
  if (path === "/v1/chess/seek") {
    const userId = positiveInteger(body.user_id, "user_id");
    const result = await seek(env.DATA_DB, userId, typeof body.name === "string" ? body.name : "");
    if (result.status === "matched" && env.TELEGRAM_BOT_TOKEN) await announce(env.TELEGRAM_BOT_TOKEN, result.game, "start", userId, env.CHESS_PAGE_URL);
    return result.status === "matched" ? { status: "matched", game: summarize(result.game, userId) } : result;
  }
  if (path === "/v1/chess/seek/cancel") return { cancelled: await cancelSeek(env.DATA_DB, positiveInteger(body.user_id, "user_id")) };
  if (path === "/v1/chess/games") {
    const userId = positiveInteger(body.user_id, "user_id");
    const chatId = typeof body.chat_id === "number" && Number.isSafeInteger(body.chat_id) ? body.chat_id : null;
    return listGames(env.DATA_DB, userId, chatId);
  }
  throw new ChessError("Unknown chess operation", 404);
}

function json(body: unknown, status = 200): Response {
  return Response.json(body, { status, headers: { "Cache-Control": "no-store" } });
}

const API_PATHS = new Set(["/chess/api/game", "/chess/api/move", "/chess/api/resign", "/chess/api/draw", "/chess/api/abort", "/chess/api/games",
  "/chess/api/profile", "/chess/api/history", "/chess/api/bot/new", "/chess/api/seek", "/chess/api/seek/cancel", "/chess/api/rematch", "/chess/api/analysis", "/chess/api/review"]);

// Stockfish 10 (GPL-3.0, stockfish.js on npm), proxied from jsDelivr so the page can start it as a
// same-origin Web Worker (browsers refuse cross-origin worker scripts) and it finds its .wasm next to it.
const ENGINE_VERSION = "10.0.2";
const ENGINE_FILES: Record<string, string> = {
  "stockfish.wasm.js": "application/javascript; charset=utf-8",
  "stockfish.wasm": "application/wasm",
};

async function engineFile(name: string): Promise<Response> {
  const type = ENGINE_FILES[name];
  if (!type) return new Response("not found", { status: 404 });
  const upstream = await fetch(`https://cdn.jsdelivr.net/npm/stockfish.js@${ENGINE_VERSION}/${name}`, {
    cf: { cacheEverything: true, cacheTtl: 30 * 86400 },
  });
  if (!upstream.ok) return new Response("engine unavailable", { status: 502 });
  return new Response(upstream.body, {
    headers: { "Content-Type": type, "Cache-Control": "public, max-age=2592000, immutable" },
  });
}

function announceStart(env: WebAppEnv, ctx: ExecutionContext, game: GameRow, actorId: number): void {
  if (env.TELEGRAM_BOT_TOKEN) ctx.waitUntil(announce(env.TELEGRAM_BOT_TOKEN, game, "start", actorId, env.CHESS_PAGE_URL));
}

// Returns a Response for /chess routes, or null so the caller handles the request.
export async function handleChess(request: Request, env: WebAppEnv, ctx: ExecutionContext): Promise<Response | null> {
  const path = new URL(request.url).pathname;
  if (request.method === "GET" && path === "/chess") {
    return new Response(CHESS_PAGE, { headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" } });
  }
  if (request.method === "GET" && path.startsWith("/chess/engine/")) return engineFile(path.slice("/chess/engine/".length));
  if (request.method !== "POST" || !API_PATHS.has(path)) return null;

  let body: Record<string, unknown>;
  try {
    const value: unknown = await request.json();
    if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error();
    body = value as Record<string, unknown>;
  } catch {
    return json({ ok: false, reason: "invalid request" }, 400);
  }
  const user = await authenticate(body, env);
  if (user instanceof Response) return user;
  if (path === "/chess/api/games") {
    return json({
      ok: true, ...(await listGames(env.DATA_DB, user.id, null)), seeking: await queueStatus(env.DATA_DB, user.id),
      bot_level: await botLevel(env.DATA_DB, user.id), ai: aiConfigured(env),
    });
  }
  const userName = [user.first_name, user.last_name].filter(Boolean).join(" ") || "Гравець";
  try {
    if (path === "/chess/api/bot/new") {
      const game = await createBotGame(env.DATA_DB, user.id, userName, body);
      return json({ ok: true, game: await gameView(env.DATA_DB, game, user.id) });
    }
    if (path === "/chess/api/seek") {
      const result = await seek(env.DATA_DB, user.id, userName);
      if (result.status === "matched") {
        announceStart(env, ctx, result.game, user.id);
        return json({ ok: true, status: "matched", game_id: result.game.id });
      }
      return json({ ok: true, ...result });
    }
    if (path === "/chess/api/seek/cancel") return json({ ok: true, cancelled: await cancelSeek(env.DATA_DB, user.id) });
  } catch (error) {
    if (error instanceof ChessError) return json({ ok: false, reason: error.message }, error.status);
    throw error;
  }
  // Profiles are visible to every signed-in player (names come from shared group chats).
  const subject = typeof body.user_id === "number" && Number.isSafeInteger(body.user_id) && body.user_id > 0 ? body.user_id : user.id;
  if (path === "/chess/api/profile") return json({ ok: true, profile: await profile(env.DATA_DB, subject), you: user.id });
  if (path === "/chess/api/history") {
    const before = typeof body.before === "string" ? body.before : null;
    return json({ ok: true, ...(await gameHistory(env.DATA_DB, subject, before)) });
  }
  if (typeof body.game_id !== "string" || !/^[0-9a-f]{16}$/.test(body.game_id)) return json({ ok: false, reason: "game_id missing" }, 400);
  let game = await loadGame(env.DATA_DB, body.game_id);
  if (!game) return json({ ok: false, reason: "Партію не знайдено" }, 404);

  const token = env.TELEGRAM_BOT_TOKEN;
  const announceLater = (current: GameRow, event: ChessEvent, actorId: number | null) => {
    if (token) ctx.waitUntil(announce(token, current, event, actorId, env.CHESS_PAGE_URL));
  };

  // A game opened after its deadline is settled now rather than at the next clock run.
  if (await settleTimeout(env.DATA_DB, game)) {
    await applyPendingRatings(env.DATA_DB);
    game = (await loadGame(env.DATA_DB, game.id)) ?? game;
    announceLater(game, "timeout", null);
  }

  let event: ChessEvent | null = null;
  try {
    if (path === "/chess/api/move") {
      const ply = typeof body.ply === "number" ? body.ply : -1;
      // In a bot game the player's browser runs the engine and posts the bot's moves.
      let mover = user.id;
      if (body.as_bot === true) {
        if (game.mode !== "bot" || !colorOf(game, user.id)) throw new ChessError("Це не партія з ботом", 403);
        mover = BOT_ID;
      }
      await playMove(env.DATA_DB, game, mover, ply, typeof body.uci === "string" ? body.uci : "");
      event = "move";
    } else if (path === "/chess/api/resign") {
      await resign(env.DATA_DB, game, user.id);
      event = "resign";
    } else if (path === "/chess/api/draw") {
      event = await draw(env.DATA_DB, game, user.id, body.action);
    } else if (path === "/chess/api/abort") {
      await abort(env.DATA_DB, game, user.id);
      event = "abort";
    } else if (path === "/chess/api/analysis") {
      if (game.status !== "finished" || game.ply === 0) throw new ChessError("Аналіз зберігається лише для завершених партій");
      if (!colorOf(game, user.id)) throw new ChessError("Зберегти аналіз можуть лише гравці цієї партії", 403);
      const moves = await loadMoves(env.DATA_DB, game.id);
      await saveAnalysis(env.DATA_DB, game.id, user.id, moves.map((move) => move.uci), body.evals);
      return json({ ok: true, game: await gameView(env.DATA_DB, game, user.id) });
    } else if (path === "/chess/api/review") {
      if (game.status !== "finished" || game.ply === 0) throw new ChessError("Розбір можливий лише для завершених партій");
      if (!colorOf(game, user.id)) throw new ChessError("Попросити розбір можуть лише гравці цієї партії", 403);
      const moves = await loadMoves(env.DATA_DB, game.id);
      await createReview(env.DATA_DB, env, game, moves.map((move) => move.san), moves.map((move) => move.uci));
      return json({ ok: true, game: await gameView(env.DATA_DB, game, user.id) });
    } else if (path === "/chess/api/rematch") {
      const result = await rematch(env.DATA_DB, token, game, user.id, body.action);
      if (result.newGame) announceLater(result.newGame, "rematch", user.id);
      else if (token) ctx.waitUntil(announcePrivate(token, result.game, result.event, user.id, env.CHESS_PAGE_URL));
      return json({ ok: true, game: await gameView(env.DATA_DB, result.game, user.id), new_game_id: result.newGame?.id ?? null });
    }
  } catch (error) {
    if (error instanceof ChessError) return json({ ok: false, reason: error.message }, error.status);
    throw error;
  }

  if (event) {
    game = (await loadGame(env.DATA_DB, game.id)) ?? game;
    if (game.status === "finished" && game.rated) {
      await applyPendingRatings(env.DATA_DB);
      game = (await loadGame(env.DATA_DB, game.id)) ?? game;
    }
    if (game.status === "finished" && game.mode === "bot") await applyBotLadder(env.DATA_DB, game);
    announceLater(game, event, user.id);
  }
  return json({ ok: true, game: await gameView(env.DATA_DB, game, user.id) });
}
