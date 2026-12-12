// The chess Mini App page served at GET /chess. It is opened from a game card with
// t.me/<bot>/<app>?startapp=<game_id>; Telegram passes the id as start_param.
// Opened without a game (t.me/<bot>/<app>, the bot's profile) it lists the player's games;
// /chess?game=<id> and /chess?lobby=1 switch between the two inside the Mini App.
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
  }
  * { box-sizing: border-box; }
  /* The hidden attribute must win over display rules such as .row { display: flex }. */
  [hidden] { display: none !important; }
  body { margin: 0; padding: 12px; background: var(--bg); color: var(--text);
         font: 15px/1.4 -apple-system, system-ui, "Segoe UI", Roboto, sans-serif;
         -webkit-user-select: none; user-select: none; }
  .wrap { max-width: 520px; margin: 0 auto; }
  .player { display: flex; align-items: center; gap: 8px; padding: 8px 10px; border-radius: 10px; background: var(--card); }
  .player .dot { width: 14px; height: 14px; border-radius: 50%; border: 1px solid var(--hint); flex: none; }
  .player .dot.w { background: #fff; } .player .dot.b { background: #222; }
  .player .name { flex: 1; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .player .tag { font-size: 13px; color: var(--hint); }
  .player.turn { box-shadow: inset 0 0 0 2px var(--accent); }
  #board-box { position: relative; width: 100%; aspect-ratio: 1; margin: 8px 0; }
  #board { width: 100%; height: 100%; }
  #status { text-align: center; min-height: 22px; margin: 8px 0; font-weight: 600; }
  #status.hint { color: var(--hint); font-weight: 400; }
  #clock { text-align: center; color: var(--hint); font-size: 14px; margin: -4px 0 8px; font-variant-numeric: tabular-nums; }
  #clock.low { color: var(--danger); font-weight: 600; }
  .row { display: flex; gap: 8px; margin: 8px 0; }
  .row button { flex: 1; }
  button { padding: 10px 8px; border: none; border-radius: 10px; background: var(--card); color: var(--text); font-size: 15px; }
  button.primary { background: var(--accent); color: var(--accent-text); }
  button.danger { color: var(--danger); }
  button:disabled { opacity: .45; }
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
  .error { background: var(--card); border-radius: 10px; padding: 14px; text-align: center; margin-top: 30vh; }
  h1 { font-size: 20px; margin: 4px 0 12px; }
  h2 { font-size: 15px; color: var(--hint); font-weight: 600; margin: 18px 0 8px; }
  .game { display: flex; align-items: center; gap: 10px; background: var(--card); border-radius: 12px; padding: 12px;
          margin-bottom: 8px; color: var(--text); text-decoration: none; }
  .game .icon { font-size: 22px; flex: none; }
  .game .body { flex: 1; min-width: 0; }
  .game .title { font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .game .meta { color: var(--hint); font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .game.mine { box-shadow: inset 0 0 0 2px var(--accent); }
  .empty { color: var(--hint); text-align: center; padding: 24px 8px; }
  #to-lobby { display: block; width: 100%; margin-top: 8px; }
</style>
</head>
<body>
<div class="wrap" id="app">
  <div class="error" id="loading">Завантаження…</div>
</div>

<template id="game-tpl">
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
  <button id="to-lobby">☰ Мої партії</button>
</template>

<script type="module">
  import { Chessground } from "https://cdn.jsdelivr.net/npm/chessground@9.2.1/+esm";
  import { Chess, SQUARES } from "https://cdn.jsdelivr.net/npm/chess.js@1.4.0/+esm";

  const tg = window.Telegram && window.Telegram.WebApp;
  const app = document.getElementById("app");
  const POLL_MS = 5000;
  const PROMO = { q: "♛", r: "♜", b: "♝", n: "♞" };

  let game = null;        // last state from the server
  let cg = null;          // chessground instance
  let viewPly = 0;        // the position on screen (game.ply = the live position)
  let orientation = "white";
  let busy = false;
  let pollTimer = null;
  let clockTimer = null;
  let clockOffset = 0;    // server time minus local time
  let expiredRefresh = false;

  function haptic(kind) {
    try { if (tg && tg.HapticFeedback) tg.HapticFeedback.notificationOccurred(kind); } catch (e) {}
  }
  function alertMsg(text) {
    if (tg && tg.initData && tg.showAlert) tg.showAlert(text); else alert(text);
  }
  function confirmMsg(text) {
    return new Promise((resolve) => {
      if (tg && tg.initData && tg.showConfirm) tg.showConfirm(text, resolve); else resolve(confirm(text));
    });
  }
  function fail(text) {
    app.replaceChildren();
    const box = document.createElement("div");
    box.className = "error";
    box.textContent = text;
    app.append(box);
  }

  function applyTheme() {
    if (!tg || !tg.initData) return;
    document.documentElement.dataset.theme = tg.colorScheme;
    try { tg.setHeaderColor("bg_color"); tg.setBackgroundColor("bg_color"); } catch (e) {}
  }

  // ?lobby=1 and ?game=<id> (links inside the app) win over the start_param the app was opened with.
  function gameId() {
    const query = new URLSearchParams(location.search);
    if (query.get("lobby")) return null;
    const fromTelegram = tg && tg.initDataUnsafe && tg.initDataUnsafe.start_param;
    return query.get("game") || fromTelegram || null;
  }

  async function api(path, payload) {
    const res = await fetch("/chess/api/" + path, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(Object.assign({ initData: tg.initData, game_id: gameId() }, payload)),
    });
    const data = await res.json().catch(() => ({ ok: false, reason: "HTTP " + res.status }));
    if (!data.ok) throw new Error(data.reason || "Помилка");
    return data.game;
  }

  // chess.js position after the first n moves of the game.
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

  function colorName(c) { return c === "w" ? "white" : "black"; }
  function isLive() { return viewPly === game.ply; }
  function myTurn() { return game.status === "active" && game.you && game.turn === game.you; }

  function renderPlayer(id, color) {
    const box = document.getElementById(id);
    const p = color === "w" ? game.white : game.black;
    box.querySelector(".dot").className = "dot " + color;
    box.querySelector(".name").textContent = p.name;
    let tag = game.you === color ? "ви" : "";
    if (game.status === "finished" && game.result) {
      const score = game.result === "1/2-1/2" ? "½" : ((game.result === "1-0") === (color === "w") ? "1" : "0");
      tag = (tag ? tag + " · " : "") + score;
    }
    box.querySelector(".tag").textContent = tag;
    box.classList.toggle("turn", game.status === "active" && game.turn === color);
  }

  function renderStatus() {
    const el = document.getElementById("status");
    el.className = "";
    if (game.status === "finished") {
      let text = "🏁 " + (game.termination_label || "Партію завершено") + " · ";
      if (game.result === "1/2-1/2") text += "нічия";
      else text += "перемога " + (game.result === "1-0" ? game.white.name : game.black.name);
      el.textContent = text;
    } else if (!isLive()) {
      el.className = "hint";
      el.textContent = "Перегляд: хід " + viewPly + " з " + game.ply;
    } else if (myTurn()) {
      el.textContent = game.in_check ? "Ваш хід — шах!" : "Ваш хід";
    } else if (game.you) {
      el.className = "hint";
      el.textContent = "Хід суперника…";
    } else {
      el.className = "hint";
      el.textContent = "Ходять " + (game.turn === "w" ? game.white.name : game.black.name) + " (ви глядач)";
    }
  }

  function renderMoves() {
    const box = document.getElementById("moves");
    box.replaceChildren();
    if (!game.moves.length) { box.textContent = "Ходів ще немає"; box.style.color = "var(--hint)"; return; }
    box.style.color = "";
    game.moves.forEach((san, i) => {
      if (i % 2 === 0) {
        const n = document.createElement("span");
        n.className = "n";
        n.textContent = (i / 2 + 1) + ".";
        box.append(n);
      }
      const m = document.createElement("span");
      m.className = "m" + (i + 1 === viewPly ? " cur" : "");
      m.textContent = san;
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
    const mine = game.you && offer === (game.you === "w" ? game.white.id : game.black.id);
    document.getElementById("draw-text").textContent = mine
      ? "Ви запропонували нічию. Чекаємо на відповідь."
      : (offer === game.white.id ? game.white.name : game.black.name) + " пропонує нічию";
    document.getElementById("draw-actions").hidden = mine || !game.you;
  }

  function renderBoard() {
    const chess = positionAt(viewPly);
    const live = isLive();
    const lastUci = viewPly > 0 ? game.uci_moves[viewPly - 1] : null;
    const canMove = live && myTurn() && !busy;
    cg.set({
      fen: chess.fen(),
      orientation: orientation,
      turnColor: colorName(chess.turn()),
      lastMove: lastUci ? [lastUci.slice(0, 2), lastUci.slice(2, 4)] : undefined,
      check: chess.inCheck() ? colorName(chess.turn()) : false,
      viewOnly: !canMove,
      movable: { color: canMove ? colorName(game.you) : undefined, dests: canMove ? legalDests(chess) : new Map() },
    });
  }

  function timeLeft(ms) {
    const s = Math.max(0, Math.floor(ms / 1000));
    const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
    const pad = (n) => String(n).padStart(2, "0");
    if (d) return d + " д " + h + " год";
    if (h) return h + ":" + pad(m) + ":" + pad(sec);
    return m + ":" + pad(sec);
  }

  function renderClock() {
    const el = document.getElementById("clock");
    clearTimeout(clockTimer);
    let text = "⏱ " + game.time_control;
    el.classList.remove("low");
    if (game.status === "active" && game.turn_deadline) {
      const left = Date.parse(game.turn_deadline) - (Date.now() + clockOffset);
      const who = game.you ? (game.turn === game.you ? "у вас" : "у суперника") : "на хід";
      text += " · ⏳ " + who + " " + timeLeft(left);
      el.classList.toggle("low", left < game.per_move_secs * 200);
      if (left > 0) clockTimer = setTimeout(renderClock, 1000);
      else if (!expiredRefresh) {
        // The server ends the game when it is next asked about it.
        expiredRefresh = true;
        api("game", {}).then(setGame).catch(() => {});
      }
    }
    el.textContent = text;
  }

  function render() {
    const bottomColor = orientation === "white" ? "w" : "b";
    renderPlayer("top", bottomColor === "w" ? "b" : "w");
    renderPlayer("bottom", bottomColor);
    renderStatus();
    renderMoves();
    renderDrawOffer();
    renderBoard();
    const active = game.status === "active" && Boolean(game.you);
    document.getElementById("actions").hidden = !active;
    document.getElementById("abort").hidden = !game.can_abort;
    document.getElementById("abort").disabled = busy;
    renderClock();
    document.getElementById("offer-draw").disabled = busy || Boolean(game.draw_offer_by);
    document.getElementById("resign").disabled = busy;
    document.getElementById("first").disabled = viewPly === 0;
    document.getElementById("prev").disabled = viewPly === 0;
    document.getElementById("next").disabled = viewPly === game.ply;
    document.getElementById("last").disabled = viewPly === game.ply;
    schedulePoll();
  }

  function setGame(next) {
    const wasLive = !game || viewPly === game.ply;
    const changed = !game || next.ply !== game.ply || next.status !== game.status;
    game = next;
    if (next.server_time) clockOffset = Date.parse(next.server_time) - Date.now();
    if (changed) expiredRefresh = false;
    if (wasLive || viewPly > game.ply) viewPly = game.ply;
    if (changed && game.status === "active" && myTurn()) haptic("success");
    render();
  }

  function schedulePoll() {
    clearTimeout(pollTimer);
    if (game.status !== "active" || busy) return;
    pollTimer = setTimeout(async () => {
      if (document.visibilityState === "visible" && !busy) {
        try { setGame(await api("game", {})); return; } catch (e) {}
      }
      schedulePoll();
    }, POLL_MS);
  }

  function askPromotion(color) {
    return new Promise((resolve) => {
      const overlay = document.createElement("div");
      overlay.id = "promo";
      const box = document.createElement("div");
      box.className = "box";
      for (const piece of ["q", "r", "b", "n"]) {
        const b = document.createElement("button");
        b.textContent = PROMO[piece];
        b.style.color = color === "w" ? "#fff" : "#000";
        b.style.textShadow = color === "w" ? "0 0 2px #000" : "0 0 2px #fff";
        b.onclick = (e) => { e.stopPropagation(); overlay.remove(); resolve(piece); };
        box.append(b);
      }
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
      setGame(await api("move", { ply: game.ply, uci: orig + dest + promotion }));
      haptic("success");
    } catch (e) {
      haptic("error");
      alertMsg(e.message);
      try { game = await api("game", {}); viewPly = game.ply; } catch (ignored) {}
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
      setGame(await api(path, payload));
    } catch (e) {
      alertMsg(e.message);
      try { setGame(await api("game", {})); } catch (ignored) {}
    } finally {
      busy = false;
      render();
    }
  }

  function mount() {
    app.replaceChildren(document.getElementById("game-tpl").content.cloneNode(true));
    cg = Chessground(document.getElementById("board"), {
      coordinates: true,
      animation: { enabled: true, duration: 200 },
      highlight: { lastMove: true, check: true },
      movable: { free: false, showDests: true, events: { after: onMove } },
      premovable: { enabled: false },
      draggable: { enabled: true, showGhost: true },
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
    document.getElementById("to-lobby").onclick = () => { location.href = "/chess?lobby=1"; };
    document.getElementById("draw-decline").onclick = () => action("draw", { action: "decline" });
  }

  function deadlineText(iso) {
    if (!iso) return "";
    const left = Date.parse(iso) - Date.now();
    return left > 0 ? "⏳ " + timeLeft(left) : "⏳ час вийшов";
  }

  function gameCard(g) {
    const a = document.createElement("a");
    a.className = "game" + (g.your_turn ? " mine" : "");
    a.href = "/chess?game=" + g.id;
    const icon = document.createElement("div");
    icon.className = "icon";
    const body = document.createElement("div");
    body.className = "body";
    const title = document.createElement("div");
    title.className = "title";
    title.textContent = (g.color === "w" ? "⚪ " : "⚫ ") + "проти " + g.opponent_name;
    const meta = document.createElement("div");
    meta.className = "meta";
    const bits = [];
    if (g.status === "active") {
      icon.textContent = g.your_turn ? "🟢" : "⏳";
      bits.push(g.your_turn ? "твій хід" : "хід суперника");
      if (g.turn_deadline) bits.push(deadlineText(g.turn_deadline));
      else bits.push(g.time_control);
    } else {
      icon.textContent = { win: "🏆", loss: "😔", draw: "🤝", aborted: "🚫" }[g.outcome] || "🏁";
      bits.push({ win: "перемога", loss: "поразка", draw: "нічия", aborted: "скасовано" }[g.outcome] || "завершено");
      if (g.termination_label && g.outcome !== "aborted") bits.push(g.termination_label.toLowerCase());
    }
    if (g.chat_title) bits.push(g.chat_title);
    meta.textContent = bits.join(" · ");
    body.append(title, meta);
    a.append(icon, body);
    return a;
  }

  async function showLobby() {
    const res = await fetch("/chess/api/games", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ initData: tg.initData }),
    });
    const data = await res.json().catch(() => ({ ok: false, reason: "HTTP " + res.status }));
    if (!data.ok) return fail("⚠️ " + (data.reason || "Помилка"));
    app.replaceChildren();
    const h = document.createElement("h1");
    h.textContent = "♟ Мої партії";
    app.append(h);
    const section = (title, games, empty) => {
      const h2 = document.createElement("h2");
      h2.textContent = title;
      app.append(h2);
      if (!games.length) {
        const e = document.createElement("div");
        e.className = "empty";
        e.textContent = empty;
        app.append(e);
      }
      games.forEach((g) => app.append(gameCard(g)));
    };
    section("Активні", data.active, "Активних партій немає. Надішли /chess у групі, щоб викликати когось.");
    if (data.finished.length) section("Нещодавно завершені", data.finished, "");
  }

  async function start() {
    if (tg) {
      applyTheme();
      tg.onEvent("themeChanged", applyTheme);
      tg.ready();
      tg.expand();
      try { tg.disableVerticalSwipes(); } catch (e) {}
      // Opened from the games list inside the app: Telegram's back button returns to it.
      if (new URLSearchParams(location.search).get("game") && tg.BackButton) {
        tg.BackButton.onClick(() => { location.href = "/chess?lobby=1"; });
        tg.BackButton.show();
      }
    }
    if (!tg || !tg.initData) return fail("Відкрийте шахи з Telegram: картка партії в чаті або /chess.");
    if (!gameId()) {
      try { return await showLobby(); } catch (e) { return fail("⚠️ " + e.message); }
    }
    try {
      const first = await api("game", {});
      orientation = first.you === "b" ? "black" : "white";
      mount();
      setGame(first);
    } catch (e) {
      fail("⚠️ " + e.message);
    }
  }
  document.addEventListener("visibilitychange", () => { if (game && document.visibilityState === "visible") schedulePoll(); });
  start();
</script>
</body>
</html>`;
