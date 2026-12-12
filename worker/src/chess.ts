// Chess games for group chats (/chess).
//
// The worker owns the games (tables chess_games, chess_moves): it checks every move with
// chess.js, stores it and edits the game's card in the chat through the Bot API.
// - The bot creates a game when a challenge is accepted: POST /v1/chess/create (bearer token).
// - The Mini App (GET /chess) plays: POST /chess/api/{game,move,resign,draw}, authenticated
//   by Telegram initData.

import { Chess } from "chess.js";
import { CHESS_PAGE } from "./chess_page";
import { authenticate, type WebAppEnv } from "./webapp";

type Color = "w" | "b";
type Result = "1-0" | "0-1" | "1/2-1/2";

export interface GameRow {
  id: string;
  chat_id: number;
  card_message_id: number | null;
  app_link: string | null;
  white_id: number;
  black_id: number;
  white_name: string;
  black_name: string;
  status: "active" | "finished";
  result: Result | null;
  termination: string | null;
  fen: string;
  ply: number;
  last_san: string | null;
  draw_offer_by: number | null;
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
const UCI_PATTERN = /^[a-h][1-8][a-h][1-8][qrbn]?$/;

export const TERMINATION_LABELS: Record<string, string> = {
  checkmate: "Мат",
  resign: "Здача",
  stalemate: "Пат",
  repetition: "Триразове повторення",
  fifty_moves: "Правило 50 ходів",
  insufficient_material: "Недостатньо матеріалу",
  agreement: "Нічия за згодою",
};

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

export function colorOf(game: GameRow, userId: number): Color | null {
  if (userId === game.white_id) return "w";
  if (userId === game.black_id) return "b";
  return null;
}

function turnOf(fen: string): Color {
  return fen.split(" ")[1] === "b" ? "b" : "w";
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

export async function createGame(db: D1Database, body: Record<string, unknown>): Promise<GameRow> {
  const whiteId = positiveInteger(body.white_id, "white_id");
  const blackId = positiveInteger(body.black_id, "black_id");
  if (whiteId === blackId) throw new ChessError("white_id and black_id must differ");
  if (typeof body.chat_id !== "number" || !Number.isSafeInteger(body.chat_id)) throw new ChessError("chat_id must be an integer");
  const cardMessageId = body.card_message_id === undefined || body.card_message_id === null ? null : positiveInteger(body.card_message_id, "card_message_id");
  const appLink = typeof body.app_link === "string" && body.app_link.startsWith("https://t.me/") ? body.app_link : null;
  const now = new Date().toISOString();
  const game: GameRow = {
    id: newGameId(), chat_id: body.chat_id, card_message_id: cardMessageId, app_link: appLink,
    white_id: whiteId, black_id: blackId, white_name: cleanName(body.white_name, "white_name"), black_name: cleanName(body.black_name, "black_name"),
    status: "active", result: null, termination: null, fen: new Chess().fen(), ply: 0, last_san: null, draw_offer_by: null,
    created_at: now, updated_at: now, finished_at: null,
  };
  await db.prepare(`INSERT INTO chess_games (id, chat_id, card_message_id, app_link, white_id, black_id, white_name, black_name, fen, created_at, updated_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`).bind(game.id, game.chat_id, game.card_message_id, game.app_link, game.white_id, game.black_id,
    game.white_name, game.black_name, game.fen, now, now).run();
  return game;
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
  const now = new Date().toISOString();
  const ply = game.ply + 1;
  // The insert only happens while the game is still at the expected ply; two moves at
  // once cannot both land, and the update below runs in the same transaction.
  const [inserted] = await db.batch([
    db.prepare(`INSERT INTO chess_moves (game_id, ply, uci, san, fen_after, played_by, played_at)
      SELECT ?, ?, ?, ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM chess_games WHERE id = ? AND ply = ? AND status = 'active')`)
      .bind(game.id, ply, uci, san, chess.fen(), userId, now, game.id, game.ply),
    db.prepare(`UPDATE chess_games SET fen = ?, ply = ?, last_san = ?, draw_offer_by = NULL, status = ?, result = ?, termination = ?,
      updated_at = ?, finished_at = ? WHERE id = ? AND ply = ? AND status = 'active'`)
      .bind(chess.fen(), ply, san, outcome ? "finished" : "active", outcome?.result ?? null, outcome?.termination ?? null,
        now, outcome ? now : null, game.id, game.ply),
  ]);
  if (!inserted.meta.changes) throw new ChessError("Позиція змінилася, оновіть дошку", 409);
}

export async function resign(db: D1Database, game: GameRow, userId: number): Promise<void> {
  const color = colorOf(game, userId);
  if (!color) throw new ChessError("Ви не граєте в цій партії", 403);
  const now = new Date().toISOString();
  const update = await db.prepare(`UPDATE chess_games SET status = 'finished', result = ?, termination = 'resign', draw_offer_by = NULL,
    updated_at = ?, finished_at = ? WHERE id = ? AND status = 'active'`).bind(color === "w" ? "0-1" : "1-0", now, now, game.id).run();
  if (!update.meta.changes) throw new ChessError("Партію завершено", 409);
}

export async function draw(db: D1Database, game: GameRow, userId: number, action: unknown): Promise<void> {
  const color = colorOf(game, userId);
  if (!color) throw new ChessError("Ви не граєте в цій партії", 403);
  if (game.status !== "active") throw new ChessError("Партію завершено", 409);
  const opponentId = color === "w" ? game.black_id : game.white_id;
  const now = new Date().toISOString();
  let update: D1Result;
  if (action === "offer") {
    if (game.draw_offer_by === userId) throw new ChessError("Ви вже запропонували нічию", 409);
    update = await db.prepare("UPDATE chess_games SET draw_offer_by = ?, updated_at = ? WHERE id = ? AND status = 'active' AND draw_offer_by IS NULL")
      .bind(userId, now, game.id).run();
  } else if (action === "accept") {
    update = await db.prepare(`UPDATE chess_games SET status = 'finished', result = '1/2-1/2', termination = 'agreement', draw_offer_by = NULL,
      updated_at = ?, finished_at = ? WHERE id = ? AND status = 'active' AND draw_offer_by = ?`).bind(now, now, game.id, opponentId).run();
  } else if (action === "decline") {
    update = await db.prepare("UPDATE chess_games SET draw_offer_by = NULL, updated_at = ? WHERE id = ? AND status = 'active' AND draw_offer_by = ?")
      .bind(now, game.id, opponentId).run();
  } else {
    throw new ChessError("action must be offer, accept or decline");
  }
  if (!update.meta.changes) throw new ChessError("Пропозиція вже неактуальна, оновіть дошку", 409);
}

// What the Mini App needs to draw the board, for a player or a spectator.
export async function gameView(db: D1Database, game: GameRow, userId: number) {
  const moves = await loadMoves(db, game.id);
  const last = moves.at(-1);
  return {
    id: game.id,
    white: { id: game.white_id, name: game.white_name },
    black: { id: game.black_id, name: game.black_name },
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
    you: colorOf(game, userId),
  };
}

// ── The game's card in the chat ──────────────────────────────────────────────

function escapeHtml(text: string): string {
  return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function mention(id: number, name: string): string {
  return `<a href="tg://user?id=${id}">${escapeHtml(name)}</a>`;
}

export function cardText(game: GameRow): string {
  const lines = [
    "♟ <b>Шахова партія</b>",
    `⚪ ${escapeHtml(game.white_name)}  —  ⚫ ${escapeHtml(game.black_name)}`,
    "",
  ];
  if (game.last_san) {
    const moveNumber = Math.ceil(game.ply / 2);
    lines.push(`Останній хід: ${moveNumber}.${game.ply % 2 === 0 ? ".." : ""} ${escapeHtml(game.last_san)}`);
  }
  if (game.status === "finished") {
    const label = TERMINATION_LABELS[game.termination ?? ""] ?? game.termination ?? "";
    if (game.result === "1/2-1/2") lines.push(`🏁 ${label} — нічия (½-½)`);
    else {
      const whiteWon = game.result === "1-0";
      const winner = whiteWon ? `⚪ ${escapeHtml(game.white_name)}` : `⚫ ${escapeHtml(game.black_name)}`;
      lines.push(`🏁 ${label} — перемога ${winner} (${game.result})`);
    }
    return lines.join("\n");
  }
  const turn = turnOf(game.fen);
  const [id, name] = turn === "w" ? [game.white_id, game.white_name] : [game.black_id, game.black_name];
  const check = new Chess(game.fen).inCheck() ? " · шах!" : "";
  lines.push(`Хід ${Math.floor(game.ply / 2) + 1} · ходять ${turn === "w" ? "⚪" : "⚫"} ${mention(id, name)}${check}`);
  if (game.draw_offer_by) {
    const offerer = game.draw_offer_by === game.white_id ? `⚪ ${escapeHtml(game.white_name)}` : `⚫ ${escapeHtml(game.black_name)}`;
    lines.push(`🤝 ${offerer} пропонує нічию`);
  }
  return lines.join("\n");
}

export function cardMarkup(game: GameRow): { inline_keyboard: { text: string; url: string }[][] } | undefined {
  if (!game.app_link) return undefined;
  const text = game.status === "active" ? "♟ Відкрити дошку" : "🔍 Переглянути партію";
  return { inline_keyboard: [[{ text, url: `${game.app_link}?startapp=${game.id}` }]] };
}

// Edits the card; returns an error description, or null when the card is up to date.
export async function updateCard(token: string, game: GameRow): Promise<string | null> {
  if (!game.card_message_id) return null;
  const response = await fetch(`https://api.telegram.org/bot${token}/editMessageText`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      chat_id: game.chat_id, message_id: game.card_message_id, text: cardText(game), parse_mode: "HTML",
      reply_markup: cardMarkup(game), link_preview_options: { is_disabled: true },
    }),
  }).catch((error: unknown) => error);
  if (!(response instanceof Response)) return `Telegram request failed: ${String(response)}`;
  if (response.ok) return null;
  const detail = await response.text();
  if (detail.includes("message is not modified")) return null;
  return `Telegram returned ${response.status}: ${detail.slice(0, 200)}`;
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
  throw new ChessError("Unknown chess operation", 404);
}

