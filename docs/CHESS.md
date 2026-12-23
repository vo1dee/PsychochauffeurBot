# Chess (/chess)

Two people in a group chat play a game of chess. The challenge is made with buttons in the chat;
the game is played on a board in a Telegram Mini App. Games are asynchronous: each player moves
whenever they open the board, and the game's card in the chat shows whose turn it is.

Done: challenges in groups (step 1); time per move, timeouts and private notifications (step 2);
ratings, profiles, history and a one-window Mini App (step 3); games against the bot and random
opponents from any chat (step 4); rematch, analysis and hints (step 5).

## How it works

| Part | File |
|------|------|
| `/chess` command, menu, player picker, challenge cards | `modules/handlers/chess_command.py` |
| Game logic, Mini App API, chess clock | `worker/src/chess.ts` |
| Game card and private messages | `worker/src/chess_telegram.ts` |
| Board page (`GET /chess`) | `worker/src/chess_page.ts` |
| Stored engine analysis | `worker/src/chess_analysis.ts` |
| AI review of an analysed game | `worker/src/chess_review.ts` |
| Tables `chess_games`, `chess_moves` | `worker/migrations/data/0006_chess.sql`, `0007_chess_clock.sql` |

1. `/chess` in a group shows a menu: **👥 Викликати гравця** (pick from people who wrote in the chat
   in the last 60 days) or **📣 Відкритий виклик** (anyone can take it). `/chess @user` or `/chess`
   as a reply to someone's message skips the picker. Then the challenger picks a colour and a
   time per move: 1, 3 or 7 days, or no limit (default 1 day).
2. The challenge is posted as a new message (so the challenged person is notified) with
   Accept/Decline buttons. It is valid for 24 hours. Challenges are stored only in the buttons'
   callback data, so they survive bot restarts.
3. On Accept the bot calls the worker (`POST /v1/chess/create`), which creates the game and edits
   the challenge message into the game card with an "♟ Відкрити дошку" button
   (`https://t.me/<bot>/<CHESS_APP_SHORT_NAME>?startapp=<game_id>`).
4. The board checks moves with chess.js; the worker checks them again, stores them and edits the card
   after every move. Two moves for the same position can't both land (the move's primary key
   guards it). Checkmate, stalemate, threefold repetition, the 50-move rule and insufficient
   material end the game automatically; players can also resign or agree a draw, and either player
   can cancel the game before both have made their first move.

## Time per move

- Each move must be made before the deadline shown on the card and on the board (Kyiv time).
  The clock restarts after every move.
- Running out of time loses the game, except: if a side never made its first move the game is
  cancelled, and if the opponent has nothing to mate with (a lone king, or king and one minor
  piece) it is a draw.
