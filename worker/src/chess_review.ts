// AI review of an analysed game: a short summary, the turning point and tips for each player,
// written by an LLM through OpenRouter from the stored engine analysis (chess_analysis.ts).
//
// One review per game, stored next to its analysis (chess_analyses.review), so the model is asked
// once and everyone who opens the game reads the same text. Only the game's players can ask for it.
// The prompt is built here from the stored evaluations; nothing the browser sends goes into it.

import { ChessError, type GameRow } from "./chess";
import type { StoredEval } from "./chess_analysis";
import { BOT_ID } from "./chess_modes";
import { TERMINATION_LABELS } from "./chess_telegram";

export interface ReviewEnv {
  OPENROUTER_API_KEY?: string;
  OPENROUTER_BASE_URL?: string;   // default https://openrouter.ai/api/v1
  CHESS_AI_MODEL?: string;        // default DEFAULT_MODEL
}

export interface AiReview {
  summary: string;
  turning_point: string | null;
  tips: { w: string[]; b: string[] };
  model: string;
  created_at: string;
}

const DEFAULT_MODEL = "openai/gpt-4.1-mini";
const MAX_PLIES_IN_PROMPT = 300;
const CLAIM_SECONDS = 90;        // a review being written blocks others for this long
const TIMEOUT_MS = 45_000;

export function aiConfigured(env: ReviewEnv): boolean {
  return Boolean(env.OPENROUTER_API_KEY);
}

// Same formulas as the page (lichess): winning chances from centipawns, accuracy from their drop.
function winPct(cp: number): number {
  return 50 + 50 * (2 / (1 + Math.exp(-0.00368208 * cp)) - 1);
}

function evalText(e: StoredEval): string {
  if (e.mate === 0) return "мат";
  if (e.mate !== null) return (e.mate > 0 ? "+" : "−") + "M" + Math.abs(e.mate);
  return (e.cp >= 0 ? "+" : "−") + Math.abs(e.cp / 100).toFixed(1);
}

const MARKS = ["", "?!", "?", "??"];

// The game as text for the model: players, result, accuracy and every move with its evaluation.
export function reviewPrompt(game: GameRow, sans: string[], uci: string[], evals: StoredEval[]): string {
  const marks: number[] = [];
  const acc: Record<"w" | "b", number[]> = { w: [], b: [] };
  for (let i = 0; i < sans.length; i++) {
    const white = i % 2 === 0;
    const before = white ? winPct(evals[i].cp) : 100 - winPct(evals[i].cp);
    const after = white ? winPct(evals[i + 1].cp) : 100 - winPct(evals[i + 1].cp);
    const drop = Math.max(0, before - after);
    const best = evals[i].best !== null && evals[i].best === uci[i];
    marks.push(best ? 0 : drop >= 30 ? 3 : drop >= 20 ? 2 : drop >= 10 ? 1 : 0);
    acc[white ? "w" : "b"].push(Math.max(0, Math.min(100, 103.1668 * Math.exp(-0.04354 * drop) - 3.1669)));
  }
  const mean = (xs: number[]) => (xs.length ? Math.round(xs.reduce((a, b) => a + b, 0) / xs.length) + "%" : "—");
  const who = (id: number, name: string, rating: number | null) =>
    id === BOT_ID ? `${name} (комп'ютер, Stockfish; порад не потребує)` : name + (rating ? ` (рейтинг ${Math.round(rating)})` : "");
  const result = game.result === "1-0" ? "перемога білих" : game.result === "0-1" ? "перемога чорних" : game.result ? "нічия" : "скасовано";
  const lines = [
    `Білі: ${who(game.white_id, game.white_name, game.white_rating_before)}`,
    `Чорні: ${who(game.black_id, game.black_name, game.black_rating_before)}`,
    `Результат: ${result}${game.termination ? ", " + (TERMINATION_LABELS[game.termination] ?? game.termination).toLowerCase() : ""}.`,
    `Точність (як на lichess): білі ${mean(acc.w)}, чорні ${mean(acc.b)}.`,
    "",
    "Ходи. Після кожного — оцінка Stockfish з боку білих (у пішаках), позначка якості (?! неточність, ? помилка, ?? груба помилка) і для позначених ходів — що було краще:",
  ];
  const shown = Math.min(sans.length, MAX_PLIES_IN_PROMPT);
  for (let i = 0; i < shown; i++) {
    const n = Math.floor(i / 2) + 1;
    const better = marks[i] && evals[i].bestSan ? `, краще ${evals[i].bestSan}` : "";
    lines.push(`${n}${i % 2 === 0 ? "." : "..."} ${sans[i]}${MARKS[marks[i]]} [${evalText(evals[i + 1])}${better}]`);
  }
  if (shown < sans.length) lines.push(`… і ще ${sans.length - shown} півходів.`);
  return lines.join("\n");
}

const SYSTEM_PROMPT = `Ти — доброзичливий шаховий тренер у Telegram-чаті друзів. Пиши українською, просто і по-людськи, без канцеляризмів.
Спирайся лише на дані партії: оцінки та «краще …» — від Stockfish. Не вигадуй ходів і варіантів, яких немає в даних. Номери ходів пиши як «12. Nf3» або «12... Qe7».
Поверни лише JSON-об'єкт:
{"summary": "2–4 речення: як ішла партія і чому вона так закінчилась",
 "turning_point": "1–2 речення про переломний момент з номером ходу, або null, якщо його не було",
 "tips_white": ["2–3 конкретні поради білим на майбутнє, кожна до 140 символів"],
 "tips_black": ["2–3 поради чорним"]}
Поради — про звички й ідеї (дебют, безпека короля, зв'язки, розмін, ендшпіль), з прикладом із цієї партії. Якщо гравець — комп'ютер, дай йому порожній список.`;

