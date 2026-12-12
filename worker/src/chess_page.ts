// The chess Mini App, served at GET /chess: one window with two tabs.
// - "♟ Партії": the player's games; opening one shows its board, with a strip of the other active
//   games on top to switch between them.
// - "👤 Профіль": rating, graph, record, opponents and full history (also for other players).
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
  #status { text-align: center; min-height: 22px; margin: 8px 0; font-weight: 600; }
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
  <div id="board-box"><div id="board"></div></div>
  <div class="player" id="bottom"><span class="dot"></span><span class="name"></span><span class="tag"></span></div>
  <div id="status"></div>
  <div id="clock"></div>
  <div id="draw-offer" hidden>
    <div id="draw-text"></div>
    <div class="row" id="draw-actions"><button class="primary" id="draw-accept">Прийняти</button><button id="draw-decline">Відхилити</button></div>
  </div>
  <div class="row">
    <button id="first">⏮</button><button id="prev">◀</button><button id="next">▶</button><button id="last">⏭</button><button id="flip">🔄</button>
  </div>
  <div id="moves"></div>
  <div class="row" id="actions">
    <button id="abort">🚫 Скасувати</button>
    <button id="offer-draw">🤝 Нічия</button>
    <button class="danger" id="resign">🏳️ Здатися</button>
  </div>
  <div class="row"><button id="pgn">📋 PGN</button></div>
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
    if (g.chat_title) bits.push(g.chat_title);
    const body = el("div", "body");
    body.append(el("div", "title", (g.color === "w" ? "⚪ " : "⚫ ") + "проти " + g.opponent_name), el("div", "meta", bits.join(" · ")));
    item.append(el("div", "icon", icon), body);
    if (g.rating_delta !== null && g.rating_delta !== undefined) {
      item.append(el("div", "side " + (g.rating_delta >= 0 ? "up" : "down"), signed(g.rating_delta)));
    }
    item.onclick = () => go({ view: "game", id: g.id });
    return item;
  }
  async function showGames() {
    await refreshLists();
    if (route.view !== "games") return;
    app.replaceChildren(el("h1", "", "♟ Мої партії"));
    app.append(el("h2", "", "Активні"));
    if (!lists.active.length) app.append(el("div", "empty", "Активних партій немає. Надішли /chess у групі, щоб викликати когось."));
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
    name.onclick = () => go({ view: "profile", user: p.id });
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
    let text = "⏱ " + game.time_control + (game.rated ? " · 🏆 рейтингова" : " · 🤝 товариська");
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
      const m = el("span", "m" + (i + 1 === viewPly ? " cur" : ""), san);
      m.onclick = () => { viewPly = i + 1; render(); };
      box.append(m);
    });
    const cur = box.querySelector(".cur");
    if (cur) cur.scrollIntoView({ block: "nearest" });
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
    document.getElementById("actions").hidden = !active;
    document.getElementById("abort").hidden = !game.can_abort;
    document.getElementById("abort").disabled = busy;
    document.getElementById("offer-draw").disabled = busy || Boolean(game.draw_offer_by);
    document.getElementById("resign").disabled = busy;
    document.getElementById("first").disabled = viewPly === 0;
    document.getElementById("prev").disabled = viewPly === 0;
    document.getElementById("next").disabled = viewPly === game.ply;
    document.getElementById("last").disabled = viewPly === game.ply;
    schedulePoll();
  }
  function setGame(next) {
    if (route.view !== "game" || next.id !== route.id) return;
    const wasLive = !game || game.id !== next.id || viewPly === game.ply;
    const changed = !game || game.id !== next.id || next.ply !== game.ply || next.status !== game.status;
    const turnArrived = game && game.id === next.id && next.ply !== game.ply && next.status === "active" && next.you && next.turn === next.you;
    game = next;
    if (next.server_time) clockOffset = Date.parse(next.server_time) - Date.now();
    if (changed) expiredRefresh = false;
    if (wasLive || viewPly > game.ply) viewPly = game.ply;
    if (turnArrived) { haptic("success"); refreshLists().then(() => { if (route.view === "game") { renderStrip(); syncChrome(); } }); }
    render();
  }
  function schedulePoll() {
    clearTimeout(pollTimer);
    if (!game || game.status !== "active" || busy || route.view !== "game") return;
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
      if (ok) { haptic("success"); alertMsg("PGN скопійовано"); return; }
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