- Every 10 minutes the bot calls the worker's `POST /v1/chess/clock`, which ends overdue games and
  sends reminders, so a timeout lands within about 10 minutes. A game opened after its deadline is
  settled right away. (This is a bot job rather than a Cloudflare cron trigger because the
  account's free plan allows only 5 cron triggers and they are in use.)

## Private messages

The worker writes to players in their private chat with the bot:

- your turn (after the opponent's move), with the last move and the deadline;
- ⏰ time running out, once per move when 20% of the time is left;
- draw offered or declined;
- game over (result and reason); on a timeout both players hear about it.

Telegram only lets a bot write to people who have started it, so the card reminds players to tap
Start in the bot's chat. Players who haven't are skipped (the 403 is ignored); the group card
still shows whose turn it is.

## The Mini App: one window

One window with two tabs at the bottom; views switch without reloading (`history.pushState`),
and Telegram's back button walks back through them.

- **♟ Партії** (badge = games waiting for your move): active games, yours to move first, and the
  latest finished ones with your rating change. Opening a game shows its board with a strip of
  your other active games on top: one tap switches boards.
- **👤 Профіль**: rating (with "?" while provisional) and its graph, games / wins / losses /
  draws, score %, record with white and with black, current streak, opponents (tap one for their
  profile) and the full history, 20 games a page. Tapping a player's name on a board opens theirs.
- **📋 PGN** on a board copies the game for lichess or chess.com.

Entry points: `startapp=<game_id>` (a game card), `startapp=p_<user_id>` (a profile; `p_0` = your
own), nothing (the games tab). Inside the app: `/chess?game=<id>`, `?profile=<id>`, `?tab=games|profile`.

Private chats use `web_app` buttons that open the page URL directly (`/chess?game=…` etc.), so
Telegram skips the Mini App terms dialog it shows for t.me direct links. Groups can't have
`web_app` buttons and keep the `startapp` links. The page URL is `CHESS_APP_URL` on the bot (default
`<D1_API_URL>/chess`) and `CHESS_PAGE_URL` on the worker (default: the request's https origin + `/chess`).

## Playing the bot

"🤖 Гра з ботом" (in `/chess`, in the private chat, or "Нова гра" on the games tab) opens the
Mini App's new-game screen: it offers the player's own bot level (−/+ to pick another for one game)
and a colour.

- **Bot level ladder** (`chess_bot_levels`, migration 0011): a win moves the player to the next level,
  a loss to the previous one, a draw keeps it; aborted games don't count. It moves from the level of
  the game just played, so a game picked with −/+ counts too. It's kept apart from the Glicko rating
  (see below why bot games stay unrated). A player's first level comes from their rating if they
  have rated games (below 900 → 1, then a level per 200 points, 2100+ → 8), else 3. Players who
  played the bot before the ladder start at the level of their latest bot game. The level shows on
  the profile, and the "play again" button after a bot game uses the new level.

- The engine is **Stockfish 10** (`stockfish.js` 10.0.2 on npm, GPL-3.0, ~650 KB) running in a Web
  Worker in the player's browser. Cloudflare's free plan gives a request ~10 ms of CPU, far too
  little for an engine on the worker. The worker only serves the two files from jsDelivr at
  `/chess/engine/stockfish.wasm.js` and `/chess/engine/stockfish.wasm`, because browsers start
  workers only from the page's own origin (and the build finds its `.wasm` next to its script).
  The newer `stockfish` package is over jsDelivr's 150 MB package limit.
- Levels set Stockfish's Skill Level, search depth and time; levels 1–4 also play a random legal
  move now and then (50% / 30% / 15% / 5%). Level 8 is full strength at depth 18.
- The bot's side has user id 0 (`BOT_ID`); the browser posts its moves with `as_bot: true`, which the
  worker accepts only from the human player of that bot game. A player could fake the bot's moves,
  so bot games are **casual** (no rating), have no time limit, no group card and no messages, and
  are left out of profile stats (they still show in the history). No draw offers; resign or abort.
  At most 3 active bot games per player. If the engine can't load, the bot takes the best capture
  or a random move.

## Random opponents from any chat

"🌍 Випадковий суперник" (in `/chess` in a group or private, or on the games tab) puts you in a
queue (`chess_queue`) shared by all chats.

- You are paired with the waiting player closest in rating whose window covers you: ±150, plus 50
  per hour they have waited, at most ±600. Nobody suitable: you wait up to 24 hours, then the bot
  tells you privately that nobody was found. "Скасувати пошук" leaves the queue.
- Random games are **rated**, 1 day per move, colours at random, no group card. Both players get a
  private message ("🌍 Знайдено суперника…") with a button to the board, so you must have pressed
  Start in the bot's private chat. Moves, reminders and results go to private messages as usual.
- Random games don't appear in any group's `/chess top`, but they change the global rating.

## Rematch, analysis, hints

- **Rematch** (finished games between people): "🔁 Реванш" on the board. The opponent gets a private
  message and sees Accept/Decline on the board; if both offer, the game starts. The new game keeps the
  chat, time per move and rated/casual setting, with colours swapped (`rematch_of` / `rematch_game_id`).
  A group game gets a new card posted as a reply to the old one, so it lands in the same forum topic.
  One rematch per game; the finished board then has "▶ До реваншу". Finished boards keep polling
  while a rematch is possible. Bot games instead offer "🔁 Ще раз" (a new bot game, colours swapped).
- **Analysis** (finished games, anyone who can open them): "🔍 Аналіз" runs the in-browser Stockfish
  on every position (depth 12, ≤ 0.4 s each, so roughly 10–30 s per game) and shows:
  - an evaluation bar and the engine's best move as a green arrow for the position on the board;
  - marks in the move list by how much the move lowered the mover's winning chances
    (lichess's win% formula): ≥ 10 points "?!" inaccuracy, ≥ 20 "?" mistake, ≥ 30 "??" blunder,
    with "Краще було …";
  - for a marked move, the move played as a red arrow and the better one as a green arrow;
  - an advantage graph (white's win% after every move, `?` / `??` moves as dots; tap to jump to a move);
  - each player's accuracy (lichess-style, from the same win% drops) as a ring, and a table of move
    kinds per player: ★ best (the engine's move), ✓ good, ?! / ? / ??;
  - key moments: up to three biggest swings (mistakes and blunders first) with the win% before and
    after and the better move; tap one to open it on the board.
  Only finished games: no help mid-game.
- **Stored analysis** (`chess_analyses`, migration 0012, `worker/src/chess_analysis.ts`): when a
  player of the game finishes an analysis, the page posts the evaluations (`POST /chess/api/analysis`)
  and every later view of the game includes them (`analysis` in the game view), so the opponent and
  anyone else see it at once without running the engine. The first stored analysis wins. The worker
  can't recompute the numbers (no engine on the worker), so only the game's players may store one,
  and it checks the shape: one evaluation per position, centipawns clamped to ±1000, and every best
  move legal in its position (SAN is filled in by the worker). Spectators can still run the engine
  in their own window; their result isn't stored.
- **AI review** (`worker/src/chess_review.ts`, migration 0013): once a game's analysis is stored, an
  LLM writes a short summary, the turning point and 2–3 tips for each human player, in Ukrainian
  ("🧠 Розбір від ШІ" under the advantage graph). The page asks for it right after a player's analysis
  is stored; a player can also tap the button later (e.g. after an error). `POST /chess/api/review`
  builds the prompt on the worker from the stored evaluations (names, ratings, result, accuracy, every
  move with its eval, mark and the better move) and calls OpenRouter's `/chat/completions` with a JSON
  answer. The review is stored in `chess_analyses.review` and shown to everyone who opens the game, so
  each game costs one model call. `review_started_at` claims the review while it's written (90 s), so
  two taps or both players don't call the model twice; a failed call releases it. Only the game's
  players can ask for it. The page shows the button only when the worker has a key (`ai` in
  `/chess/api/games`).
  - Setup: `cd worker && npx wrangler secret put OPENROUTER_API_KEY` (the bot's key works). Optional
    vars: `CHESS_AI_MODEL` (default `openai/gpt-4.1-mini`), `OPENROUTER_BASE_URL`
    (default `https://openrouter.ai/api/v1`).
- **Hints** (bot games only): "💡 Підказка" draws the engine's best move as a blue arrow.

## Finding your games

A game card can be far up the chat, so there are shorter ways back to a board:

- `/chess` in the group shows your active games in that group on top of the menu
  ("🟢 Аня · твій хід · 5 год"); one tap opens the board.
- `/chess` in the private chat with the bot lists your games in every group, plus "📋 Усі партії".
- The Mini App opened without a game (the bot's profile, or `t.me/<bot>/<app>`) opens on the games tab.
- The private "your turn" message has a button to the board (step 2).

## Ratings

Glicko-2 (`worker/src/glicko.ts`), as on lichess: everyone starts at 1500 with deviation 350,
each rated game is its own rating period, the deviation never goes below 45, and a rating is
shown with "?" while its deviation is above 110 (roughly the first 5–10 games). Ratings are
global, not per chat.

- The challenge screen has 🏆 **Рейтингова** (default) / 🤝 **Товариська**. Casual games count in
  the record and history but not in the rating. Cancelled games count nowhere.
- Cards show both ratings ("Аня (1532)"), and after the game the new rating and change
  ("Аня (1546 +14)"). The private "game over" message has your new rating.
- Ratings are applied to finished games in the order they finished (`applyPendingRatings`): when
  a game ends, on every clock run (every 10 minutes) and before stats are read. A short lock
  (`chess_locks`) keeps two runs from overlapping, since each update reads the previous rating.
- **Backfill:** migration `0008` marks every existing game as rated; the first clock run after the
  deploy rates the old finished games, oldest first, 50 per run.
- `/chess stats` (or `/chess stats @user`, or as a reply) shows a rating and record with a button to
  the full profile; `/chess top` (or "🏆 Топ чату" in the menu) shows the chat's leaderboard:
  players who finished a rated game in this chat, by rating.

Bots can't list a group's members, so the picker shows people the bot has seen writing
(`messages` table). Users with `/private` mode on are left out of the picker (they can still be
challenged by reply) and are shown anonymously.

## Setup

1. **Worker:** the migration and code deploy with the worker (CI on pushes to `main` that touch
   `worker/`). The worker needs the bot token, which also authenticates Mini App users:
   `cd worker && npx wrangler secret put TELEGRAM_BOT_TOKEN`
2. **BotFather:** `/newapp`, choose the bot, URL
   `https://psychochauffeur-d1-api.<your-subdomain>.workers.dev/chess`, short name e.g. `chess`.
   For the 640×360 photo BotFather asks for, use [`assets/chess_app_cover.png`](assets/chess_app_cover.png).
   The exact worker URL is printed by `wrangler deploy` (and in the CI deploy log); workers.dev
   subdomains use hyphens, never underscores, so don't build it from an email or account name.
3. **Bot env** (`~/psychochauffeurbot/.env` on the host): `CHESS_APP_SHORT_NAME=chess`, plus the
   existing `D1_API_URL` / `D1_API_TOKEN`. Then `./restart_bot.sh`.
4. **Try it:** in a group, `/chess` → pick a player → colour → they tap ✅ → "♟ Відкрити дошку".

## Local testing

```bash
cd worker
printf 'TELEGRAM_BOT_TOKEN=123456:FAKE\nD1_API_TOKEN=local\n' > .dev.vars
npx wrangler d1 migrations apply DATA_DB --local
npx wrangler dev --local
```

Create a game with `POST /v1/chess/create` (bearer `local`); run the chess clock by hand with
`POST /v1/chess/clock` (same bearer, body `{}`). To open the board in a normal browser,
sign `initData` with the fake token (user + `start_param=<game_id>`) and open
`http://localhost:8787/chess#tgWebAppData=<url-encoded initData>&tgWebAppVersion=8.0`.
Card edits fail with the fake token; that is logged and does not affect the game.

## Licences

The board uses [chessground](https://github.com/lichess-org/chessground) (GPL-3.0-or-later) and
[chess.js](https://github.com/jhlywa/chess.js) (BSD-2-Clause), loaded from jsDelivr in the page;
the worker bundles chess.js.
