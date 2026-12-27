# Private mode (`/private`)

Private mode keeps a user's nickname (`@username`) and first name out of everything
the bot sends. Anyone can turn it on for themselves; a chat admin can turn it on
for everybody in a chat.

## Commands

| Command | Who | Effect |
|---|---|---|
| `/private` | anyone | Show your status (and the chat's, in a group) plus usage |
| `/private on` | anyone | Hide **your** name in every chat |
| `/private off` | anyone | Stop hiding your name (a chat-wide setting still applies) |
| `/private all` | group admins | Hide **everybody's** name in this chat |
| `/private all off` | group admins | Turn the chat-wide setting off (personal settings stay) |

In a private chat with the bot, `/private all` is not needed: use `/private on|off`.

Private mode applies when **either** the user's personal setting **or** the chat-wide
setting is on. The personal setting is global (all chats); the chat-wide one is per chat.

## What changes

Wherever the bot would print the name, it either drops the line or writes `Анонім`.

| Where | Normal | Private mode |
|---|---|---|
| Video/photo captions: TikTok, Instagram, Twitter/X, Reddit, Vimeo, Twitch, Threads, Facebook and other yt-dlp/gallery sources (uploaded or from cache) | `👤 Від: @user` + link + title | link + title, no "Від" line |
| Songs (`/song`, Spotify/Deezer/Apple Music/Shazam/SoundCloud links, song-picker buttons, GPT `send_song` tool) | `🎵 Track` + `👤 Від: @user` | `🎵 Track` only |
| YouTube Shorts (auto-download, `/short`, ⚡ reaction) | `👤 Від: @user` | no "Від" line |
| Link fixes (x.com → fixupx etc.) | `@user хотів відправити:` + text | just the text with the fixed links |
| Keyboard-layout fix (`БЛЯ!`) | `@user хотів сказати:` | `Анонім хотів сказати:` |
| GPT replies (mentions, replies to the bot, `/ask`, random replies) | model sees `Name: text` and who is asking | model sees `Анонім: text`, no asker name, plus a rule never to name/guess anonymous people |
| `/analyze` | input lines `@user: text` | `Анонім: text` |
| Daily `/recap` (and `/recap now`) | sender `@user`/name, "Активні учасники" | sender `Анонім`; `@user` mentions inside other people's messages replaced with `Анонім`; prompt told not to identify them; same names in the "Ключові моменти" block |
| `/stats` leaderboard | `@user — 123` | `Анонім — 123` |
| `/report` top users / power users | `@user` | `Анонім` (personal setting only — the report spans all chats) |
| `/mystats` header | `Статистика … для @user` | `… для вас` |
| `/missing @user` | last-seen info | "користувач увімкнув приватний режим"; never suggested in "did you mean" |
| `/mute`, `/unmute`, psychopark auto-unmute notice | target name | `Анонім` / neutral text |

In a 1:1 chat with the bot the "who sent it" lines are always left out, without
`/private`: no `👤 Від: @user` under media and songs, no `@user хотів відправити:`
above link fixes, and the keyboard-layout fix replies with just the converted text.
Nobody else is in the chat, so the line says nothing (`privacy.hide_sender` /
`privacy.sender_name`). Everything else (GPT, stats, …) still uses the name there.

The setting is read when the reply is built, so turning it on also hides names for
messages that were already in the GPT context or the recap window.

## What it does not change

- **Telegram's own reply header.** The bot replies to the original message, and
  Telegram shows that message's author above the reply. That is part of Telegram's UI,
  not the bot's text.
- **Names someone else types.** If another member writes your name in plain text
  (not as an `@mention` in the recap input), GPT/recap may see it. `@mentions` of private
  users are scrubbed from recap input only.
- **Storage and logs.** Messages are still stored (needed for `/stats`, `/recap`, …)
  and server logs keep user ids/usernames for debugging. Private mode is about what the
  bot shows in chats, not data retention.
- **Admin error reports** sent to the developer channel.

## Storage

- PostgreSQL table `privacy_settings (scope, target_id, enabled, updated_at)`,
  primary key `(scope, target_id)`; `scope = 'user'` → `target_id` is a user id,
  `scope = 'chat'` → a chat id. Created by `CREATE_TABLES_SQL`, `init-db.sql`, and
  also on first use by `Database.get_privacy_settings()` (no manual migration needed).
- Mirrored to D1 (`worker/migrations/data/0005_privacy_settings.sql`, endpoint
  `POST /v1/data/privacy/upsert`) and restored by `scripts/restore_d1_to_postgres.py`.
- Cached in memory (`modules/privacy.py`); loaded at startup in
  `BotApplication._load_privacy_settings`, retried every minute if the database is down.

## Code map

- `modules/privacy.py` — cache, `is_private`, `is_direct_chat`, `hide_sender`, `sender_name`, `user_name`, `display_name`, `scrub_mentions`, setters
- `modules/handlers/privacy_commands.py` — `/private`
- Applied in: `video_downloader.py`, `handlers/song_command.py`,
  `handlers/reaction_update_handler.py`, `handlers/message_handlers.py`
  (and the legacy `message_handler_service.py`), `gpt.py`, `chat_analysis.py`,
  `recap.py`, `stats_command.py`, `report_command.py`, `count_command.py`,
  `handlers/admin_commands.py`, `user_management.py`
