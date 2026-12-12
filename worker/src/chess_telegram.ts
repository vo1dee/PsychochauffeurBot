// Telegram output for chess games: the game card in the group chat, and private messages
// to the players (your turn, time running out, draw offers, game over).
// Private messages only reach players who have started the bot; Telegram refuses the rest
// (403), which is expected and only logged.

import { Chess } from "chess.js";
import type { GameRow } from "./chess";

export const TERMINATION_LABELS: Record<string, string> = {
  checkmate: "Мат",
  resign: "Здача",
  stalemate: "Пат",
  repetition: "Триразове повторення",
  fifty_moves: "Правило 50 ходів",
  insufficient_material: "Недостатньо матеріалу",
  agreement: "Нічия за згодою",
  timeout: "Час вийшов",
  timeout_insufficient: "Час вийшов, але суперник не може поставити мат",
  abort: "Партію скасовано",
};

type Markup = { inline_keyboard: { text: string; url: string }[][] };
type PrivateButton = { text: string; url: string } | { text: string; web_app: { url: string } };

export function escapeHtml(text: string): string {
  return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function mention(id: number, name: string): string {
  return `<a href="tg://user?id=${id}">${escapeHtml(name)}</a>`;
}

export function turnOf(fen: string): "w" | "b" {
  return fen.split(" ")[1] === "b" ? "b" : "w";
}

export function timeControlLabel(perMoveSecs: number | null): string {
  if (!perMoveSecs) return "без ліміту часу";
  if (perMoveSecs % 86400 === 0) {
    const days = perMoveSecs / 86400;
    const word = days === 1 ? "день" : days >= 2 && days <= 4 ? "дні" : "днів";
    return `${days} ${word} на хід`;
  }
  return `${Math.round(perMoveSecs / 3600)} год на хід`;
}

// "13.12, 18:30" in Kyiv time: the bot's chats are Ukrainian.
export function formatDeadline(iso: string): string {
  return new Intl.DateTimeFormat("uk-UA", {
    timeZone: "Europe/Kyiv", day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit",
  }).format(new Date(iso));
}

// "@bot" from the game's https://t.me/<bot>/<app> link.
export function botUsername(game: GameRow): string | null {
  const match = game.app_link?.match(/^https:\/\/t\.me\/([A-Za-z0-9_]+)\//);
  return match ? match[1] : null;
}

function boardLink(game: GameRow): string | null {
  return game.app_link ? `${game.app_link}?startapp=${game.id}` : null;
}

function lastMoveText(game: GameRow): string | null {
  if (!game.last_san) return null;
  const moveNumber = Math.ceil(game.ply / 2);
  return `${moveNumber}.${game.ply % 2 === 0 ? ".." : ""} ${escapeHtml(game.last_san)}`;
}

function resultLine(game: GameRow): string {
  const label = TERMINATION_LABELS[game.termination ?? ""] ?? game.termination ?? "";
  if (!game.result) return `🚫 ${label}: ніхто не зробив перший хід вчасно`;
  if (game.result === "1/2-1/2") return `🏁 ${label} — нічия (½-½)`;
  const winner = game.result === "1-0" ? `⚪ ${escapeHtml(game.white_name)}` : `⚫ ${escapeHtml(game.black_name)}`;
  return `🏁 ${label} — перемога ${winner} (${game.result})`;
}

// ── The card in the group ────────────────────────────────────────────────────

// "Аня (1532)", or "Аня (1532 +14)" once the game's ratings are applied.
function playerWithRating(name: string, rating: number | null, delta: number | null): string {
  if (rating === null || rating === undefined) return escapeHtml(name);
  if (delta === null || delta === undefined) return `${escapeHtml(name)} (${Math.round(rating)})`;
  const d = Math.round(delta);
  return `${escapeHtml(name)} (${Math.round(rating + delta)} ${d >= 0 ? "+" : "−"}${Math.abs(d)})`;
}

export function cardText(game: GameRow): string {
  const showRatings = game.rated === 1;
  const white = showRatings ? playerWithRating(game.white_name, game.white_rating_before, game.white_delta) : escapeHtml(game.white_name);
  const black = showRatings ? playerWithRating(game.black_name, game.black_rating_before, game.black_delta) : escapeHtml(game.black_name);
  const lines = [
    "♟ <b>Шахова партія</b>",
    `⚪ ${white}  —  ⚫ ${black}`,
    `⏱ ${timeControlLabel(game.per_move_secs)} · ${game.rated === 1 ? "🏆 рейтингова" : "🤝 товариська"}`,
    "",
  ];
  const last = lastMoveText(game);
  if (last) lines.push(`Останній хід: ${last}`);
  if (game.status === "finished") {
    lines.push(resultLine(game));
    return lines.join("\n");
  }
  const turn = turnOf(game.fen);
  const [id, name] = turn === "w" ? [game.white_id, game.white_name] : [game.black_id, game.black_name];
  const check = new Chess(game.fen).inCheck() ? " · шах!" : "";
  lines.push(`Хід ${Math.floor(game.ply / 2) + 1} · ходять ${turn === "w" ? "⚪" : "⚫"} ${mention(id, name)}${check}`);
  if (game.turn_deadline) lines.push(`⏳ Хід до ${formatDeadline(game.turn_deadline)} (Київ)`);
  if (game.draw_offer_by) {
    const offerer = game.draw_offer_by === game.white_id ? `⚪ ${escapeHtml(game.white_name)}` : `⚫ ${escapeHtml(game.black_name)}`;
    lines.push(`🤝 ${offerer} пропонує нічию`);
  }
  const bot = botUsername(game);
  if (bot) lines.push("", `<i>🔔 Щоб я писав тобі, коли твій хід, натисни Start у @${bot}</i>`);
  return lines.join("\n");
}

export function cardMarkup(game: GameRow): Markup | undefined {
  const link = boardLink(game);
  if (!link) return undefined;
  const text = game.status === "active" ? "♟ Відкрити дошку" : "🔍 Переглянути партію";
  return { inline_keyboard: [[{ text, url: link }]] };
}

export async function botApi(token: string, method: string, payload: Record<string, unknown>): Promise<string | null> {
  const response = await fetch(`https://api.telegram.org/bot${token}/${method}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  }).catch((error: unknown) => error);
  if (!(response instanceof Response)) return `Telegram request failed: ${String(response)}`;
  if (response.ok) return null;
  const detail = await response.text();
  if (detail.includes("message is not modified")) return null;
  return `Telegram returned ${response.status}: ${detail.slice(0, 200)}`;
}

// Posts a new card in the game's chat (a rematch), as a reply to `replyTo` so it lands in the same
// forum topic. Returns the new message id, or null if Telegram refused.
export async function postCard(token: string, game: GameRow, replyTo: number | null): Promise<number | null> {
  const response = await fetch(`https://api.telegram.org/bot${token}/sendMessage`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      chat_id: game.chat_id, text: cardText(game), parse_mode: "HTML", reply_markup: cardMarkup(game),
      link_preview_options: { is_disabled: true },
      reply_parameters: replyTo ? { message_id: replyTo, allow_sending_without_reply: true } : undefined,
    }),
  }).catch(() => null);
  if (!response || !response.ok) {
    console.error(`chess ${game.id}: rematch card failed: ${response ? (await response.text()).slice(0, 200) : "network"}`);
    return null;
  }
  const data = (await response.json()) as { result?: { message_id?: number } };
  return data.result?.message_id ?? null;
}

