# Following topics ("тримай у курсі")

Ask the bot, by mention, `/ask`, a reply to its message or in a private chat, to keep you posted:
"можеш тримати у курсі?", "якщо з'явиться нова інфа — повідом", "скажи, коли вийде трейлер". It
answers with the end date and a **Зупинити** button, then posts only what is new, as a reply to
that request.

| | News | Event ("коли вийде…") |
|---|---|---|
| Checked | hourly for 6 h, every 3 h up to 24 h, then every 6 h | every 12 h (like news if the term is 48 h or less) |
| Default term | 48 h | 30 days |
| Longest term the user can name | 7 days | 30 days |
| Ends earlier | the story is over, or nothing new for 24 h (not if the user named a term) | the event happened |

- No checks or messages from 23:00 to 08:00 Kyiv time; a term that ends at night ends at 08:00.
- The closing message is silent and has a **Продовжити** button, which starts the same term again.
- To stop: the button, "досить" in a conversation with the bot, or `/follows`. Only the person who
  asked and chat admins can stop or continue a follow.
- Limits: 3 active follows per person (all chats together), 5 per chat.
- If checks keep failing, they are retried with growing pauses for about 15 hours, then the bot says so and stops.
- Turning GPT off for the chat stops its follows at their next check, without a message.
- Prices of products are not supported yet.

## How it works

- Replies to the bot are normally answered only if it remembers its message, which a restart erases. Requests
  to follow and replies to follow messages are recognized by their text instead (`modules/message_processor.py`).
- `modules/follow.py`: the `follow_topic` / `stop_following` tools of the answering model, the
  schedule, the check and the messages. Random replies don't get the tools.
- `follow_tick` runs every minute and claims due rows of the `follows` table, so a restart loses nothing.
- A check is one request to `FOLLOW_MODEL` with one Exa search ($0.007, most of the cost). The
  model gets `known_facts`, what the chat was already told, and returns JSON.
- An update is dropped unless its link is among the search results.
- If the conversation had no facts yet, the first check runs at once and only records them.