function json(body: unknown, status = 200): Response {
  return Response.json(body, { status, headers: { "Cache-Control": "no-store" } });
}

const API_PATHS = new Set(["/chess/api/game", "/chess/api/move", "/chess/api/resign", "/chess/api/draw"]);

// Returns a Response for /chess routes, or null so the caller handles the request.
export async function handleChess(request: Request, env: WebAppEnv, ctx: ExecutionContext): Promise<Response | null> {
  const path = new URL(request.url).pathname;
  if (request.method === "GET" && path === "/chess") {
    return new Response(CHESS_PAGE, { headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" } });
  }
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
  if (typeof body.game_id !== "string" || !/^[0-9a-f]{16}$/.test(body.game_id)) return json({ ok: false, reason: "game_id missing" }, 400);
  const game = await loadGame(env.DATA_DB, body.game_id);
  if (!game) return json({ ok: false, reason: "Партію не знайдено" }, 404);

  try {
    if (path === "/chess/api/move") {
      const ply = typeof body.ply === "number" ? body.ply : -1;
      await playMove(env.DATA_DB, game, user.id, ply, typeof body.uci === "string" ? body.uci : "");
    } else if (path === "/chess/api/resign") {
      await resign(env.DATA_DB, game, user.id);
    } else if (path === "/chess/api/draw") {
      await draw(env.DATA_DB, game, user.id, body.action);
    }
  } catch (error) {
    if (error instanceof ChessError) return json({ ok: false, reason: error.message }, error.status);
    throw error;
  }

  const current = path === "/chess/api/game" ? game : await loadGame(env.DATA_DB, game.id);
  if (!current) return json({ ok: false, reason: "Партію не знайдено" }, 404);
  if (path !== "/chess/api/game" && env.TELEGRAM_BOT_TOKEN) {
    const token = env.TELEGRAM_BOT_TOKEN;
    ctx.waitUntil(updateCard(token, current).then((error) => {
      if (error) console.error(`chess ${current.id}: card update failed: ${error}`);
    }));
  }
  return json({ ok: true, game: await gameView(env.DATA_DB, current, user.id) });
}