// Edits the card; returns an error description, or null when the card is up to date.
export async function updateCard(token: string, game: GameRow): Promise<string | null> {
  if (!game.card_message_id) return null;
  return botApi(token, "editMessageText", {
    chat_id: game.chat_id, message_id: game.card_message_id, text: cardText(game), parse_mode: "HTML",
    reply_markup: cardMarkup(game), link_preview_options: { is_disabled: true },
  });
}

// ── Private messages ─────────────────────────────────────────────────────────

export type ChessEvent = "move" | "resign" | "draw_offer" | "draw_decline" | "draw_accept" | "abort" | "timeout" | "reminder" | "start"
  | "rematch_offer" | "rematch_decline" | "rematch";

function opponentOf(game: GameRow, userId: number): { id: number; name: string } {
  return userId === game.white_id ? { id: game.black_id, name: game.black_name } : { id: game.white_id, name: game.white_name };
}

function where(game: GameRow): string {
  if (game.mode === "random") return " 🌍";
  return game.chat_title ? ` у «${escapeHtml(game.chat_title)}»` : "";
}

function outcomeFor(game: GameRow, userId: number): string {
  if (!game.result) return "🚫 Партію скасовано";
  if (game.result === "1/2-1/2") return "🤝 Нічия";
  const won = (game.result === "1-0") === (userId === game.white_id);
  return won ? "🏆 Перемога!" : "😔 Поразка";
}

