"""Following topics: schedule, tools, checks, messages and buttons (the database is mocked)."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram import InlineKeyboardMarkup
from telegram.error import BadRequest, Forbidden, TimedOut

from config_v2.schema import GPTConfig
from modules import follow as follow_module
from modules.callback_handler_service import CallbackHandlerService
from modules.follow import CheckResult, FollowCheckError, after_night, next_check, process_follow
from modules.handlers.follow_commands import follows_command, handle_follow_callback
from modules.utils import ChatHistoryManager

# 12:00 in Kyiv
NOON = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
CHAT_ID = -100
URL = "https://www.reuters.com/cuba"


def make_follow(**changes):
    row = {
        "id": 7,
        "chat_id": CHAT_ID,
        "user_id": 1,
        "message_id": 55,
        "thread_id": None,
        "kind": "news",
        "topic": "Удар США по Кубі",
        "query": "US strike Cuba",
        "known_facts": "The US struck the Havana port.",
        "duration_minutes": 48 * 60,
        "fixed_term": False,
        "active": True,
        "failures": 0,
        "started_at": NOON,
        "expires_at": NOON + timedelta(hours=48),
        "next_check_at": NOON,
        "last_update_at": None,
    }
    return {**row, **changes}


def make_update(user_id=1):
    update = MagicMock()
    update.effective_chat.id = CHAT_ID
    update.effective_chat.type = "supergroup"
    update.effective_user.id = user_id
    update.message.message_id = 55
    update.message.is_topic_message = False
    update.message.reply_text = AsyncMock()
    return update


def call(**args):
    return {"function": {"arguments": json.dumps(args)}}


@pytest.fixture
def db():
    database = MagicMock()
    for name in (
        "create_follow",
        "resume_follow",
        "stop_follow",
        "get_follow",
        "get_active_follows",
        "claim_due_follows",
        "save_follow_check",
    ):
        setattr(database, name, AsyncMock())
    database.get_follow.return_value = make_follow()
    database.resume_follow.return_value = None
    with (
        patch("modules.follow.Database", database),
        patch("modules.handlers.follow_commands.Database", database),
        patch("modules.follow.get_config", new=AsyncMock(return_value=GPTConfig())),
    ):
        yield database


@pytest.fixture
def history():
    manager = ChatHistoryManager()
    with patch("modules.utils.chat_history_manager", manager):
        yield manager


@pytest.fixture
def bot():
    bot = MagicMock()
    bot.send_message = AsyncMock(return_value=MagicMock(message_id=900))
    return bot


def buttons(markup):
    return [button.callback_data for row in markup.inline_keyboard for button in row]


# --- Schedule ---


@pytest.mark.parametrize(
    ("utc", "expected"),
    [
        ((28, 10, 0), (28, 10, 0)),  # noon stays
        ((28, 21, 0), (29, 6, 0)),  # 23:00 -> 08:00 tomorrow
        ((28, 23, 30), (29, 6, 0)),  # 01:30 -> 08:00 the same morning
        ((29, 6, 0), (29, 6, 0)),  # 08:00 stays
    ],
)
def test_after_night(utc, expected):
    day, hour, minute = utc
    assert after_night(datetime(2026, 12, day, hour, minute, tzinfo=UTC)) == datetime(2026, 12, *expected, tzinfo=UTC)


@pytest.mark.parametrize(("age", "wait"), [(0, 1), (5, 1), (7, 3), (24, 6)])
def test_news_checks_get_rarer(age, wait):
    now = NOON + timedelta(hours=age)
    follow = make_follow(expires_at=NOON + timedelta(days=5))
    assert next_check(follow, now) == after_night(now + timedelta(hours=wait))


def test_event_is_checked_twice_a_day_and_a_short_one_like_news():
    month = make_follow(kind="event", duration_minutes=30 * 24 * 60, expires_at=NOON + timedelta(days=30))
    assert next_check(month, NOON) == after_night(NOON + timedelta(hours=12))
    short = make_follow(kind="event", duration_minutes=6 * 60, expires_at=NOON + timedelta(hours=6))
    assert next_check(short, NOON) == NOON + timedelta(hours=1)


def test_last_check_falls_on_the_end_of_the_term():
    follow = make_follow(expires_at=NOON + timedelta(minutes=20))
    assert next_check(follow, NOON) == NOON + timedelta(minutes=20)


def test_default_news_follow_costs_at_most_16_checks():
    follow, now, checks = make_follow(), NOON, 0
    while now < follow["expires_at"]:
        now = next_check(follow, now)
        checks += 1
    assert checks <= 16


# --- Tools ---


@pytest.mark.asyncio
async def test_follow_tool_saves_the_follow_and_reports_it(db):
    db.create_follow.side_effect = lambda follow, *_: ({**follow, "id": 7}, None)
    created = []
    _, handler = follow_module.make_follow_tools(make_update(), MagicMock(), created)["follow_topic"]

    result = json.loads(
        await handler(call(topic="*Удар* по [Кубі]", query="US strike Cuba", kind="news", known_facts="Port hit."))
    )

    assert result["following"] == "Удар по Кубі"
    row = created[0]
    assert (row["chat_id"], row["user_id"], row["message_id"], row["thread_id"]) == (CHAT_ID, 1, 55, None)
    assert row["duration_minutes"] == 48 * 60 and row["fixed_term"] is False
    assert row["next_check_at"] > row["started_at"]
    assert buttons(follow_module.created_keyboard(created)) == ["fl:s:7"]


@pytest.mark.asyncio
async def test_first_check_runs_at_once_when_nothing_is_known(db):
    db.create_follow.side_effect = lambda follow, *_: ({**follow, "id": 7}, None)
    row = await follow_module.start_follow(make_update(), {"topic": "t", "query": "q", "kind": "event"}, NOON)
    assert row["next_check_at"] == NOON


@pytest.mark.parametrize(
    ("kind", "hours", "expected"),
    [
        ("news", None, (timedelta(hours=48), False)),
        ("news", 168, (timedelta(days=7), True)),
        ("news", 10_000, (timedelta(days=7), True)),
        ("event", 10_000, (timedelta(days=30), True)),
        ("news", 0.1, (timedelta(hours=1), True)),
        ("news", -5, (timedelta(hours=48), False)),
        ("news", "soon", (timedelta(hours=48), False)),
        ("news", float("inf"), (timedelta(hours=48), False)),
    ],
)
def test_duration_limits(kind, hours, expected):
    assert follow_module._duration(kind, hours) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", ["user_limit", "chat_limit", "duplicate"])
async def test_follow_tool_reports_refusals(db, refused):
    db.create_follow.return_value = (None, refused)
    created = []
    _, handler = follow_module.make_follow_tools(make_update(), MagicMock(), created)["follow_topic"]
    assert "error" in json.loads(await handler(call(topic="t", query="q", kind="news", known_facts="x")))
    assert created == []


@pytest.mark.asyncio
async def test_stop_tool(db):
    context = MagicMock()
    context.bot.get_chat_member = AsyncMock(return_value=MagicMock(status="member"))

    async def stop(user_id=1, **args):
        _, handler = follow_module.make_follow_tools(make_update(user_id), context, [])["stop_following"]
        return json.loads(await handler(call(**args)))

    db.get_active_follows.return_value = []
    assert "error" in await stop()

    db.get_active_follows.return_value = [make_follow()]
    assert "error" in await stop(user_id=2)
    db.stop_follow.assert_not_awaited()
    assert await stop() == {"stopped": "Удар США по Кубі"}

    db.stop_follow.reset_mock()
    db.get_active_follows.return_value = [make_follow(), make_follow(id=8, topic="GTA VI")]
    assert [item["id"] for item in (await stop())["choose"]] == [7, 8]
    db.stop_follow.assert_not_awaited()
    assert await stop(id=8) == {"stopped": "GTA VI"}
    db.stop_follow.assert_awaited_once_with(8)


# --- Search and comparison ---


def model_reply(**changes):
    content = {"has_update": True, "update": "Є жертви.", "source_url": URL, "known_facts": "All", "finished": False}
    return {
        "choices": [
            {
                "message": {
                    "content": json.dumps({**content, **changes}),
                    "annotations": [{"type": "url_citation", "url_citation": {"url": URL + "/", "title": "R"}}],
                }
            }
        ]
    }


async def run_check(reply):
    create = AsyncMock(**({"side_effect": reply} if isinstance(reply, Exception) else {"return_value": reply}))
    with patch("modules.gpt.OpenAIAsyncClient.Chat.Completions.create", new=create):
        return await follow_module.check_topic(make_follow(), NOON), create


@pytest.mark.asyncio
async def test_check_searches_once_and_tells_the_model_what_is_known():
    result, create = await run_check(model_reply())
    assert result == CheckResult("Є жертви.", URL + "/", "All", False)
    create.assert_awaited_once()
    kwargs = create.call_args.kwargs
    assert kwargs["model"] == follow_module.FOLLOW_MODEL
    assert kwargs["plugins"][0]["engine"] == "exa"
    assert "The US struck the Havana port." in kwargs["messages"][0]["content"]
    assert kwargs["messages"][-1]["content"].startswith("US strike Cuba")


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{"has_update": False}, {"source_url": "https://made.up"}, {"source_url": ""}])
async def test_check_drops_updates_without_a_real_source(changes):
    result, _ = await run_check(model_reply(finished=True, **changes))
    assert result.update == "" and result.finished is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        RuntimeError("down"),
        {"choices": [{"message": {"content": "not json"}}]},
        {"choices": [{"message": {"content": "{}", "annotations": []}}]},
        {},
    ],
)
async def test_check_failures_are_reported(reply):
    with pytest.raises(FollowCheckError):
        await run_check(reply)


# --- One check of a follow ---


async def process(bot, follow, result, now=NOON + timedelta(hours=1)):
    outcome = {"side_effect": result} if isinstance(result, Exception) else {"return_value": result}
    with patch("modules.follow.check_topic", new=AsyncMock(**outcome)):
        await process_follow(bot, follow, now)


NOTHING = CheckResult("", "", "rephrased", False)
UPDATE = CheckResult("Є <жертви>.", URL, "New facts", False)


@pytest.mark.asyncio
async def test_nothing_new_stays_silent_and_keeps_the_facts(db, bot, history):
    await process(bot, make_follow(), NOTHING)
    bot.send_message.assert_not_awaited()
    saved = db.save_follow_check.call_args.kwargs
    assert saved["active"] is True
    assert saved["known_facts"] == "The US struck the Havana port."
    assert saved["next_check_at"] == NOON + timedelta(hours=2)


@pytest.mark.asyncio
async def test_update_is_posted_as_a_reply_with_source_and_stop_button(db, bot, history):
    await process(bot, make_follow(failures=2), UPDATE)

    sent = bot.send_message.call_args
    assert "Є &lt;жертви&gt;." in sent.args[1]
    assert f'<a href="{URL}">reuters.com</a>' in sent.args[1]
    assert sent.kwargs["reply_to_message_id"] == 55 and sent.kwargs["disable_notification"] is False
    assert buttons(sent.kwargs["reply_markup"]) == ["fl:s:7"]
    saved = db.save_follow_check.call_args.kwargs
    assert saved["known_facts"] == "New facts" and saved["failures"] == 0
    assert saved["last_update_at"] == NOON + timedelta(hours=1)
    # A reply to the update continues the conversation
    assert history.find_message(CHAT_ID, 900)["is_gpt"] is True


@pytest.mark.asyncio
async def test_first_look_only_records_the_facts(db, bot, history):
    await process(bot, make_follow(known_facts=""), UPDATE)
    bot.send_message.assert_not_awaited()
    saved = db.save_follow_check.call_args.kwargs
    assert saved["known_facts"] == "New facts" and saved["last_update_at"] is None

    await process(bot, make_follow(known_facts=""), CheckResult("", "", "", False))
    assert db.save_follow_check.call_args.kwargs["known_facts"] == follow_module.NO_FACTS


@pytest.mark.asyncio
async def test_event_that_already_happened_is_told_at_the_first_look(db, bot, history):
    await process(bot, make_follow(kind="event", known_facts=""), UPDATE._replace(finished=True))
    assert "Подія сталася. Більше не стежу." in bot.send_message.call_args.args[1]
    assert db.save_follow_check.call_args.kwargs["active"] is False


@pytest.mark.asyncio
async def test_finished_story_ends_in_one_message(db, bot, history):
    await process(bot, make_follow(), UPDATE._replace(finished=True))
    bot.send_message.assert_awaited_once()
    assert buttons(bot.send_message.call_args.kwargs["reply_markup"]) == ["fl:c:7"]
    assert db.save_follow_check.call_args.kwargs["active"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "hours", "reason"),
    [
        ({}, 24, "нічого нового"),
        ({"fixed_term": True}, 24, None),
        ({"kind": "event", "duration_minutes": 43200, "expires_at": NOON + timedelta(days=30)}, 24, None),
        ({"last_update_at": NOON + timedelta(hours=10)}, 24, None),
        ({"last_update_at": NOON + timedelta(hours=40)}, 48, "Термін вийшов"),
    ],
)
async def test_quiet_and_expired_follows_close_silently(db, bot, history, changes, hours, reason):
    await process(bot, make_follow(**changes), NOTHING, NOON + timedelta(hours=hours))
    assert db.save_follow_check.call_args.kwargs["active"] is (reason is None)
    if reason is None:
        bot.send_message.assert_not_awaited()
    else:
        assert reason in bot.send_message.call_args.args[1]
        assert bot.send_message.call_args.kwargs["disable_notification"] is True
        assert buttons(bot.send_message.call_args.kwargs["reply_markup"]) == ["fl:r:7"]


@pytest.mark.asyncio
async def test_stop_pressed_during_the_search_wins(db, bot, history):
    db.get_follow.return_value = make_follow(active=False)
    await process(bot, make_follow(), UPDATE)
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_checks_back_off_and_then_give_up(db, bot, history):
    await process(bot, make_follow(failures=1), FollowCheckError("down"))
    saved = db.save_follow_check.call_args.kwargs
    assert saved["active"] is True and saved["failures"] == 2
    assert saved["next_check_at"] == NOON + timedelta(hours=2)
    bot.send_message.assert_not_awaited()

    await process(bot, make_follow(failures=follow_module.MAX_FAILURES - 1), FollowCheckError("down"))
    assert db.save_follow_check.call_args.kwargs["active"] is False
    assert "Не вдається перевірити" in bot.send_message.call_args.args[1]


@pytest.mark.asyncio
async def test_undelivered_update_is_tried_again(db, bot, history):
    bot.send_message.side_effect = TimedOut()
    await process(bot, make_follow(), UPDATE)
    saved = db.save_follow_check.call_args.kwargs
    assert saved["active"] is True and saved["failures"] == 1
    assert saved["known_facts"] == "The US struck the Havana port."


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [Forbidden("bot was kicked"), BadRequest("Chat not found")])
async def test_follow_stops_when_the_chat_is_gone(db, bot, history, error):
    bot.send_message.side_effect = error
    await process(bot, make_follow(), UPDATE)
    db.stop_follow.assert_awaited_once_with(7)
    db.save_follow_check.assert_not_awaited()


@pytest.mark.asyncio
async def test_follow_stops_when_gpt_is_off_in_the_chat(db, bot, history):
    with patch("modules.follow.get_config", new=AsyncMock(return_value=GPTConfig(enabled=False))):
        await process(bot, make_follow(), UPDATE)
    db.stop_follow.assert_awaited_once_with(7)
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_tick_checks_every_due_follow(db):
    db.claim_due_follows.return_value = [make_follow(), make_follow(id=8)]
    with patch("modules.follow.process_follow", new=AsyncMock()) as run:
        await follow_module.follow_tick(MagicMock())
    assert [c.args[1]["id"] for c in run.await_args_list] == [7, 8]


# --- Buttons and /follows ---


def make_query(data, markup=None, user_id=1):
    update = make_update(user_id)
    query = update.callback_query
    query.data = data
    query.message.reply_markup = markup
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.edit_message_reply_markup = AsyncMock()
    context = MagicMock()
    context.bot.get_chat_member = AsyncMock(return_value=MagicMock(status="member"))
    return update, context, query


@pytest.mark.asyncio
async def test_stop_button_turns_into_continue_and_leaves_other_topics(db):
    markup = follow_module.created_keyboard([make_follow(), make_follow(id=8, topic="GTA VI")])
    update, context, query = make_query("fl:s:7", markup)
    # Through the router, which must not answer the query itself
    await CallbackHandlerService().handle_callback_query(update, context)

    db.stop_follow.assert_awaited_once_with(7)
    query.answer.assert_awaited_once()
    new_markup = query.edit_message_reply_markup.call_args.args[0]
    assert isinstance(new_markup, InlineKeyboardMarkup)
    assert buttons(new_markup) == ["fl:c:7", "fl:s:8"]
    assert new_markup.inline_keyboard[0][0].text == "▶️ Продовжити: Удар США по Кубі"


@pytest.mark.asyncio
async def test_strangers_and_other_chats_cannot_press_the_buttons(db):
    update, context, query = make_query("fl:s:7", user_id=2)
    await handle_follow_callback(update, context)
    assert query.answer.call_args.kwargs["show_alert"] is True

    db.get_follow.return_value = make_follow(chat_id=-200)
    update, context, query = make_query("fl:s:7")
    await handle_follow_callback(update, context)
    db.stop_follow.assert_not_awaited()


@pytest.mark.asyncio
async def test_continue_from_the_closing_message(db):
    db.get_follow.return_value = make_follow(active=False)
    update, context, query = make_query("fl:r:7")
    await handle_follow_callback(update, context)
    db.resume_follow.assert_awaited_once()
    assert "Знову стежу" in query.edit_message_text.call_args.args[0]
    assert buttons(query.edit_message_text.call_args.kwargs["reply_markup"]) == ["fl:s:7"]


@pytest.mark.asyncio
async def test_continue_over_the_limit_is_refused(db):
    db.get_follow.return_value = make_follow(active=False)
    db.resume_follow.return_value = "user_limit"
    update, context, query = make_query("fl:c:7", follow_module.created_keyboard([make_follow()]))
    await handle_follow_callback(update, context)
    assert query.answer.call_args.kwargs["show_alert"] is True
    query.edit_message_reply_markup.assert_not_awaited()


@pytest.mark.asyncio
async def test_follows_lists_topics_and_stops_from_the_list(db):
    db.get_active_follows.return_value = [make_follow(topic="A & B"), make_follow(id=8, kind="event")]
    update = make_update()
    await follows_command(update, MagicMock())
    sent = update.message.reply_text.call_args
    assert "1. A &amp; B — новини, до 30.12, 12:00" in sent.args[0]
    assert buttons(sent.kwargs["reply_markup"]) == ["fl:l:7", "fl:l:8"]

    db.get_active_follows.return_value = []
    update, context, query = make_query("fl:l:7")
    await handle_follow_callback(update, context)
    db.stop_follow.assert_awaited_once_with(7)
    assert "ні за чим не стежу" in query.edit_message_text.call_args.args[0]


# --- The answer that starts a follow ---


async def answer(update, response_type, complete):
    from modules import gpt

    context = MagicMock()
    context.bot.username = "TestBot"
    context.bot_data = {}
    with (
        patch("modules.gpt.get_config", new=AsyncMock(return_value=GPTConfig())),
        patch("modules.gpt.get_context_messages", new=AsyncMock(return_value=[])),
        patch("modules.gpt._ensure_chat_if_available", new=AsyncMock(return_value=str(CHAT_ID))),
        patch("modules.gpt.get_system_prompt", new=AsyncMock(return_value="You are helpful.")),
        patch("modules.gpt._link_context_message", new=AsyncMock(return_value=None)),
        patch("modules.gpt._image_context_message", new=AsyncMock(return_value=None)),
        patch("modules.gpt.send_aliexpress_sticker_if_needed", new=AsyncMock()),
        patch("modules.gpt._complete_with_tools", new=complete),
    ):
        await gpt.gpt_response(update, context, response_type=response_type)


@pytest.mark.asyncio
async def test_answer_gets_the_term_and_a_stop_button(db, history):
    db.create_follow.side_effect = lambda follow, *_: ({**follow, "id": 7}, None)
    update = make_update()
    update.message.text = "можеш тримати у курсі?"

    async def complete(model, messages, max_tokens, temperature, extra_tools):
        assert follow_module.FOLLOW_TOOL_RULES in messages[0]["content"]
        await extra_tools["follow_topic"][1](call(topic="Куба", query="Cuba", kind="news", known_facts="x"))
        return "Добре, напишу.\n🔔 Стежу: вигадане — до 01.01"

    await answer(update, "mention", complete)

    sent = update.message.reply_text.call_args
    assert sent.args[0].startswith("Добре, напишу.\n\n🔔 Стежу: Куба — до ")
    assert "вигадане" not in sent.args[0]
    assert buttons(sent.kwargs["reply_markup"]) == ["fl:s:7"]


@pytest.mark.asyncio
async def test_random_replies_cannot_start_a_follow(db, history):
    update = make_update()
    update.message.text = "привіт"
    complete = AsyncMock(return_value="Привіт")
    await answer(update, "random", complete)
    assert "follow_topic" not in complete.call_args.args[4]