function cleanText(value: unknown, max: number): string | null {
  if (typeof value !== "string") return null;
  const text = value.replace(/\s+/g, " ").trim();
  if (!text) return null;
  return text.length > max ? text.slice(0, max - 1).trimEnd() + "…" : text;
}

function cleanTips(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.map((tip) => cleanText(tip, 200)).filter((tip): tip is string => tip !== null).slice(0, 3);
}

// Parses the model's answer (JSON, possibly inside a code fence).
export function parseReview(content: string, model: string, game: Pick<GameRow, "white_id" | "black_id">): AiReview {
  const json = content.replace(/^\s*```(?:json)?\s*/i, "").replace(/\s*```\s*$/, "");
  let data: Record<string, unknown>;
  try {
    data = JSON.parse(json) as Record<string, unknown>;
  } catch {
    throw new ChessError("ШІ відповів незрозуміло, спробуйте ще раз", 502);
  }
  const summary = cleanText(data.summary, 900);
  if (!summary) throw new ChessError("ШІ не написав підсумку, спробуйте ще раз", 502);
  return {
    summary,
    turning_point: cleanText(data.turning_point, 400),
    tips: {
      w: game.white_id === BOT_ID ? [] : cleanTips(data.tips_white),
      b: game.black_id === BOT_ID ? [] : cleanTips(data.tips_black),
    },
    model,
    created_at: new Date().toISOString(),
  };
}

async function askModel(env: ReviewEnv, prompt: string, game: GameRow): Promise<AiReview> {
  const model = env.CHESS_AI_MODEL || DEFAULT_MODEL;
  const base = (env.OPENROUTER_BASE_URL || "https://openrouter.ai/api/v1").replace(/\/+$/, "");
  let res: Response;
  try {
    res = await fetch(`${base}/chat/completions`, {
      method: "POST",
      headers: { Authorization: `Bearer ${env.OPENROUTER_API_KEY}`, "Content-Type": "application/json", "X-Title": "PsychochauffeurBot chess" },
      body: JSON.stringify({
        model, temperature: 0.5, max_tokens: 900, response_format: { type: "json_object" },
        messages: [{ role: "system", content: SYSTEM_PROMPT }, { role: "user", content: prompt }],
      }),
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
  } catch (error) {
    console.error(`chess review ${game.id}: request failed: ${error}`);
    throw new ChessError("ШІ зараз недоступний, спробуйте пізніше", 502);
  }
  if (!res.ok) {
    console.error(`chess review ${game.id}: HTTP ${res.status} ${(await res.text()).slice(0, 300)}`);
    throw new ChessError("ШІ зараз недоступний, спробуйте пізніше", 502);
  }
  const body = (await res.json()) as { choices?: { message?: { content?: string } }[] };
  const content = body.choices?.[0]?.message?.content;
  if (!content) throw new ChessError("ШІ не відповів, спробуйте ще раз", 502);
  return parseReview(content, model, game);
}

export async function loadReview(db: D1Database, gameId: string): Promise<AiReview | null> {
  const row = await db.prepare("SELECT review FROM chess_analyses WHERE game_id = ?").bind(gameId).first<{ review: string | null }>();
  return row?.review ? (JSON.parse(row.review) as AiReview) : null;
}

// Writes the review for an analysed game, or returns the one already stored.
export async function createReview(db: D1Database, env: ReviewEnv, game: GameRow, sans: string[], uci: string[]): Promise<AiReview> {
  if (!aiConfigured(env)) throw new ChessError("ШІ не налаштовано на сервері", 503);
  const row = await db.prepare("SELECT evals, review FROM chess_analyses WHERE game_id = ?").bind(game.id)
    .first<{ evals: string; review: string | null }>();
  if (!row) throw new ChessError("Спочатку зробіть аналіз партії");
  if (row.review) return JSON.parse(row.review) as AiReview;
  // Claim the review so two taps (or both players) don't ask the model twice.
  const now = new Date();
  const claimed = await db.prepare(`UPDATE chess_analyses SET review_started_at = ?
    WHERE game_id = ? AND review IS NULL AND (review_started_at IS NULL OR review_started_at < ?)`)
    .bind(now.toISOString(), game.id, new Date(now.getTime() - CLAIM_SECONDS * 1000).toISOString()).run();
  if (claimed.meta.changes !== 1) throw new ChessError("Розбір уже пишеться, зазирніть за хвилину", 409);
  try {
    const review = await askModel(env, reviewPrompt(game, sans, uci, JSON.parse(row.evals) as StoredEval[]), game);
    await db.prepare("UPDATE chess_analyses SET review = ? WHERE game_id = ?").bind(JSON.stringify(review), game.id).run();
    return review;
  } catch (error) {
    await db.prepare("UPDATE chess_analyses SET review_started_at = NULL WHERE game_id = ? AND review IS NULL").bind(game.id).run();
    throw error;
  }
}