export function privateMessage(game: GameRow, recipient: number, event: ChessEvent): { text: string; button: string } | null {
  const opponent = escapeHtml(opponentOf(game, recipient).name);
  const deadline = game.turn_deadline ? `\n⏳ Хід до ${formatDeadline(game.turn_deadline)} (Київ)` : "";
  if (event === "rematch_offer") return { text: `🔁 <b>${opponent}</b> пропонує реванш${where(game)}`, button: "Відповісти" };
  if (event === "rematch_decline") return { text: `🔁 <b>${opponent}</b> відмовився(-лась) від реваншу${where(game)}.`, button: "🔍 Переглянути партію" };
  if (event === "rematch") {
    const you = recipient === game.white_id ? "⚪ білими" : "⚫ чорними";
    const yourTurn = turnOf(game.fen) === (recipient === game.white_id ? "w" : "b");
    return {
      text: `🔁 Реванш з <b>${opponent}</b>${where(game)}! Ти граєш ${you}.\n${yourTurn ? "Твій хід!" : "Перший хід за суперником."}${yourTurn ? deadline : ""}`,
      button: yourTurn ? "♟ Зробити хід" : "♟ Відкрити дошку",
    };
  }
  if (game.status === "finished") {
    const label = TERMINATION_LABELS[game.termination ?? ""] ?? "";
    const delta = recipient === game.white_id ? game.white_delta : game.black_delta;
    const before = recipient === game.white_id ? game.white_rating_before : game.black_rating_before;
    const ratingLine = game.rated === 1 && delta !== null && before !== null
      ? `\nРейтинг: ${Math.round(before + delta)} (${Math.round(delta) >= 0 ? "+" : "−"}${Math.abs(Math.round(delta))})` : "";
    return { text: `♟ ${outcomeFor(game, recipient)} у партії проти <b>${opponent}</b>${where(game)}\n${label}${ratingLine}`, button: "🔍 Переглянути партію" };
  }
  if (event === "start") {
    const you = recipient === game.white_id ? "⚪ білими" : "⚫ чорними";
    const theirRating = recipient === game.white_id ? game.black_rating_before : game.white_rating_before;
    const yourTurn = turnOf(game.fen) === (recipient === game.white_id ? "w" : "b");
    return {
      text: `🌍 Знайдено суперника: <b>${opponent}</b>${theirRating !== null ? ` (${Math.round(theirRating)})` : ""}\n`
        + `Ти граєш ${you} · ${timeControlLabel(game.per_move_secs)} · 🏆 рейтингова\n${yourTurn ? "Твій хід!" : "Перший хід за суперником."}${yourTurn ? deadline : ""}`,
      button: yourTurn ? "♟ Зробити хід" : "♟ Відкрити дошку",
    };
  }
  if (event === "move") {
    const last = lastMoveText(game);
    return { text: `♟ Твій хід у партії проти <b>${opponent}</b>${where(game)}${last ? `\nОстанній хід: ${last}` : ""}${deadline}`, button: "♟ Зробити хід" };
  }
  if (event === "reminder") {
    return { text: `⏰ Час спливає! Твій хід у партії проти <b>${opponent}</b>${where(game)}${deadline}\nНе встигнеш — поразка за часом.`, button: "♟ Зробити хід" };
  }
  if (event === "draw_offer") return { text: `🤝 <b>${opponent}</b> пропонує нічию${where(game)}`, button: "Відповісти" };
  if (event === "draw_decline") return { text: `♟ <b>${opponent}</b> відхилив(-ла) нічию${where(game)}. Гра триває.`, button: "♟ Відкрити дошку" };
  return null;
}

// A web_app button opens the board without the Mini App terms dialog Telegram shows for t.me
// direct links; those are only allowed in private chats, so group cards keep the t.me link.
export function privateButton(game: GameRow, text: string, pageUrl?: string): PrivateButton | null {
  if (pageUrl) return { text, web_app: { url: `${pageUrl}?game=${game.id}` } };
  const link = boardLink(game);
  return link ? { text, url: link } : null;
}

export async function sendPrivate(token: string, game: GameRow, recipient: number, event: ChessEvent, pageUrl?: string): Promise<void> {
  const message = privateMessage(game, recipient, event);
  if (!message) return;
  const button = privateButton(game, message.button, pageUrl);
  const error = await botApi(token, "sendMessage", {
    chat_id: recipient, text: message.text, parse_mode: "HTML", link_preview_options: { is_disabled: true },
    reply_markup: button ? { inline_keyboard: [[button]] } : undefined,
  });
  // 403: the player never started the bot (or blocked it); the group card still shows the turn.
  if (error && !error.includes(" 403")) console.error(`chess ${game.id}: private message to ${recipient} failed: ${error}`);
}

// Who hears about an event: the other player after an action, both players on a timeout.
export function recipients(game: GameRow, event: ChessEvent, actorId: number | null): number[] {
  if (event === "timeout" || event === "start" || event === "rematch") return [game.white_id, game.black_id];
  if (event === "reminder") return [turnOf(game.fen) === "w" ? game.white_id : game.black_id];
  if (actorId === null) return [];
  return [opponentOf(game, actorId).id];
}

export async function announce(token: string, game: GameRow, event: ChessEvent, actorId: number | null, pageUrl?: string): Promise<void> {
  // Bot games are played in the open Mini App: no card, nobody to notify.
  if (game.mode === "bot") return;
  const tasks: Promise<unknown>[] = [];
  if (event !== "reminder") {
    tasks.push(updateCard(token, game).then((error) => {
      if (error) console.error(`chess ${game.id}: card update failed: ${error}`);
    }));
  }
  for (const recipient of recipients(game, event, actorId).filter((id) => id > 0)) tasks.push(sendPrivate(token, game, recipient, event, pageUrl));
  await Promise.all(tasks);
}

// Private messages only (no card edit): rematch offers and refusals.
export async function announcePrivate(token: string, game: GameRow, event: ChessEvent, actorId: number | null, pageUrl?: string): Promise<void> {
  await Promise.all(recipients(game, event, actorId).filter((id) => id > 0).map((id) => sendPrivate(token, game, id, event, pageUrl)));
}
