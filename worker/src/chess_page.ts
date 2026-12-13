// The chess Mini App, served at GET /chess: one window with two tabs.
// - "♟ Партії": the player's games; opening one shows its board, with a strip of the other active
//   games on top to switch between them.
// - "👤 Профіль": rating, graph, record, opponents and full history (also for other players).
// - Finished games: rematch (colours swapped) and analysis by the same in-browser Stockfish (eval bar,
//   ?!/?/?? marks, best-move arrow, accuracy). Bot games also get hints.
// - New games from the games tab: against the bot (Stockfish 10 running in a Web Worker here, served by
//   the worker at /chess/engine/*) or a random opponent from any chat (a queue on the worker).
// Views change without reloading the page (history.pushState); Telegram's back button walks back.
// Entry points: t.me/<bot>/<app>?startapp=<game_id> (a game card), startapp=p_<user_id> (a profile),
// no start_param (the games list). Inside the app: /chess?game=<id>, ?profile=<id>, ?tab=games|profile.
// Board: chessground (GPL-3.0-or-later, lichess) + chess.js for legal moves, both from jsDelivr.
// The worker re-checks every move; this page only offers legal ones.
// (No template literals in the page script: this whole file is one.)

export const CHESS_PAGE = `<!doctype html>
<html lang="uk">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, user-scalable=no">
<title>Шахи</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/chessground@9.2.1/assets/chessground.base.css">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/chessground@9.2.1/assets/chessground.brown.css">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/chessground@9.2.1/assets/chessground.cburnett.css">
<style>
  :root {
    --fb-bg: #ffffff; --fb-text: #111111; --fb-hint: #888888;
    --fb-card: #f2f2f5; --fb-accent: #2481cc; --fb-accent-text: #ffffff;
    color-scheme: light;
  }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) {
      --fb-bg: #17212b; --fb-text: #f5f5f5; --fb-hint: #708499;
      --fb-card: #232e3c; --fb-accent: #5288c1; --fb-accent-text: #ffffff;
      color-scheme: dark;
    }
  }
  :root[data-theme="dark"] {
    --fb-bg: #17212b; --fb-text: #f5f5f5; --fb-hint: #708499;
    --fb-card: #232e3c; --fb-accent: #5288c1; --fb-accent-text: #ffffff;
    color-scheme: dark;
  }
  :root {
    --bg: var(--tg-theme-bg-color, var(--fb-bg));
    --text: var(--tg-theme-text-color, var(--fb-text));
    --hint: var(--tg-theme-hint-color, var(--fb-hint));
    --card: var(--tg-theme-secondary-bg-color, var(--fb-card));
    --accent: var(--tg-theme-button-color, var(--fb-accent));
    --accent-text: var(--tg-theme-button-text-color, var(--fb-accent-text));
    --danger: var(--tg-theme-destructive-text-color, #e53935);
    --good: #3a9a4a;
  }
  * { box-sizing: border-box; }
  /* The hidden attribute must win over display rules such as .row { display: flex }. */
  [hidden] { display: none !important; }
  body { margin: 0; padding: 12px 12px 76px; background: var(--bg); color: var(--text);
         font: 15px/1.4 -apple-system, system-ui, "Segoe UI", Roboto, sans-serif;
         -webkit-user-select: none; user-select: none; }
  .wrap { max-width: 520px; margin: 0 auto; }
  h1 { font-size: 20px; margin: 4px 0 12px; }
  h2 { font-size: 15px; color: var(--hint); font-weight: 600; margin: 18px 0 8px; }
  button { padding: 10px 8px; border: none; border-radius: 10px; background: var(--card); color: var(--text); font-size: 15px; }
  button.primary { background: var(--accent); color: var(--accent-text); }
  button.danger { color: var(--danger); }
  button:disabled { opacity: .45; }
  .row { display: flex; gap: 8px; margin: 8px 0; }
  .row button { flex: 1; }
  .error { background: var(--card); border-radius: 10px; padding: 14px; text-align: center; margin-top: 30vh; }
  .empty { color: var(--hint); text-align: center; padding: 24px 8px; }
  .hint { color: var(--hint); }
  .up { color: var(--good); } .down { color: var(--danger); }

  /* Tab bar */
  #tabs { position: fixed; left: 0; right: 0; bottom: 0; display: flex; background: var(--bg);
          border-top: 1px solid var(--card); padding: 6px 8px calc(6px + env(safe-area-inset-bottom)); z-index: 20; }
  #tabs button { flex: 1; background: none; color: var(--hint); font-size: 14px; padding: 8px 4px; }
  #tabs button.on { color: var(--accent); font-weight: 600; }
  #tabs .badge { display: inline-block; min-width: 18px; padding: 0 5px; margin-left: 4px; border-radius: 9px;
                 background: var(--danger); color: #fff; font-size: 12px; line-height: 18px; }

  /* Game list items */
  .game { display: flex; align-items: center; gap: 10px; background: var(--card); border-radius: 12px; padding: 12px;
          margin-bottom: 8px; color: var(--text); cursor: pointer; }
  .game .icon { font-size: 22px; flex: none; }
  .game .body { flex: 1; min-width: 0; }
  .game .title { font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .game .meta { color: var(--hint); font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .game .side { font-size: 14px; font-weight: 600; flex: none; }
  .game.mine { box-shadow: inset 0 0 0 2px var(--accent); }

  /* Switcher strip above the board */
  #strip { display: flex; gap: 6px; overflow-x: auto; margin: 0 -12px 8px; padding: 0 12px 2px; scrollbar-width: none; }
  #strip::-webkit-scrollbar { display: none; }
  .chip { flex: none; padding: 6px 10px; border-radius: 16px; background: var(--card); font-size: 13px; white-space: nowrap; cursor: pointer; }
  .chip.on { background: var(--accent); color: var(--accent-text); }
  .chip.mine:not(.on) { box-shadow: inset 0 0 0 2px var(--accent); }

  /* Board */
  .player { display: flex; align-items: center; gap: 8px; padding: 8px 10px; border-radius: 10px; background: var(--card); }
  .player .dot { width: 14px; height: 14px; border-radius: 50%; border: 1px solid var(--hint); flex: none; }
  .player .dot.w { background: #fff; } .player .dot.b { background: #222; }
  .player .name { flex: 1; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; cursor: pointer; }
  .player .tag { font-size: 13px; color: var(--hint); }
  .player.turn { box-shadow: inset 0 0 0 2px var(--accent); }
  #board-box { position: relative; width: 100%; aspect-ratio: 1; margin: 8px 0; }
  #board { width: 100%; height: 100%; }
  #status { text-align: center; min-height: 22px; margin: 6px 0; font-weight: 600; }
  #nav button { padding: 7px 4px; }
  /* Live game: one scrolling line of moves so the action buttons stay on screen. */
  #moves.line { white-space: nowrap; overflow-x: auto; overflow-y: hidden; scrollbar-width: none; }
  #moves.line::-webkit-scrollbar { display: none; }
  #status.hint { color: var(--hint); font-weight: 400; }
  #clock { text-align: center; color: var(--hint); font-size: 14px; margin: -4px 0 8px; font-variant-numeric: tabular-nums; }
  #clock.low { color: var(--danger); font-weight: 600; }
  #moves { background: var(--card); border-radius: 10px; padding: 8px 10px; max-height: 140px; overflow-y: auto;
           font: 14px/1.7 ui-monospace, SFMono-Regular, Menlo, monospace; }
  #moves .n { color: var(--hint); margin-right: 4px; }
  #moves .m { padding: 1px 4px; border-radius: 4px; margin-right: 4px; cursor: pointer; }
  #moves .m.cur { background: var(--accent); color: var(--accent-text); }
  #draw-offer { background: var(--card); border-radius: 10px; padding: 10px; text-align: center; }
  #promo { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center;
           background: rgba(0,0,0,.45); z-index: 10; }
  #promo .box { display: flex; gap: 6px; background: var(--bg); padding: 10px; border-radius: 12px; }
  #promo button { width: 64px; height: 64px; font-size: 40px; line-height: 1; padding: 0; background: var(--card); }
  #pgn-box { position: fixed; inset: 0; background: rgba(0,0,0,.5); display: flex; align-items: center; justify-content: center; z-index: 30; padding: 16px; }
  #pgn-box .box { background: var(--bg); border-radius: 12px; padding: 12px; width: 100%; max-width: 480px; }
  #pgn-box textarea { width: 100%; height: 180px; font: 12px ui-monospace, Menlo, monospace; background: var(--card); color: var(--text);
                      border: none; border-radius: 8px; padding: 8px; -webkit-user-select: text; user-select: text; }

  /* Analysis, rematch */
  #evalbar { position: relative; height: 16px; border-radius: 8px; background: #333; overflow: hidden; margin: 6px 0 0; }
  #evalfill { position: absolute; left: 0; top: 0; bottom: 0; background: #f0f0f0; transition: width .3s; }
  #evaltext { position: absolute; left: 0; right: 0; top: 0; text-align: center; font-size: 11px; line-height: 16px;
              color: #888; font-weight: 700; mix-blend-mode: difference; }
  #comment { background: var(--card); border-radius: 10px; padding: 8px 10px; margin: 8px 0; font-size: 14px; }
  #moves .m.q1 { color: #d9a400; } #moves .m.q2 { color: #e07b00; } #moves .m.q3 { color: var(--danger); }
  #moves .m.cur.q1, #moves .m.cur.q2, #moves .m.cur.q3 { color: var(--accent-text); }
  /* Review card: advantage graph, accuracy rings, move kinds, key moments */
  #review, #moments { background: var(--card); border-radius: 10px; padding: 8px 10px; margin: 8px 0; }
  #review h3, #moments h3 { font-size: 13px; color: var(--hint); font-weight: 600; margin: 2px 0 6px; }
  svg.adv { width: 100%; height: 76px; display: block; border-radius: 6px; background: #3b3b3b; cursor: pointer; }
  svg.adv .area { fill: #ededed; }
  svg.adv .mid { stroke: #8a8a8a; stroke-width: 1; stroke-dasharray: 3 3; vector-effect: non-scaling-stroke; }
  svg.adv .cur { stroke: var(--accent); stroke-width: 2; vector-effect: non-scaling-stroke; }
  svg.adv .dot { stroke-linecap: round; stroke-width: 7; vector-effect: non-scaling-stroke; }
  .rings { display: flex; justify-content: space-around; gap: 8px; margin: 10px 0 4px; }
  .ring { display: flex; align-items: center; gap: 8px; min-width: 0; }
  .ring svg { width: 48px; height: 48px; flex: none; }
  .ring .pct { font-weight: 700; font-size: 16px; }
  .ring .who { font-size: 12px; color: var(--hint); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 110px; }
  table.kinds { width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 6px; }
  table.kinds th { font-weight: 600; color: var(--hint); font-size: 12px; padding: 2px 0; }
  table.kinds td { padding: 3px 0; border-top: 1px solid var(--bg); }
  table.kinds .num { text-align: center; font-weight: 600; width: 64px; }
  table.kinds .ic { display: inline-block; width: 26px; font-weight: 700; }
  .k-best { color: #2f9e57; } .k-good { color: #7fb069; }
  .q1 { color: #d9a400; } .q2 { color: #e07b00; } .q3 { color: var(--danger); }
  .moment { display: flex; gap: 10px; align-items: center; padding: 8px 0; border-top: 1px solid var(--bg); cursor: pointer; }
  .moment:first-of-type { border-top: none; }
  .moment .bq { flex: none; width: 36px; text-align: center; font-weight: 700; border-radius: 6px; padding: 3px 0; color: #fff; }
  .bq1 { background: #d9a400; } .bq2 { background: #e07b00; } .bq3 { background: var(--danger); }
  .moment .mv { font-weight: 600; }
  .moment .sub { color: var(--hint); font-size: 13px; }
  /* AI review */
  #ai { background: var(--card); border-radius: 10px; padding: 8px 10px; margin: 8px 0; }
  #ai h3 { font-size: 13px; color: var(--hint); font-weight: 600; margin: 2px 0 6px; }
  #ai p { margin: 4px 0 8px; }
  #ai .turn { border-left: 3px solid var(--accent); padding-left: 8px; }
  #ai .tips-head { font-weight: 600; margin: 10px 0 4px; }
  #ai ul { margin: 0; padding-left: 20px; }
  #ai li { margin: 3px 0; }
  #ai .meta { color: var(--hint); font-size: 11px; margin-top: 8px; }
  #ai button { width: 100%; }
  #rematch-box { background: var(--card); border-radius: 10px; padding: 10px; text-align: center; margin: 8px 0; }

  /* New game */
  .new { background: var(--card); border-radius: 12px; padding: 12px; margin-bottom: 8px; }
  .new .head { display: flex; justify-content: space-between; align-items: baseline; font-weight: 600; margin-bottom: 6px; }
  .new .sub { color: var(--hint); font-size: 13px; font-weight: 400; }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; margin: 6px 0; }
  .chips button { flex: 1 0 auto; min-width: 34px; padding: 7px 6px; background: var(--bg); font-size: 14px; }
  .chips button.on { background: var(--accent); color: var(--accent-text); }
  .new .go { width: 100%; margin-top: 6px; }
  .level { display: flex; align-items: center; gap: 8px; margin: 6px 0; }
  .level .name { flex: 1; text-align: center; }
  .level .name b { font-size: 17px; }
  .level button { width: 40px; padding: 7px 0; background: var(--bg); font-size: 16px; }

  /* Profile */
  .prof-head { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; }
  .rating { font-size: 34px; font-weight: 700; }
  .grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px; text-align: center; }
  .grid .cell { background: var(--card); border-radius: 10px; padding: 8px 4px; }
  .grid .v { font-size: 18px; font-weight: 700; }
  .grid .k { font-size: 12px; color: var(--hint); }
  .card { background: var(--card); border-radius: 12px; padding: 10px 12px; margin-bottom: 8px; }
  .split { display: flex; justify-content: space-between; padding: 4px 0; }
  .opp { display: flex; justify-content: space-between; padding: 8px 0; border-bottom: 1px solid var(--bg); cursor: pointer; }
  .opp:last-child { border-bottom: none; }
  svg.graph { width: 100%; height: 110px; display: block; }
  svg.graph polyline { fill: none; stroke: var(--accent); stroke-width: 2; }
  svg.graph text { fill: var(--hint); font-size: 10px; }
</style>
</head>
<body>
<div class="wrap" id="app"><div class="error">Завантаження…</div></div>
<nav id="tabs" hidden>
  <button id="tab-games">♟ Партії<span class="badge" id="badge" hidden></span></button>
  <button id="tab-profile">👤 Профіль</button>
</nav>

<template id="game-tpl">
  <div id="strip"></div>
  <div class="player" id="top"><span class="dot"></span><span class="name"></span><span class="tag"></span></div>
  <div id="evalbar" hidden><div id="evalfill"></div><span id="evaltext"></span></div>
  <div id="board-box"><div id="board"></div></div>
  <div class="player" id="bottom"><span class="dot"></span><span class="name"></span><span class="tag"></span></div>
  <div id="status"></div>
  <div id="clock"></div>
  <div id="comment" hidden></div>
  <div id="review" hidden></div>
  <div id="ai" hidden></div>
  <div id="rematch-box" hidden></div>
  <div id="draw-offer" hidden>
    <div id="draw-text"></div>
    <div class="row" id="draw-actions"><button class="primary" id="draw-accept">Прийняти</button><button id="draw-decline">Відхилити</button></div>
  </div>
  <div class="row" id="nav">
    <button id="first">⏮</button><button id="prev">◀</button><button id="next">▶</button><button id="last">⏭</button><button id="flip">🔄</button>
  </div>
  <div id="moves"></div>
  <div id="moments" hidden></div>
  <div class="row" id="actions">
    <button id="hint" hidden>💡 Підказка</button>
    <button id="abort">🚫 Скасувати</button>
    <button id="offer-draw">🤝 Нічия</button>
    <button class="danger" id="resign">🏳️ Здатися</button>
    <button id="analyse" hidden>🔍 Аналіз</button>
    <button id="pgn">📋 Копіювати PGN</button>
  </div>
</template>

<script type="module">
  import { Chessground } from "https://cdn.jsdelivr.net/npm/chessground@9.2.1/+esm";
  import { Chess, SQUARES } from "https://cdn.jsdelivr.net/npm/chess.js@1.4.0/+esm";

  const tg = window.Telegram && window.Telegram.WebApp;
  const app = document.getElementById("app");
  const POLL_MS = 5000;
  const PROMO = { q: "♛", r: "♜", b: "♝", n: "♞" };
  const TERM = { win: "перемога", loss: "поразка", draw: "нічия", aborted: "скасовано" };
  const ICON = { win: "🏆", loss: "😔", draw: "🤝", aborted: "🚫" };
  const LEVEL_NAMES = ["новачок", "початківець", "аматор", "клубний", "досвідчений", "сильний", "майстер", "Stockfish"];
  // Engine settings per bot level; low levels also play a random legal move now and then.
  const LEVELS = [
    { skill: 0, depth: 1, ms: 50, random: 0.5 }, { skill: 2, depth: 2, ms: 100, random: 0.3 },
    { skill: 4, depth: 3, ms: 150, random: 0.15 }, { skill: 7, depth: 5, ms: 250, random: 0.05 },
    { skill: 10, depth: 8, ms: 400, random: 0 }, { skill: 13, depth: 11, ms: 600, random: 0 },
    { skill: 16, depth: 14, ms: 900, random: 0 }, { skill: 20, depth: 18, ms: 1500, random: 0 },
  ];

  // ── State ───────────────────────────────────────────────────────────────
  let route = null;        // { view: "games" } | { view: "game", id } | { view: "profile", user }
  let depth = 0;           // pages pushed inside the app, for the back button
  let lists = null;        // last /games answer: { active, finished }
  let game = null;         // the open game
  let cg = null;
  let viewPly = 0;
  let orientation = "white";
  let busy = false;
  let pollTimer = null, clockTimer = null, clockOffset = 0, expiredRefresh = false;
  let botThinking = false;
  // level: null = the player's own bot level from /games; a number once they change it with −/+.
  let newBot = { level: null, color: "r" };

  // ── Helpers ─────────────────────────────────────────────────────────────
  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }
  function haptic(kind) { try { if (tg && tg.HapticFeedback) tg.HapticFeedback.notificationOccurred(kind); } catch (e) {} }
  function alertMsg(text) { if (tg && tg.initData && tg.showAlert) tg.showAlert(text); else alert(text); }
  function confirmMsg(text) {
    return new Promise((resolve) => { if (tg && tg.initData && tg.showConfirm) tg.showConfirm(text, resolve); else resolve(confirm(text)); });
  }
  function fail(text) { app.replaceChildren(el("div", "error", text)); }
  function signed(n) { return (n >= 0 ? "+" : "−") + Math.abs(n); }
  function timeLeft(ms) {
    const s = Math.max(0, Math.floor(ms / 1000));
    const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
    const pad = (n) => String(n).padStart(2, "0");
    if (d) return d + " д " + h + " год";
    if (h) return h + ":" + pad(m) + ":" + pad(sec);
    return m + ":" + pad(sec);
  }
  function applyTheme() {
    if (!tg || !tg.initData) return;
    document.documentElement.dataset.theme = tg.colorScheme;
    try { tg.setHeaderColor("bg_color"); tg.setBackgroundColor("bg_color"); } catch (e) {}
  }
  async function post(path, payload) {
    const res = await fetch("/chess/api/" + path, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(Object.assign({ initData: tg.initData }, payload || {})),
    });
    const data = await res.json().catch(() => ({ ok: false, reason: "HTTP " + res.status }));
    if (!data.ok) throw new Error(data.reason || "Помилка");
    return data;
  }
  function stopTimers() { clearTimeout(pollTimer); clearTimeout(clockTimer); }

  // ── Routing ─────────────────────────────────────────────────────────────
  function routeFromUrl() {
    const q = new URLSearchParams(location.search);
    if (q.get("game")) return { view: "game", id: q.get("game") };
    if (q.get("profile")) return { view: "profile", user: Number(q.get("profile")) || null };
    if (q.get("tab") === "profile") return { view: "profile", user: null };
    if (q.get("tab") === "games" || q.get("lobby")) return { view: "games" };
    const sp = tg && tg.initDataUnsafe && tg.initDataUnsafe.start_param;
    if (sp && /^[0-9a-f]{16}$/.test(sp)) return { view: "game", id: sp };
    if (sp && /^p_[0-9]+$/.test(sp)) return { view: "profile", user: Number(sp.slice(2)) };
    if (sp === "new") return { view: "games" };
    return { view: "games" };
  }
  function urlFor(r) {
    if (r.view === "game") return "/chess?game=" + r.id;
    if (r.view === "profile") return r.user ? "/chess?profile=" + r.user : "/chess?tab=profile";
    return "/chess?tab=games";
  }
  function go(r, replace) {
    if (replace) history.replaceState({ r: r, depth: depth }, "", urlFor(r));
    else { depth++; history.pushState({ r: r, depth: depth }, "", urlFor(r)); }
    show(r);
  }
  window.addEventListener("popstate", (e) => {
    depth = e.state && typeof e.state.depth === "number" ? e.state.depth : 0;
    show(e.state && e.state.r ? e.state.r : routeFromUrl());
  });
  function syncChrome() {
    document.getElementById("tabs").hidden = false;
    document.getElementById("tab-games").classList.toggle("on", route.view !== "profile");
    document.getElementById("tab-profile").classList.toggle("on", route.view === "profile" && !route.user);
    const mine = lists ? lists.active.filter((g) => g.your_turn).length : 0;
    const badge = document.getElementById("badge");
    badge.hidden = !mine;
    badge.textContent = mine;
    if (tg && tg.BackButton) { if (depth > 0) tg.BackButton.show(); else tg.BackButton.hide(); }
  }
  async function show(r) {
    stopTimers();
    if (cg) { try { cg.destroy(); } catch (e) {} cg = null; }
    route = r;
    syncChrome();
    window.scrollTo(0, 0);
    try {
      if (r.view === "game") await showGame(r.id);
      else if (r.view === "profile") await showProfile(r.user);
      else await showGames();
    } catch (e) {
      fail("⚠️ " + e.message);
    }
    syncChrome();
  }
  async function refreshLists() {
    try { lists = await post("games"); } catch (e) { if (!lists) lists = { active: [], finished: [] }; }
    return lists;
  }

  // ── Games tab ───────────────────────────────────────────────────────────
  function gameItem(g) {
    const item = el("div", "game" + (g.your_turn ? " mine" : ""));
    let icon, bits = [];
    if (g.status === "active") {
      icon = g.your_turn ? "🟢" : "⏳";
      bits.push(g.your_turn ? "твій хід" : "хід суперника");
      if (g.turn_deadline) {
        const left = Date.parse(g.turn_deadline) - Date.now();
        bits.push(left > 0 ? "⏳ " + timeLeft(left) : "час вийшов");
      } else bits.push(g.time_control);
    } else {
      icon = ICON[g.outcome] || "🏁";
      bits.push(TERM[g.outcome] || "завершено");
      if (g.termination_label && g.outcome !== "aborted") bits.push(g.termination_label.toLowerCase());
    }
    if (g.mode === "bot") bits.push("🤖 тренування");
    else if (g.mode === "random") bits.push("🌍 випадковий суперник");
    else if (g.chat_title) bits.push(g.chat_title);
    const body = el("div", "body");
    body.append(el("div", "title", (g.color === "w" ? "⚪ " : "⚫ ") + "проти " + g.opponent_name), el("div", "meta", bits.join(" · ")));
    item.append(el("div", "icon", icon), body);
    if (g.rating_delta !== null && g.rating_delta !== undefined) {
      item.append(el("div", "side " + (g.rating_delta >= 0 ? "up" : "down"), signed(g.rating_delta)));
    }
    item.onclick = () => go({ view: "game", id: g.id });
    return item;
  }
  function chipRow(options, current, onPick) {
    const row = el("div", "chips");
    options.forEach((o) => {
      const b = el("button", o.value === current ? "on" : "", o.label);
      b.onclick = () => onPick(o.value);
      row.append(b);
    });
    return row;
  }
  function botCard() {
    const card = el("div", "new");
    const draw = () => {
      card.replaceChildren();
      const own = (lists && lists.bot_level) || 3;
      const level = newBot.level || own;
      const head = el("div", "head");
      head.append(el("span", "", "🤖 Гра з ботом"), el("span", "sub", "без рейтингу, без ліміту часу"));
      const row = el("div", "level");
      const minus = el("button", "", "−"), plus = el("button", "", "+");
      minus.disabled = level <= 1;
      plus.disabled = level >= LEVEL_NAMES.length;
      const step = (d) => { newBot.level = Math.min(LEVEL_NAMES.length, Math.max(1, level + d)); draw(); };
      minus.onclick = () => step(-1);
      plus.onclick = () => step(1);
      const name = el("div", "name");
      name.append(el("b", "", "Рівень " + level), document.createTextNode(" · " + LEVEL_NAMES[level - 1]));
      row.append(minus, name, plus);
      const note = el("div", "hint", level === own
        ? "Перемога — рівень вище, поразка — нижче."
        : "Твій рівень — " + own + ". Результат зсуне рівень від обраного.");
      const start = el("button", "primary go", "▶ Грати");
      start.onclick = async () => {
        start.disabled = true;
        try {
          const body = { color: newBot.color === "r" ? undefined : newBot.color };
          if (newBot.level && newBot.level !== own) body.level = newBot.level;
          const data = await post("bot/new", body);
          newBot.level = null;
          lists = null;
          go({ view: "game", id: data.game.id });
        } catch (e) { alertMsg(e.message); start.disabled = false; }
      };
      card.append(head, row, note,
        chipRow([{ value: "w", label: "⚪ Білі" }, { value: "r", label: "🎲" }, { value: "b", label: "⚫ Чорні" }], newBot.color,
          (v) => { newBot.color = v; draw(); }),
        start);
    };
    draw();
    return card;
  }
  function randomCard() {
    const card = el("div", "new");
    const head = el("div", "head");
    head.append(el("span", "", "🌍 Випадковий суперник"), el("span", "sub", "з будь-якого чату · рейтингова · 1 день на хід"));
    card.append(head);
    const seeking = lists && lists.seeking;
    if (seeking) {
      const mins = Math.max(1, Math.round((Date.now() - Date.parse(seeking.since)) / 60000));
      card.append(el("div", "hint", "⏳ Шукаємо суперника близького рейтингу (" + (mins < 60 ? mins + " хв" : Math.round(mins / 60) + " год") +
        "). Напишемо в особисті, щойно знайдемо — перевір, що ти натиснув Start у боті."));
      const cancel = el("button", "go", "Скасувати пошук");
      cancel.onclick = async () => {
        cancel.disabled = true;
        try { await post("seek/cancel"); await refreshLists(); show(route); } catch (e) { alertMsg(e.message); cancel.disabled = false; }
      };
      card.append(cancel);
    } else {
      card.append(el("div", "hint", "Підберемо гравця з рейтингом, близьким до твого. Якщо зараз нікого немає — чекаємо до доби."));
      const find = el("button", "primary go", "Шукати суперника");
      find.onclick = async () => {
        find.disabled = true;
        try {
          const data = await post("seek");
          if (data.status === "matched") { haptic("success"); lists = null; go({ view: "game", id: data.game_id }); return; }
          await refreshLists();
          show(route);
        } catch (e) { alertMsg(e.message); find.disabled = false; }
      };
      card.append(find);
    }
    return card;
  }

  async function showGames() {
    await refreshLists();
    if (route.view !== "games") return;
    app.replaceChildren(el("h1", "", "♟ Мої партії"));
    app.append(el("h2", "", "Нова гра"));
    app.append(botCard(), randomCard());
    app.append(el("h2", "", "Активні"));
    if (!lists.active.length) app.append(el("div", "empty", "Активних партій немає. Почни нову вище або надішли /chess у групі."));
    lists.active.forEach((g) => app.append(gameItem(g)));
    if (lists.finished.length) {
      app.append(el("h2", "", "Нещодавно завершені"));
      lists.finished.forEach((g) => app.append(gameItem(g)));
      const more = el("button", "", "Уся історія → Профіль");
      more.style.width = "100%";
      more.onclick = () => go({ view: "profile", user: null });
      app.append(more);
    }
  }

  // ── Engine (bot games) ──────────────────────────────────────────────────
  let engine = null, engineFailed = false;
  function getEngine() {
    if (engine || engineFailed) return engine;
    try {
      engine = new Worker("/chess/engine/stockfish.wasm.js");
      engine.onerror = () => { engineFailed = true; engine = null; };
      engine.postMessage("uci");
    } catch (e) { engineFailed = true; engine = null; }
    return engine;
  }
  // One search at a time (bot moves, hints and analysis share the engine).
  let engineQueue = Promise.resolve();
  // Resolves { best, cp, mate } from the side to move's point of view (best null when no legal move).
  function engineSearch(fen, opts) {
    const run = () => new Promise((resolve, reject) => {
      const w = getEngine();
      if (!w) return reject(new Error("engine unavailable"));
      let cp = null, mate = null;
      const timer = setTimeout(() => { w.removeEventListener("message", onMsg); w.postMessage("stop"); reject(new Error("engine timeout")); }, 20000);
      function onMsg(ev) {
        const line = String(ev.data || "");
        const mainLine = line.indexOf(" multipv ") < 0 || line.indexOf(" multipv 1 ") > 0;
        if (line.indexOf("info") === 0 && line.indexOf(" score ") > 0 && mainLine) {
          const m = / score (cp|mate) (-?[0-9]+)/.exec(line);
          if (m) { if (m[1] === "cp") { cp = Number(m[2]); mate = null; } else { mate = Number(m[2]); cp = null; } }
        }
        if (line.indexOf("bestmove") !== 0) return;
        clearTimeout(timer);
        w.removeEventListener("message", onMsg);
        const uci = line.split(" ")[1];
        resolve({ best: uci && uci !== "(none)" ? uci : null, cp: cp, mate: mate });
      }
      w.addEventListener("message", onMsg);
      w.postMessage("setoption name Skill Level value " + opts.skill);
      w.postMessage("position fen " + fen);
      w.postMessage("go depth " + opts.depth + " movetime " + opts.ms);
    });
    const next = engineQueue.then(run, run);
    engineQueue = next.catch(() => {});
    return next;
  }
  async function engineMove(fen, level) {
    const L = LEVELS[level - 1] || LEVELS[0];
    const r = await engineSearch(fen, L);
    if (!r.best) throw new Error("no move");
    return r.best;
  }
  // Without the engine (old browser, blocked download): take the best capture, else a random move.
  function fallbackMove(chess) {
    const value = { p: 1, n: 3, b: 3, r: 5, q: 9, k: 0 };
    const moves = chess.moves({ verbose: true });
    let best = null, bestScore = -1;
    moves.forEach((m) => {
      const score = (m.captured ? value[m.captured] : 0) + Math.random() * 0.5;
      if (score > bestScore) { best = m; bestScore = score; }
    });
    return best.from + best.to + (best.promotion || "");
  }
  async function chooseBotMove() {
    const chess = new Chess(game.fen);
    const L = LEVELS[(game.bot_level || 1) - 1];
    const moves = chess.moves({ verbose: true });
    if (L.random && Math.random() < L.random) {
      const m = moves[Math.floor(Math.random() * moves.length)];
      return m.from + m.to + (m.promotion || "");
    }
    try { return await engineMove(game.fen, game.bot_level || 1); } catch (e) { return fallbackMove(chess); }
  }
  function botToMove() {
    return game && game.mode === "bot" && game.status === "active" && game.turn === game.bot_color;
  }
  async function maybeBotMove() {
    if (!botToMove() || botThinking || busy) return;
    botThinking = true;
    const id = game.id, ply = game.ply;
    renderStatus();
    const started = Date.now();
    try {
      const uci = await chooseBotMove();
      const wait = 500 - (Date.now() - started);
      if (wait > 0) await new Promise((r) => setTimeout(r, wait));
      if (!game || game.id !== id || game.ply !== ply) return;
      const data = await post("move", { game_id: id, ply: ply, uci: uci, as_bot: true });
      botThinking = false;
      setGame(data.game);
      haptic("success");
    } catch (e) {
      try { if (game && game.id === id) setGame(await gameApi("game")); } catch (ignored) {}
    } finally {
      botThinking = false;
      if (route.view === "game") render();
    }
  }

  // ── Game view ───────────────────────────────────────────────────────────
  function colorName(c) { return c === "w" ? "white" : "black"; }
  function isLive() { return viewPly === game.ply; }
  function myTurn() { return game.status === "active" && game.you && game.turn === game.you; }
  function positionAt(n) {
    const chess = new Chess();
    for (let i = 0; i < n; i++) {
      const u = game.uci_moves[i];
      chess.move({ from: u.slice(0, 2), to: u.slice(2, 4), promotion: u[4] });
    }
    return chess;
  }
  function legalDests(chess) {
    const dests = new Map();
    for (const square of SQUARES) {
      const moves = chess.moves({ square: square, verbose: true });
      if (moves.length) dests.set(square, moves.map((m) => m.to));
    }
    return dests;
  }
  async function gameApi(path, payload) {
    const data = await post(path, Object.assign({ game_id: game ? game.id : route.id }, payload || {}));
    return data.game;
  }

  function renderStrip() {
    const strip = document.getElementById("strip");
    strip.replaceChildren();
    const active = (lists && lists.active) || [];
    const others = active.filter((g) => g.id !== game.id);
    if (!others.length) { strip.hidden = true; return; }
    strip.hidden = false;
    const chips = active.some((g) => g.id === game.id) ? active : [summaryOfOpen()].concat(active);
    chips.forEach((g) => {
      const chip = el("div", "chip" + (g.id === game.id ? " on" : "") + (g.your_turn ? " mine" : ""),
        (g.your_turn ? "🟢 " : "") + g.opponent_name);
      chip.onclick = () => { if (g.id !== game.id) go({ view: "game", id: g.id }, true); };
      strip.append(chip);
    });
    const on = strip.querySelector(".on");
    if (on) on.scrollIntoView({ inline: "nearest", block: "nearest" });
  }
  function summaryOfOpen() {
    const you = game.you || "w";
    return { id: game.id, opponent_name: you === "w" ? game.black.name : game.white.name, your_turn: myTurn() };
  }

  function renderPlayer(id, color) {
    const box = document.getElementById(id);
    const p = color === "w" ? game.white : game.black;
    box.querySelector(".dot").className = "dot " + color;
    const name = box.querySelector(".name");
    name.textContent = p.name;
    name.onclick = p.id > 0 ? () => go({ view: "profile", user: p.id }) : null;
    const bits = [];
    if (game.rated && p.rating !== null && p.rating !== undefined) {
      bits.push(p.delta !== null && p.delta !== undefined ? (p.rating + p.delta) + " (" + signed(p.delta) + ")" : String(p.rating));
    }
    if (game.you === color) bits.push("ви");
    if (game.status === "finished" && game.result) {
      bits.push(game.result === "1/2-1/2" ? "½" : ((game.result === "1-0") === (color === "w") ? "1" : "0"));
    }
    box.querySelector(".tag").textContent = bits.join(" · ");
    box.classList.toggle("turn", game.status === "active" && game.turn === color);
  }
  function renderStatus() {
    const s = document.getElementById("status");
    s.className = "";
    if (game.status === "finished") {
      let text = "🏁 " + (game.termination_label || "Партію завершено") + " · ";
      if (!game.result) text = "🚫 Партію скасовано";
      else if (game.result === "1/2-1/2") text += "нічия";
      else text += "перемога " + (game.result === "1-0" ? game.white.name : game.black.name);
      s.textContent = text;
    } else if (!isLive()) {
      s.className = "hint";
      s.textContent = "Перегляд: хід " + viewPly + " з " + game.ply;
    } else if (botToMove()) {
      s.className = "hint";
      s.textContent = "🤖 Бот думає…";
    } else if (myTurn()) {
      s.textContent = game.in_check ? "Ваш хід — шах!" : "Ваш хід";
    } else if (game.you) {
      s.className = "hint";
      s.textContent = "Хід суперника…";
    } else {
      s.className = "hint";
      s.textContent = "Ходять " + (game.turn === "w" ? game.white.name : game.black.name) + " (ви глядач)";
    }
  }
  function renderClock() {
    const c = document.getElementById("clock");
    clearTimeout(clockTimer);
    let text = game.mode === "bot"
      ? "🤖 Рівень " + game.bot_level + " (" + LEVEL_NAMES[(game.bot_level || 1) - 1] + ") · без рейтингу"
      : "⏱ " + game.time_control + (game.rated ? " · 🏆 рейтингова" : " · 🤝 товариська") + (game.mode === "random" ? " · 🌍" : "");
    c.classList.remove("low");
    if (game.status === "active" && game.turn_deadline) {
      const left = Date.parse(game.turn_deadline) - (Date.now() + clockOffset);
      const who = game.you ? (game.turn === game.you ? "у вас" : "у суперника") : "на хід";
      text += " · ⏳ " + who + " " + timeLeft(left);
      c.classList.toggle("low", left < game.per_move_secs * 200);
      if (left > 0) clockTimer = setTimeout(renderClock, 1000);
      else if (!expiredRefresh) { expiredRefresh = true; gameApi("game").then(setGame).catch(() => {}); }
    }
    c.textContent = text;
  }
  function renderMoves() {
    const box = document.getElementById("moves");
    box.replaceChildren();
    if (!game.moves.length) { box.textContent = "Ходів ще немає"; box.style.color = "var(--hint)"; return; }
    box.style.color = "";
    game.moves.forEach((san, i) => {
      if (i % 2 === 0) box.append(el("span", "n", (i / 2 + 1) + "."));
      const a = analysisFor();
      const q = a && a.marks[i] ? a.marks[i] : 0;
      const m = el("span", "m" + (i + 1 === viewPly ? " cur" : "") + (q ? " q" + q : ""), san + (q ? MARKS[q] : ""));
      m.onclick = () => { viewPly = i + 1; render(); };
      box.append(m);
    });
    const cur = box.querySelector(".cur");
    if (cur) cur.scrollIntoView({ block: "nearest", inline: "nearest" });
  }
  function renderDrawOffer() {
    const box = document.getElementById("draw-offer");
    const offer = game.status === "active" ? game.draw_offer_by : null;
    box.hidden = !offer;
    if (!offer) return;
    const mine = Boolean(game.you) && offer === (game.you === "w" ? game.white.id : game.black.id);
    document.getElementById("draw-text").textContent = mine
      ? "Ви запропонували нічию. Чекаємо на відповідь."
      : (offer === game.white.id ? game.white.name : game.black.name) + " пропонує нічию";
    document.getElementById("draw-actions").hidden = mine || !game.you;
  }
  function renderBoard() {
    const chess = positionAt(viewPly);
    const lastUci = viewPly > 0 ? game.uci_moves[viewPly - 1] : null;
    const canMove = isLive() && myTurn() && !busy;
    cg.set({
      fen: chess.fen(), orientation: orientation, turnColor: colorName(chess.turn()),
      lastMove: lastUci ? [lastUci.slice(0, 2), lastUci.slice(2, 4)] : undefined,
      check: chess.inCheck() ? colorName(chess.turn()) : false,
      viewOnly: !canMove,
      movable: { color: canMove ? colorName(game.you) : undefined, dests: canMove ? legalDests(chess) : new Map() },
    });
    const shapes = [];
    const a = analysisFor();
    const arrow = (uci, brush) => shapes.push({ orig: uci.slice(0, 2), dest: uci.slice(2, 4), brush: brush });
    if (a && viewPly > 0 && a.marks[viewPly - 1]) {
      // A mistake: the move played in red, what was better in green.
      arrow(game.uci_moves[viewPly - 1], "red");
      if (a.evals[viewPly - 1].best) arrow(a.evals[viewPly - 1].best, "green");
    } else if (a && a.evals[viewPly] && a.evals[viewPly].best) {
      arrow(a.evals[viewPly].best, "green");
    }
    if (hint && hint.ply === game.ply && isLive()) shapes.push({ orig: hint.uci.slice(0, 2), dest: hint.uci.slice(2, 4), brush: "blue" });
    cg.setAutoShapes(shapes);
  }
  function render() {
    if (route.view !== "game" || !game) return;
    const bottom = orientation === "white" ? "w" : "b";
    renderStrip();
    renderPlayer("top", bottom === "w" ? "b" : "w");
    renderPlayer("bottom", bottom);
    renderStatus();
    renderClock();
    renderMoves();
    renderDrawOffer();
    renderBoard();
    const active = game.status === "active" && Boolean(game.you);
    document.getElementById("moves").classList.toggle("line", active);
    document.getElementById("resign").hidden = !active;
    document.getElementById("pgn").hidden = active;
    document.getElementById("abort").hidden = !active || !game.can_abort;
    document.getElementById("abort").disabled = busy;
    document.getElementById("offer-draw").disabled = busy || Boolean(game.draw_offer_by);
    document.getElementById("offer-draw").hidden = !active || game.mode === "bot";
    document.getElementById("resign").disabled = busy;
    document.getElementById("first").disabled = viewPly === 0;
    document.getElementById("prev").disabled = viewPly === 0;
    document.getElementById("next").disabled = viewPly === game.ply;
    document.getElementById("last").disabled = viewPly === game.ply;
    renderAnalysis();
    renderRematch();
    const hintBtn = document.getElementById("hint");
    hintBtn.hidden = !(game.mode === "bot" && myTurn() && isLive());
    hintBtn.disabled = busy || hintBusy;
    const analyseBtn = document.getElementById("analyse");
    analyseBtn.hidden = game.status !== "finished" || !game.ply || Boolean(analysisFor());
    analyseBtn.disabled = analysing;
    if (analysing) analyseBtn.textContent = "⏳ Аналіз " + analysing;
    else analyseBtn.textContent = "🔍 Аналіз";
    schedulePoll();
    if (botToMove()) setTimeout(maybeBotMove, 0);
  }
  // ── Analysis ────────────────────────────────────────────────────────────
  const MARKS = ["", "?!", "?", "??"];
  const MARK_WORDS = ["", "неточність", "помилка", "груба помилка"];
  const analyses = {};       // game id -> { evals: [{ cp (white's view), best, bestSan }], marks, accuracy }
  let analysing = "";        // progress text while running
  let hint = null, hintBusy = false;
  function analysisFor() { return game ? analyses[game.id] || null : null; }
  function winPct(cp) { return 50 + 50 * (2 / (1 + Math.exp(-0.00368208 * cp)) - 1); }
  function clampCp(r, sideToMove) {
    let cp = r.mate !== null ? (r.mate > 0 ? 1000 : -1000) : Math.max(-1000, Math.min(1000, r.cp || 0));
    return sideToMove === "w" ? cp : -cp;
  }
  function evalText(e) {
    if (e.mate === 0) return e.cp > 0 ? "1–0 · мат" : "0–1 · мат";
    if (e.mate !== null && e.mate !== undefined) return (e.mate > 0 ? "+" : "−") + "M" + Math.abs(e.mate);
    const v = e.cp / 100;
    return (v >= 0 ? "+" : "−") + Math.abs(v).toFixed(1);
  }
  async function analyse() {
    const id = game.id, total = game.ply;
    const uci = game.uci_moves.slice();
    const chess = new Chess();
    const evals = [];
    try {
      for (let i = 0; i <= total; i++) {
        analysing = i + "/" + total;
        if (route.view === "game" && game && game.id === id) render();
        const fen = chess.fen();
        const turn = chess.turn();
        let e;
        if (chess.isCheckmate()) e = { cp: turn === "w" ? -1000 : 1000, mate: 0, best: null };
        else if (chess.isGameOver()) e = { cp: 0, mate: null, best: null };
        else {
          const r = await engineSearch(fen, { skill: 20, depth: 12, ms: 400 });
          const whiteMate = r.mate === null ? null : (turn === "w" ? r.mate : -r.mate);
          e = { cp: clampCp(r, turn), mate: whiteMate, best: r.best };
          if (r.best) {
            const tmp = new Chess(fen);
            try { e.bestSan = tmp.move({ from: r.best.slice(0, 2), to: r.best.slice(2, 4), promotion: r.best[4] }).san; } catch (x) {}
          }
        }
        evals.push(e);
        if (i < total) chess.move({ from: uci[i].slice(0, 2), to: uci[i].slice(2, 4), promotion: uci[i][4] });
      }
    } catch (err) {
      analysing = "";
      alertMsg("Аналіз недоступний: " + err.message);
      if (route.view === "game") render();
      return;
    }
    analyses[id] = buildAnalysis(evals, uci);
    analysing = "";
    haptic("success");
    if (route.view === "game" && game && game.id === id) render();
    // Share it: the opponent and anyone else who opens the game gets it without running the engine.
    if (game && game.id === id && game.you) {
      post("analysis", { game_id: id, evals: evals.map((e) => ({ cp: e.cp, mate: e.mate, best: e.best })) })
        .then((data) => { setGame(data.game); if (canAskAi()) requestReview(); })
        .catch(() => {});
    }
  }
  // Marks, accuracy and key moments from one evaluation per position (white's view).
  function buildAnalysis(evals, uci) {
    const total = uci.length, marks = [], drops = [], best = [], acc = { w: [], b: [] };
    for (let i = 0; i < total; i++) {
      const mover = i % 2 === 0 ? "w" : "b";
      // How much the mover's winning chances dropped with this move.
      const before = mover === "w" ? winPct(evals[i].cp) : 100 - winPct(evals[i].cp);
      const after = mover === "w" ? winPct(evals[i + 1].cp) : 100 - winPct(evals[i + 1].cp);
      const drop = Math.max(0, before - after);
      const playedBest = Boolean(evals[i].best) && evals[i].best === uci[i];
      drops.push(drop);
      best.push(playedBest);
      marks.push(playedBest ? 0 : drop >= 30 ? 3 : drop >= 20 ? 2 : drop >= 10 ? 1 : 0);
      acc[mover].push(Math.max(0, Math.min(100, 103.1668 * Math.exp(-0.04354 * drop) - 3.1669)));
    }
    const mean = (xs) => xs.length ? Math.round(xs.reduce((x, y) => x + y, 0) / xs.length) : null;
    // Key moments: the biggest swings among marked moves, shown in game order.
    const moments = marks.map((q, i) => i).filter((i) => marks[i] >= 2);
    const pool = moments.length ? moments : marks.map((q, i) => i).filter((i) => marks[i] >= 1);
    pool.sort((x, y) => drops[y] - drops[x]);
    return {
      evals: evals, marks: marks, drops: drops, best: best,
      accuracy: { w: mean(acc.w), b: mean(acc.b) },
      moments: pool.slice(0, 3).sort((x, y) => x - y),
    };
  }
  function renderAnalysis() {
    const a = analysisFor();
    const bar = document.getElementById("evalbar"), box = document.getElementById("comment");
    bar.hidden = !a;
    box.hidden = !a;
    if (!a) {
      ["review", "moments", "ai"].forEach((name) => { document.getElementById(name).hidden = true; });
      return;
    }
    const e = a.evals[viewPly];
    const pct = winPct(e.cp);
    document.getElementById("evalfill").style.width = (orientation === "white" ? pct : 100 - pct) + "%";
    if (orientation !== "white") { document.getElementById("evalfill").style.left = "auto"; document.getElementById("evalfill").style.right = "0"; }
    else { document.getElementById("evalfill").style.left = "0"; document.getElementById("evalfill").style.right = "auto"; }
    document.getElementById("evaltext").textContent = evalText(e);
    box.replaceChildren();
    let text;
    if (viewPly === 0) text = "Початкова позиція. Зелена стрілка — найкращий хід.";
    else {
      const i = viewPly - 1, q = a.marks[i];
      const label = moveLabel(i);
      const prev = a.evals[i];
      if (q) text = label + MARKS[q] + " — " + MARK_WORDS[q] + "." + (prev.bestSan ? " Краще було " + prev.bestSan + " (зелена стрілка)." : "");
      else text = label + (a.best[i] ? " ★ — найкращий хід." : " — добрий хід.");
    }
    box.append(el("div", "", text));
    renderReview(a);
    renderMoments(a);
    renderAi();
  }
  // ── AI review (summary, turning point, tips) ───────────────────────────
  let aiBusy = "";   // game id while its review is being written
  function canAskAi() { return Boolean(game && game.you && game.analysis && !game.ai_review && lists && lists.ai); }
  async function requestReview() {
    const id = game.id;
    if (aiBusy) return;
    aiBusy = id;
    render();
    try {
      const data = await post("review", { game_id: id });
      aiBusy = "";
      haptic("success");
      setGame(data.game);
    } catch (e) {
      aiBusy = "";
      if (game && game.id === id) { alertMsg(e.message); render(); }
    }
  }
  function renderAi() {
    const box = document.getElementById("ai");
    const r = game.ai_review;
    box.replaceChildren();
    if (!r) {
      box.hidden = !canAskAi() && aiBusy !== game.id;
      if (box.hidden) return;
      const b = el("button", "primary", aiBusy === game.id ? "⏳ ШІ розбирає партію…" : "🧠 Розбір від ШІ");
      b.disabled = Boolean(aiBusy);
      b.onclick = requestReview;
      box.append(b);
      return;
    }
    box.hidden = false;
    box.append(el("h3", "", "🧠 Розбір від ШІ"), el("p", "", r.summary));
    if (r.turning_point) box.append(el("p", "turn", "⚡ " + r.turning_point));
    // Your own tips first.
    const sides = game.you === "b" ? ["b", "w"] : ["w", "b"];
    sides.forEach((side) => {
      const tips = r.tips[side] || [];
      if (!tips.length) return;
      const name = side === "w" ? game.white.name : game.black.name;
      const mine = game.you === side;
      box.append(el("div", "tips-head", (side === "w" ? "⚪ " : "⚫ ") + (mine ? "Поради вам" : name + " · поради")));
      const ul = el("ul");
      tips.forEach((tip) => ul.append(el("li", "", tip)));
      box.append(ul);
    });
    box.append(el("div", "meta", "Текст написав ШІ за оцінками Stockfish, він може помилятися."));
  }
  const SVG_NS = "http://www.w3.org/2000/svg";
  function svgEl(tag, attrs) {
    const node = document.createElementNS(SVG_NS, tag);
    Object.keys(attrs || {}).forEach((k) => node.setAttribute(k, attrs[k]));
    return node;
  }
  function moveLabel(i) { return (Math.floor(i / 2) + 1) + (i % 2 === 0 ? ". " : "… ") + game.moves[i]; }
  // Advantage graph: white's winning chances after every move; tap to jump to a move.
  function advantageGraph(a) {
    const W = 300, H = 76, total = a.evals.length - 1;
    const x = (i) => total ? (i / total) * W : 0;
    const y = (cp) => H - (winPct(cp) / 100) * H;
    const svg = svgEl("svg", { class: "adv", viewBox: "0 0 " + W + " " + H, preserveAspectRatio: "none" });
    const pts = a.evals.map((e, i) => x(i).toFixed(1) + "," + y(e.cp).toFixed(1));
    svg.append(svgEl("polygon", { class: "area", points: "0," + H + " " + pts.join(" ") + " " + W + "," + H }));
    svg.append(svgEl("line", { class: "mid", x1: 0, y1: H / 2, x2: W, y2: H / 2 }));
    svg.append(svgEl("line", { class: "cur", x1: x(viewPly), y1: 0, x2: x(viewPly), y2: H }));
    const colors = ["", "#d9a400", "#e07b00", "#e53935"];
    a.marks.forEach((q, i) => {
      if (q < 2) return;
      const px = x(i + 1), py = y(a.evals[i + 1].cp);
      svg.append(svgEl("line", { class: "dot", x1: px, y1: py, x2: px, y2: py, stroke: colors[q] }));
    });
    svg.onclick = (ev) => {
      const r = svg.getBoundingClientRect();
      viewPly = Math.max(0, Math.min(total, Math.round(((ev.clientX - r.left) / r.width) * total)));
      render();
    };
    return svg;
  }
  function accuracyRing(pct, name, color) {
    const box = el("div", "ring");
    const svg = svgEl("svg", { viewBox: "0 0 48 48" });
    const c = 2 * Math.PI * 20, v = pct === null ? 0 : pct;
    svg.append(svgEl("circle", { cx: 24, cy: 24, r: 20, fill: "none", stroke: "var(--bg)", "stroke-width": 6 }));
    svg.append(svgEl("circle", { cx: 24, cy: 24, r: 20, fill: "none", "stroke-width": 6, "stroke-linecap": "round",
      stroke: v >= 80 ? "#2f9e57" : v >= 60 ? "#d9a400" : "#e53935",
      "stroke-dasharray": (c * v / 100).toFixed(1) + " " + c.toFixed(1), transform: "rotate(-90 24 24)" }));
    const t = svgEl("text", { x: 24, y: 28, "text-anchor": "middle", "font-size": 12, fill: "var(--text)" });
    t.textContent = color === "w" ? "⚪" : "⚫";
    svg.append(t);
    const txt = el("div");
    txt.append(el("div", "pct", pct === null ? "—" : pct + "%"), el("div", "who", name));
    box.append(svg, txt);
    return box;
  }
  const KINDS = [
    { icon: "★", name: "Найкращі", cls: "k-best", test: (a, i) => a.best[i] },
    { icon: "✓", name: "Добрі", cls: "k-good", test: (a, i) => !a.best[i] && !a.marks[i] },
    { icon: "?!", name: "Неточності", cls: "q1", test: (a, i) => a.marks[i] === 1 },
    { icon: "?", name: "Помилки", cls: "q2", test: (a, i) => a.marks[i] === 2 },
    { icon: "??", name: "Грубі помилки", cls: "q3", test: (a, i) => a.marks[i] === 3 },
  ];
  function renderReview(a) {
    const box = document.getElementById("review");
    box.hidden = false;
    box.replaceChildren(el("h3", "", "📈 Перевага по ходах"), advantageGraph(a));
    const rings = el("div", "rings");
    rings.append(accuracyRing(a.accuracy.w, game.white.name, "w"), accuracyRing(a.accuracy.b, game.black.name, "b"));
    box.append(rings);
    const table = el("table", "kinds");
    const head = el("tr");
    head.append(el("th", ""), el("th", "num", "⚪"), el("th", "num", "⚫"));
    table.append(head);
    KINDS.forEach((k) => {
      const count = (color) => a.marks.filter((m, i) => (i % 2 === 0) === (color === "w") && k.test(a, i)).length;
      const tr = el("tr");
      const name = el("td");
      name.append(el("span", "ic " + k.cls, k.icon), document.createTextNode(k.name));
      tr.append(name, el("td", "num", String(count("w"))), el("td", "num", String(count("b"))));
      table.append(tr);
    });
    box.append(table);
  }
  function renderMoments(a) {
    const box = document.getElementById("moments");
    box.hidden = !a.moments.length;
    if (!a.moments.length) return;
    box.replaceChildren(el("h3", "", "⚡ Ключові моменти"));
    a.moments.forEach((i) => {
      const q = a.marks[i];
      const row = el("div", "moment");
      const body = el("div");
      const mover = i % 2 === 0 ? game.white.name : game.black.name;
      const before = i % 2 === 0 ? winPct(a.evals[i].cp) : 100 - winPct(a.evals[i].cp);
      const after = i % 2 === 0 ? winPct(a.evals[i + 1].cp) : 100 - winPct(a.evals[i + 1].cp);
      body.append(el("div", "mv", moveLabel(i) + MARKS[q] + " · " + mover));
      body.append(el("div", "sub", "Шанси: " + Math.round(before) + "% → " + Math.round(after) + "%"
        + (a.evals[i].bestSan ? " · краще " + a.evals[i].bestSan : "")));
      row.append(el("div", "bq bq" + q, MARKS[q]), body);
      row.onclick = () => { viewPly = i + 1; render(); window.scrollTo({ top: 0, behavior: "smooth" }); };
      box.append(row);
    });
  }
  async function showHint() {
    if (hintBusy) return;
    hintBusy = true;
    render();
    try {
      const r = await engineSearch(game.fen, { skill: 20, depth: 12, ms: 800 });
      if (r.best) hint = { ply: game.ply, uci: r.best };
    } catch (e) { alertMsg("Підказка недоступна: " + e.message); }
    hintBusy = false;
    render();
  }

  // ── Rematch ─────────────────────────────────────────────────────────────
  function renderRematch() {
    const box = document.getElementById("rematch-box");
    box.replaceChildren();
    const show = game.status === "finished" && Boolean(game.you);
    box.hidden = !show;
    if (!show) return;
    const button = (text, cls, onclick) => { const b = el("button", cls, text); b.onclick = onclick; b.disabled = busy; return b; };
    if (game.mode === "bot") {
      const next = game.next_bot_level || game.bot_level;
      const label = next > game.bot_level ? "⬆️ Рівень " + next + " (кольори навпаки)"
        : next < game.bot_level ? "⬇️ Рівень " + next + " (кольори навпаки)"
        : "🔁 Ще раз · рівень " + next + " (кольори навпаки)";
      box.append(button(label, "primary", async () => {
        busy = true; render();
        try {
          const data = await post("bot/new", { color: game.you === "w" ? "b" : "w" });
          lists = null;
          busy = false;
          go({ view: "game", id: data.game.id }, true);
        } catch (e) { busy = false; alertMsg(e.message); render(); }
      }));
      return;
    }
    if (game.rematch_game_id) {
      box.append(button("▶ До реваншу", "primary", () => go({ view: "game", id: game.rematch_game_id }, true)));
      return;
    }
    const me = game.you === "w" ? game.white.id : game.black.id;
    const opponentName = game.you === "w" ? game.black.name : game.white.name;
    const offer = game.rematch_offer_by;
    if (offer === me) {
      box.append(el("div", "hint", "🔁 Ви запропонували реванш. Чекаємо на відповідь " + opponentName + "…"));
    } else if (offer) {
      box.append(el("div", "", "🔁 " + opponentName + " пропонує реванш"));
      const row = el("div", "row");
      row.append(button("Прийняти", "primary", () => rematchAction("accept")), button("Відхилити", "", () => rematchAction("decline")));
      box.append(row);
    } else {
      box.append(button("🔁 Реванш", "primary", () => rematchAction("offer")));
    }
    const first = box.querySelector("button");
    if (first && !first.parentElement.classList.contains("row")) first.style.width = "100%";
  }
  async function rematchAction(kind) {
    busy = true;
    render();
    try {
      const data = await post("rematch", { game_id: game.id, action: kind });
      busy = false;
      if (data.new_game_id) { haptic("success"); lists = null; go({ view: "game", id: data.new_game_id }, true); return; }
      setGame(data.game);
    } catch (e) {
      busy = false;
      alertMsg(e.message);
      try { setGame(await gameApi("game")); } catch (ignored) {}
    }
    render();
  }

  function setGame(next) {
    if (route.view !== "game" || next.id !== route.id) return;
    const wasLive = !game || game.id !== next.id || viewPly === game.ply;
    const changed = !game || game.id !== next.id || next.ply !== game.ply || next.status !== game.status;
    const turnArrived = game && game.id === next.id && next.ply !== game.ply && next.status === "active" && next.you && next.turn === next.you;
    game = next;
    if (next.analysis && !analyses[next.id]) analyses[next.id] = buildAnalysis(next.analysis, next.uci_moves);
    if (next.server_time) clockOffset = Date.parse(next.server_time) - Date.now();
    if (changed) { expiredRefresh = false; if (hint && hint.ply !== next.ply) hint = null; }
    if (wasLive || viewPly > game.ply) viewPly = game.ply;
    if (turnArrived) { haptic("success"); refreshLists().then(() => { if (route.view === "game") { renderStrip(); syncChrome(); } }); }
    render();
  }
  function schedulePoll() {
    clearTimeout(pollTimer);
    if (!game || busy || route.view !== "game" || game.mode === "bot") return;
    // Finished games keep polling while a rematch can still be offered or accepted.
    const waitingRematch = game.status === "finished" && game.you && !game.rematch_game_id;
    if (game.status !== "active" && !waitingRematch) return;
    const id = game.id;
    pollTimer = setTimeout(async () => {
      if (document.visibilityState === "visible" && !busy && game && game.id === id) {
        try { setGame(await gameApi("game")); return; } catch (e) {}
      }
      schedulePoll();
    }, POLL_MS);
  }
  function askPromotion(color) {
    return new Promise((resolve) => {
      const overlay = el("div");
      overlay.id = "promo";
      const box = el("div", "box");
      ["q", "r", "b", "n"].forEach((piece) => {
        const b = el("button", "", PROMO[piece]);
        b.style.color = color === "w" ? "#fff" : "#000";
        b.style.textShadow = color === "w" ? "0 0 2px #000" : "0 0 2px #fff";
        b.onclick = (e) => { e.stopPropagation(); overlay.remove(); resolve(piece); };
        box.append(b);
      });
      overlay.onclick = () => { overlay.remove(); resolve(null); };
      overlay.append(box);
      document.getElementById("board-box").append(overlay);
    });
  }
  async function onMove(orig, dest) {
    const chess = positionAt(game.ply);
    const piece = chess.get(orig);
    let promotion = "";
    if (piece && piece.type === "p" && (dest[1] === "8" || dest[1] === "1")) {
      promotion = await askPromotion(piece.color);
      if (!promotion) { renderBoard(); return; }
    }
    busy = true;
    render();
    try {
      setGame(await gameApi("move", { ply: game.ply, uci: orig + dest + promotion }));
      haptic("success");
      refreshLists().then(() => { if (route.view === "game") { renderStrip(); syncChrome(); } });
    } catch (e) {
      haptic("error");
      alertMsg(e.message);
      try { game = await gameApi("game"); viewPly = game.ply; } catch (ignored) {}
    } finally {
      busy = false;
      render();
    }
  }
  async function action(path, payload, question) {
    if (question && !(await confirmMsg(question))) return;
    busy = true;
    render();
    try {
      setGame(await gameApi(path, payload));
      refreshLists().then(() => { if (route.view === "game") { renderStrip(); syncChrome(); } });
    } catch (e) {
      alertMsg(e.message);
      try { setGame(await gameApi("game")); } catch (ignored) {}
    } finally {
      busy = false;
      render();
    }
  }
  function showPgn() {
    const chess = positionAt(game.ply);
    chess.setHeader("Event", "Telegram chess");
    chess.setHeader("White", game.white.name);
    chess.setHeader("Black", game.black.name);
    chess.setHeader("Result", game.result || "*");
    const pgn = chess.pgn();
    const copied = navigator.clipboard ? navigator.clipboard.writeText(pgn).then(() => true, () => false) : Promise.resolve(false);
    copied.then((ok) => {
      if (ok) { haptic("success"); alertMsg("Запис партії (PGN) скопійовано. Його можна вставити в Lichess або Chess.com для аналізу."); return; }
      const overlay = el("div");
      overlay.id = "pgn-box";
      const box = el("div", "box");
      const area = el("textarea");
      area.value = pgn;
      area.readOnly = true;
      const close = el("button", "primary", "Закрити");
      close.style.width = "100%";
      close.style.marginTop = "8px";
      close.onclick = () => overlay.remove();
      box.append(el("div", "hint", "Скопіюй текст:"), area, close);
      overlay.append(box);
      document.body.append(overlay);
      area.focus();
      area.select();
    });
  }
  async function showGame(id) {
    const [first] = await Promise.all([post("game", { game_id: id }).then((d) => d.game), lists ? Promise.resolve(lists) : refreshLists()]);
    if (route.view !== "game" || route.id !== id) return;
    game = null;
    orientation = first.you === "b" ? "black" : "white";
    app.replaceChildren(document.getElementById("game-tpl").content.cloneNode(true));
    cg = Chessground(document.getElementById("board"), {
      coordinates: true, animation: { enabled: true, duration: 200 }, highlight: { lastMove: true, check: true },
      movable: { free: false, showDests: true, events: { after: onMove } },
      premovable: { enabled: false }, draggable: { enabled: true, showGhost: true },
    });
    document.getElementById("first").onclick = () => { viewPly = 0; render(); };
    document.getElementById("prev").onclick = () => { viewPly = Math.max(0, viewPly - 1); render(); };
    document.getElementById("next").onclick = () => { viewPly = Math.min(game.ply, viewPly + 1); render(); };
    document.getElementById("last").onclick = () => { viewPly = game.ply; render(); };
    document.getElementById("flip").onclick = () => { orientation = orientation === "white" ? "black" : "white"; render(); };
    document.getElementById("abort").onclick = () => action("abort", {}, "Скасувати партію? Вона не зарахується.");
    document.getElementById("resign").onclick = () => action("resign", {}, "Здатися в цій партії?");
    document.getElementById("offer-draw").onclick = () => action("draw", { action: "offer" }, "Запропонувати нічию?");
    document.getElementById("draw-accept").onclick = () => action("draw", { action: "accept" }, "Погодитися на нічию?");
    document.getElementById("draw-decline").onclick = () => action("draw", { action: "decline" });
    document.getElementById("pgn").onclick = showPgn;
    document.getElementById("analyse").onclick = () => { if (!analysing) analyse(); };
    document.getElementById("hint").onclick = showHint;
    setGame(first);
  }

  // ── Profile tab ─────────────────────────────────────────────────────────
  function graph(points) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("class", "graph");
    svg.setAttribute("viewBox", "0 0 300 110");
    svg.setAttribute("preserveAspectRatio", "none");
    const values = [1500].concat(points.map((p) => p.rating));
    const min = Math.min.apply(null, values), max = Math.max.apply(null, values);
    const span = Math.max(1, max - min);
    const coords = values.map((v, i) => {
      const x = values.length === 1 ? 150 : 4 + (i * 292) / (values.length - 1);
      const y = 8 + (1 - (v - min) / span) * 90;
      return x.toFixed(1) + "," + y.toFixed(1);
    });
    const line = document.createElementNS(ns, "polyline");
    line.setAttribute("points", coords.join(" "));
    line.setAttribute("vector-effect", "non-scaling-stroke");
    svg.append(line);
    [[max, 12], [min, 106]].forEach((pair) => {
      const t = document.createElementNS(ns, "text");
      t.setAttribute("x", "2");
      t.setAttribute("y", String(pair[1]));
      t.textContent = String(pair[0]);
      svg.append(t);
    });
    return svg;
  }
  function recordText(r) { return r.wins + " / " + r.losses + " / " + r.draws; }
  async function showProfile(userId) {
    const data = await post("profile", userId ? { user_id: userId } : {});
    const p = data.profile;
    if (route.view !== "profile") return;
    const self = p.user_id === data.you;
    app.replaceChildren();
    const head = el("div", "prof-head");
    head.append(el("h1", "", (self ? "👤 " : "♟ ") + p.name));
    app.append(head);
    const rating = el("div", "card");
    const big = el("div", "rating", p.rating_label);
    rating.append(big, el("div", "hint", p.provisional
      ? "Попередній рейтинг: ще кілька рейтингових партій, і він стане точнішим."
      : "Рейтинг Glicko-2 · ±" + p.rd + (p.best_rating ? " · найкращий " + p.best_rating : "")));
    if (p.rating_history.length) rating.append(graph(p.rating_history));
    app.append(rating);

    const winPct = p.games ? Math.round(((p.wins + p.draws / 2) / p.games) * 100) : 0;
    const grid = el("div", "grid");
    [["Партій", p.games], ["Перемог", p.wins], ["Поразок", p.losses], ["Нічиїх", p.draws]].forEach((kv) => {
      const cell = el("div", "cell");
      cell.append(el("div", "v", String(kv[1])), el("div", "k", kv[0]));
      grid.append(cell);
    });
    app.append(grid);

    const facts = el("div", "card");
    facts.style.marginTop = "8px";
    const line = (k, v) => { const r = el("div", "split"); r.append(el("span", "hint", k), el("span", "", v)); facts.append(r); };
    line("Результативність", winPct + "%");
    line("⚪ Білими (В/П/Н)", recordText(p.as_white));
    line("⚫ Чорними (В/П/Н)", recordText(p.as_black));
    if (p.streak && p.streak.count > 1) line("Серія", p.streak.count + " × " + TERM[p.streak.outcome]);
    line("Рейтингових партій", String(p.rated_games));
    line("🤖 Рівень проти бота", p.bot_level + " · " + LEVEL_NAMES[p.bot_level - 1]);
    if (self) line("Активних партій", String(p.active_games));
    app.append(facts);

    if (p.opponents.length) {
      app.append(el("h2", "", "Суперники"));
      const box = el("div", "card");
      p.opponents.forEach((o) => {
        const row = el("div", "opp");
        row.append(el("span", "", o.name), el("span", "hint", recordText(o)));
        row.onclick = () => go({ view: "profile", user: o.id });
        box.append(row);
      });
      app.append(box);
    }

    app.append(el("h2", "", "Історія партій"));
    const list = el("div");
    app.append(list);
    const more = el("button", "", "Показати ще");
    more.style.width = "100%";
    more.hidden = true;
    app.append(more);
    let before = null;
    async function loadMore() {
      more.disabled = true;
      const page = await post("history", Object.assign({ user_id: p.user_id }, before ? { before: before } : {}));
      if (route.view !== "profile") return;
      if (!page.games.length && !before) list.append(el("div", "empty", "Ще немає завершених партій."));
      page.games.forEach((g) => list.append(gameItem(g)));
      before = page.next_before;
      more.hidden = !before;
      more.disabled = false;
    }
    more.onclick = () => loadMore().catch((e) => alertMsg(e.message));
    await loadMore();
  }

  // ── Start ───────────────────────────────────────────────────────────────
  document.getElementById("tab-games").onclick = () => { if (route.view !== "games") go({ view: "games" }); };
  document.getElementById("tab-profile").onclick = () => { if (route.view !== "profile" || route.user) go({ view: "profile", user: null }); };
  document.addEventListener("visibilitychange", () => { if (game && route.view === "game" && document.visibilityState === "visible") schedulePoll(); });

  function start() {
    if (tg) {
      applyTheme();
      tg.onEvent("themeChanged", applyTheme);
      tg.ready();
      tg.expand();
      try { tg.disableVerticalSwipes(); } catch (e) {}
      if (tg.BackButton) tg.BackButton.onClick(() => history.back());
    }
    if (!tg || !tg.initData) return fail("Відкрийте шахи з Telegram: картка партії в чаті або /chess.");
    const first = routeFromUrl();
    history.replaceState({ r: first, depth: 0 }, "", urlFor(first));
    show(first);
    refreshLists().then(syncChrome);
  }
  start();
</script>
</body>
</html>`;
