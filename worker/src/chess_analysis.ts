// Stored engine analysis of finished games (table chess_analyses).
//
// The engine runs in the player's browser (Stockfish in a Web Worker, see chess_page.ts): the
// worker's CPU budget is far too small for it. Once a player of a finished game has analysed it,
// the page posts the evaluations here and everyone who opens the game later gets them with the game.
// The first analysis stored wins. The worker can't re-check the numbers, so only the game's own
// players may store one, and every best move must be legal in its position.

import { Chess } from "chess.js";
import { ChessError } from "./chess";

export interface StoredEval {
  cp: number;              // centipawns from white's view, clamped to ±1000 (a mate counts as ±1000)
  mate: number | null;     // moves to mate from white's view (0 = the side to move is mated)
  best: string | null;     // the engine's best move in UCI, null when the game is over
  bestSan: string | null;
}

const UCI = /^[a-h][1-8][a-h][1-8][qrbn]?$/;
const MAX_MATE = 500;

// Checks posted evaluations against the game's moves; returns them cleaned, with SAN for best moves.
export function normalizeAnalysis(uciMoves: string[], raw: unknown): StoredEval[] {
  if (!Array.isArray(raw) || raw.length !== uciMoves.length + 1) throw new ChessError("Аналіз не відповідає партії");
  const chess = new Chess();
  const out: StoredEval[] = [];
  raw.forEach((value: unknown, i) => {
    if (!value || typeof value !== "object") throw new ChessError(`Аналіз: позиція ${i} порожня`);
    const { cp, mate, best } = value as Record<string, unknown>;
    if (typeof cp !== "number" || !Number.isFinite(cp)) throw new ChessError(`Аналіз: позиція ${i} без оцінки`);
    if (mate !== null && mate !== undefined && (typeof mate !== "number" || !Number.isInteger(mate) || Math.abs(mate) > MAX_MATE)) {
      throw new ChessError(`Аналіз: позиція ${i}, хибний мат`);
    }
    let bestSan: string | null = null;
    if (best !== null && best !== undefined) {
      if (typeof best !== "string" || !UCI.test(best)) throw new ChessError(`Аналіз: позиція ${i}, хибний хід`);
      try {
        bestSan = chess.move({ from: best.slice(0, 2), to: best.slice(2, 4), promotion: best[4] }).san;
        chess.undo();
      } catch {
        throw new ChessError(`Аналіз: позиція ${i}, неможливий хід ${best}`);
      }
    }
    out.push({ cp: Math.max(-1000, Math.min(1000, Math.round(cp))), mate: (mate as number | null | undefined) ?? null, best: bestSan ? (best as string) : null, bestSan });
    const move = uciMoves[i];
    if (move) chess.move({ from: move.slice(0, 2), to: move.slice(2, 4), promotion: move[4] });
  });
  return out;
}

export async function loadAnalysis(db: D1Database, gameId: string): Promise<StoredEval[] | null> {
  const row = await db.prepare("SELECT evals FROM chess_analyses WHERE game_id = ?").bind(gameId).first<{ evals: string }>();
  return row ? (JSON.parse(row.evals) as StoredEval[]) : null;
}

// Stores the analysis unless one is already there (the first wins); returns the stored one.
export async function saveAnalysis(db: D1Database, gameId: string, userId: number, uciMoves: string[], raw: unknown): Promise<StoredEval[]> {
  const existing = await loadAnalysis(db, gameId);
  if (existing) return existing;
  const evals = normalizeAnalysis(uciMoves, raw);
  await db.prepare("INSERT OR IGNORE INTO chess_analyses (game_id, evals, created_by, created_at) VALUES (?, ?, ?, ?)")
    .bind(gameId, JSON.stringify(evals), userId, new Date().toISOString()).run();
  return (await loadAnalysis(db, gameId)) ?? evals;
}
