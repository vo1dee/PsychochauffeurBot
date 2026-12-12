"""Tests for /chess: the menu, the player picker and challenges."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram import Message
from telegram.constants import ChatType

from modules.handlers import chess_command as chess
from modules.handlers.chess_command import chess_command, handle_chess_callback

ENV = {"CHESS_APP_SHORT_NAME": "chess", "CHESS_APP_URL": "", "D1_API_URL": ""}
OWNER, TARGET, OTHER = 100, 200, 300
CHAT = -1001


def _user(user_id: int, name: str = "Name", is_bot: bool = False) -> MagicMock:
    user = MagicMock()
    user.id = user_id
    user.first_name = name
    user.is_bot = is_bot
    return user


def _command_update(chat_type: str = ChatType.SUPERGROUP, reply_from: MagicMock | None = None) -> MagicMock:
    update = MagicMock()
    update.effective_chat.type = chat_type
    update.effective_chat.id = CHAT
    update.effective_user = _user(OWNER, "Owner")
    update.message.reply_text = AsyncMock()
    if reply_from is None:
        update.message.reply_to_message = None
    else:
        update.message.reply_to_message.from_user = reply_from
        update.message.reply_to_message.forum_topic_created = None
    return update


def _context(args: list[str] | None = None) -> MagicMock:
    context = MagicMock()
    context.args = args or []
    context.bot.username = "TestBot"
    return context


def _callback_update(data: str, presser: int, age: timedelta = timedelta(0)) -> MagicMock:
    message = MagicMock(spec=Message)
    message.chat = MagicMock()
    message.chat.id = CHAT
    message.chat.title = "Test chat"
    message.message_id = 77
    message.date = datetime.now(UTC) - age
    message.edit_text = AsyncMock()
    message.delete = AsyncMock()
    message.reply_text = AsyncMock()
    update = MagicMock()
    update.callback_query.data = data
    update.callback_query.from_user = _user(presser, f"U{presser}")
    update.callback_query.message = message
    update.callback_query.answer = AsyncMock()
    return update


def _callbacks(markup) -> list[str]:
    return [button.callback_data for row in markup.inline_keyboard for button in row if button.callback_data]


@pytest.fixture
def d1_client():
    client = MagicMock()
    client.create_chess_game = AsyncMock(return_value={"id": "abcdef0123456789", "card_updated": True})
    client.list_chess_games = AsyncMock(return_value={"active": [], "finished": []})
    with patch.object(chess, "get_d1_api_client", AsyncMock(return_value=client)):
        yield client


# ── /chess ───────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_private_chat_points_to_groups(d1_client) -> None:
    update = _command_update(ChatType.PRIVATE)
    with patch.dict("os.environ", ENV):
        await chess_command(update, _context())
    assert "Зіграй з ботом" in update.message.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_not_configured_without_short_name(d1_client) -> None:
    update = _command_update()
    with patch.dict("os.environ", {"CHESS_APP_SHORT_NAME": ""}):
        await chess_command(update, _context())
    assert "не налаштовано" in update.message.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_menu_offers_picker_and_open_challenge(d1_client) -> None:
    update = _command_update()
    with patch.dict("os.environ", ENV):
        await chess_command(update, _context())
    data = _callbacks(update.message.reply_text.call_args.kwargs["reply_markup"])
    assert data == [f"ch:p:{OWNER}:0", f"ch:t:{OWNER}:0", f"ch:r:{OWNER}", f"ch:k:{OWNER}", f"ch:x:{OWNER}"]


@pytest.mark.asyncio
async def test_reply_challenges_the_author(d1_client) -> None:
    update = _command_update(reply_from=_user(TARGET, "Target"))
    with patch.dict("os.environ", ENV):
        await chess_command(update, _context())
    data = _callbacks(update.message.reply_text.call_args.kwargs["reply_markup"])
    assert f"ch:s:{OWNER}:{TARGET}:w:1:1" in data and f"ch:s:{OWNER}:{TARGET}:b:1:1" in data
    assert f"ch:c:{OWNER}:{TARGET}:r:1:1" in data  # send with the defaults


@pytest.mark.asyncio
async def test_reply_to_a_bot_is_refused(d1_client) -> None:
    update = _command_update(reply_from=_user(TARGET, "Bot", is_bot=True))
    with patch.dict("os.environ", ENV):
        await chess_command(update, _context())
    assert "бот" in update.message.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_unknown_username(d1_client) -> None:
    update = _command_update()
    with (
        patch.dict("os.environ", ENV),
        patch.object(chess.Database, "find_chat_member_by_username", AsyncMock(return_value=None)),
    ):
        await chess_command(update, _context(["@ghost"]))
    assert "@ghost" in update.message.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_known_username_goes_to_colour_choice(d1_client) -> None:
    update = _command_update()
    found = {"user_id": TARGET, "first_name": "Target", "username": "target"}
    with (
        patch.dict("os.environ", ENV),
        patch.object(chess.Database, "find_chat_member_by_username", AsyncMock(return_value=found)),
    ):
        await chess_command(update, _context(["@target"]))
    assert f"ch:c:{OWNER}:{TARGET}:r:1:1" in _callbacks(update.message.reply_text.call_args.kwargs["reply_markup"])


# ── Menu buttons ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_only_the_owner_can_use_the_menu() -> None:
    update = _callback_update(f"ch:p:{OWNER}:0", presser=OTHER)
    await handle_chess_callback(update, _context())
    assert update.callback_query.answer.call_args.kwargs.get("show_alert") is True
    update.callback_query.message.edit_text.assert_not_called()


@pytest.mark.asyncio
async def test_picker_lists_members_without_the_owner_and_pages() -> None:
    members = [{"user_id": OWNER, "first_name": "Owner", "username": None}] + [
        {"user_id": 1000 + i, "first_name": f"P{i}", "username": None} for i in range(10)
    ]
    update = _callback_update(f"ch:p:{OWNER}:0", presser=OWNER)
    with patch.object(chess.Database, "get_recent_chat_members", AsyncMock(return_value=members)):
        await handle_chess_callback(update, _context())
    markup = update.callback_query.message.edit_text.call_args.kwargs["reply_markup"]
    data = _callbacks(markup)
    picks = [d for d in data if d.startswith(f"ch:t:{OWNER}:")]
    assert len(picks) == chess.PAGE_SIZE
    assert f"ch:t:{OWNER}:{OWNER}" not in picks
    assert f"ch:p:{OWNER}:1" in data  # next page


@pytest.mark.asyncio
async def test_settings_screen_keeps_both_choices() -> None:
    update = _callback_update(f"ch:s:{OWNER}:{TARGET}:b:7", presser=OWNER)
    with patch.object(chess.Database, "get_user_first_names", AsyncMock(return_value={TARGET: "Target"})):
        await handle_chess_callback(update, _context())
    markup = update.callback_query.message.edit_text.call_args.kwargs["reply_markup"]
    labels = [button.text for row in markup.inline_keyboard for button in row]
    assert "✓ ⚫ Чорні" in labels and "✓ 7 днів" in labels
    data = _callbacks(markup)
    assert f"ch:c:{OWNER}:{TARGET}:b:7:1" in data
    assert f"ch:s:{OWNER}:{TARGET}:w:7:1" in data  # picking a colour keeps the time
    assert f"ch:s:{OWNER}:{TARGET}:b:3:1" in data  # picking a time keeps the colour


@pytest.mark.asyncio
async def test_colour_choice_posts_a_challenge_and_removes_the_menu() -> None:
    update = _callback_update(f"ch:c:{OWNER}:{TARGET}:w:3", presser=OWNER)
    with patch.object(chess.Database, "get_user_first_names", AsyncMock(return_value={TARGET: "Target"})):
        await handle_chess_callback(update, _context())
    message = update.callback_query.message
    text = message.reply_text.call_args.args[0]
    assert f"tg://user?id={TARGET}" in text
    assert "3 дні на хід" in text
    assert _callbacks(message.reply_text.call_args.kwargs["reply_markup"]) == [
        f"ch:a:{OWNER}:{TARGET}:w:3:1",
        f"ch:d:{OWNER}:{TARGET}",
    ]
    message.delete.assert_awaited_once()


# ── Accept / decline ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_targeted_challenge_cannot_be_taken_by_someone_else(d1_client) -> None:
    update = _callback_update(f"ch:a:{OWNER}:{TARGET}:w", presser=OTHER)
    with patch.dict("os.environ", ENV):
        await handle_chess_callback(update, _context())
    d1_client.create_chess_game.assert_not_called()
    assert update.callback_query.answer.call_args.kwargs.get("show_alert") is True


@pytest.mark.asyncio
async def test_owner_cannot_accept_own_open_challenge(d1_client) -> None:
    update = _callback_update(f"ch:a:{OWNER}:0:r", presser=OWNER)
    with patch.dict("os.environ", ENV):
        await handle_chess_callback(update, _context())
    d1_client.create_chess_game.assert_not_called()


@pytest.mark.asyncio
async def test_expired_challenge(d1_client) -> None:
    update = _callback_update(f"ch:a:{OWNER}:{TARGET}:w", presser=TARGET, age=timedelta(hours=25))
    with patch.dict("os.environ", ENV):
        await handle_chess_callback(update, _context())
    d1_client.create_chess_game.assert_not_called()
    assert "застарів" in update.callback_query.message.edit_text.call_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(("color", "white", "black"), [("w", OWNER, TARGET), ("b", TARGET, OWNER)])
async def test_accept_creates_the_game_with_colours(d1_client, color: str, white: int, black: int) -> None:
    update = _callback_update(f"ch:a:{OWNER}:{TARGET}:{color}:3", presser=TARGET)
    with (
        patch.dict("os.environ", ENV),
        patch.object(chess.Database, "get_user_first_names", AsyncMock(return_value={OWNER: "Owner"})),
    ):
        await handle_chess_callback(update, _context())
    kwargs = d1_client.create_chess_game.call_args.kwargs
    assert (kwargs["white_id"], kwargs["black_id"]) == (white, black)
    assert kwargs["chat_id"] == CHAT and kwargs["card_message_id"] == 77
    assert kwargs["app_link"] == "https://t.me/TestBot/chess"
    assert kwargs["per_move_secs"] == 3 * 86400
    assert kwargs["chat_title"] == "Test chat"
    # The worker edited the card itself.
    update.callback_query.message.edit_text.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("data", "secs"), [(f"ch:a:{OWNER}:{TARGET}:w:0", None), (f"ch:a:{OWNER}:{TARGET}:w", None)])
async def test_no_limit_and_cards_from_before_time_limits(d1_client, data: str, secs: int | None) -> None:
    update = _callback_update(data, presser=TARGET)
    with (
        patch.dict("os.environ", ENV),
        patch.object(chess.Database, "get_user_first_names", AsyncMock(return_value={})),
    ):
        await handle_chess_callback(update, _context())
    assert d1_client.create_chess_game.call_args.kwargs["per_move_secs"] is secs


@pytest.mark.asyncio
async def test_open_challenge_accepted_by_anyone(d1_client) -> None:
    update = _callback_update(f"ch:a:{OWNER}:0:w", presser=OTHER)
    with (
        patch.dict("os.environ", ENV),
        patch.object(chess.Database, "get_user_first_names", AsyncMock(return_value={})),
    ):
        await handle_chess_callback(update, _context())
    kwargs = d1_client.create_chess_game.call_args.kwargs
    assert (kwargs["white_id"], kwargs["black_id"]) == (OWNER, OTHER)


@pytest.mark.asyncio
async def test_falls_back_to_own_card_when_worker_could_not_edit(d1_client) -> None:
    d1_client.create_chess_game.return_value = {"id": "abcdef0123456789", "card_updated": False, "card_error": "x"}
    update = _callback_update(f"ch:a:{OWNER}:{TARGET}:w", presser=TARGET)
    with (
        patch.dict("os.environ", ENV),
        patch.object(chess.Database, "get_user_first_names", AsyncMock(return_value={OWNER: "Owner"})),
    ):
        await handle_chess_callback(update, _context())
    markup = update.callback_query.message.edit_text.call_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].url == "https://t.me/TestBot/chess?startapp=abcdef0123456789"


@pytest.mark.asyncio
async def test_decline_by_target_and_cancel_by_owner() -> None:
    update = _callback_update(f"ch:d:{OWNER}:{TARGET}", presser=TARGET)
    await handle_chess_callback(update, _context())
    assert "відхилив" in update.callback_query.message.edit_text.call_args.args[0]

    update = _callback_update(f"ch:d:{OWNER}:{TARGET}", presser=OWNER)
    await handle_chess_callback(update, _context())
    assert "скасовано" in update.callback_query.message.edit_text.call_args.args[0]

    update = _callback_update(f"ch:d:{OWNER}:{TARGET}", presser=OTHER)
    await handle_chess_callback(update, _context())
    update.callback_query.message.edit_text.assert_not_called()


def test_callback_data_fits_telegram_limit() -> None:
    big = 9_999_999_999_999
    for data in (f"ch:a:{big}:{big}:w:7", f"ch:s:{big}:{big}:r:7", f"ch:p:{big}:99"):
        assert len(data.encode()) <= 64


# ── Chess clock job ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_clock_tick_calls_the_worker(d1_client) -> None:
    d1_client.run_chess_clock = AsyncMock(return_value={"timeouts": 1, "reminders": 0})
    with patch.dict("os.environ", ENV):
        await chess.chess_clock_tick(_context())
    d1_client.run_chess_clock.assert_awaited_once()


@pytest.mark.asyncio
async def test_clock_tick_skipped_when_not_configured(d1_client) -> None:
    d1_client.run_chess_clock = AsyncMock()
    with patch.dict("os.environ", {"CHESS_APP_SHORT_NAME": ""}):
        await chess.chess_clock_tick(_context())
    d1_client.run_chess_clock.assert_not_called()


@pytest.mark.asyncio
async def test_clock_tick_survives_worker_errors(d1_client) -> None:
    d1_client.run_chess_clock = AsyncMock(side_effect=chess.D1ApiError("boom"))
    with patch.dict("os.environ", ENV):
        await chess.chess_clock_tick(_context())


# ── Your games ───────────────────────────────────────────────────────────────

GAMES = [
    {"id": "1111111111111111", "opponent_name": "Аня", "your_turn": True, "turn_deadline": None, "chat_title": "G"},
    {"id": "2222222222222222", "opponent_name": "Bob", "your_turn": False, "turn_deadline": None, "chat_title": "G"},
]


@pytest.mark.asyncio
async def test_menu_puts_your_games_on_top(d1_client) -> None:
    d1_client.list_chess_games.return_value = {"active": GAMES, "finished": []}
    update = _command_update()
    with patch.dict("os.environ", ENV):
        await chess_command(update, _context())
    d1_client.list_chess_games.assert_awaited_once_with(OWNER, CHAT)
    kwargs = update.message.reply_text.call_args.kwargs
    rows = kwargs["reply_markup"].inline_keyboard
    assert rows[0][0].url == "https://t.me/TestBot/chess?startapp=1111111111111111"
    assert rows[0][0].text.startswith("🟢 Аня · твій хід")
    assert rows[1][0].text.startswith("⏳ Bob · хід суперника")
    assert rows[2][0].callback_data == f"ch:p:{OWNER}:0"  # challenge options follow
    assert "твій хід у 1" in update.message.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_menu_still_works_when_the_worker_fails(d1_client) -> None:
    d1_client.list_chess_games.side_effect = chess.D1ApiError("down")
    update = _command_update()
    with patch.dict("os.environ", ENV):
        await chess_command(update, _context())
    data = _callbacks(update.message.reply_text.call_args.kwargs["reply_markup"])
    assert data == [f"ch:p:{OWNER}:0", f"ch:t:{OWNER}:0", f"ch:r:{OWNER}", f"ch:k:{OWNER}", f"ch:x:{OWNER}"]


@pytest.mark.asyncio
async def test_private_chat_lists_all_games(d1_client) -> None:
    d1_client.list_chess_games.return_value = {"active": GAMES, "finished": []}
    update = _command_update(ChatType.PRIVATE)
    with patch.dict("os.environ", ENV):
        await chess_command(update, _context())
    d1_client.list_chess_games.assert_awaited_once_with(OWNER, None)
    rows = update.message.reply_text.call_args.kwargs["reply_markup"].inline_keyboard
    assert "G" in rows[0][0].text  # the group is named in private
    urls = [b.url for row in rows for b in row if b.url]
    assert "https://t.me/TestBot/chess" in urls  # the full list in the Mini App
    assert "https://t.me/TestBot/chess?startapp=new" in urls  # play the bot


@pytest.mark.asyncio
async def test_private_chat_uses_web_app_buttons(d1_client) -> None:
    d1_client.list_chess_games.return_value = {"active": GAMES, "finished": []}
    update = _command_update(ChatType.PRIVATE)
    with patch.dict("os.environ", {**ENV, "D1_API_URL": "https://w.example.dev/"}):
        await chess_command(update, _context())
    rows = update.message.reply_text.call_args.kwargs["reply_markup"].inline_keyboard
    apps = [b.web_app.url for row in rows for b in row if b.web_app]
    assert apps == [
        "https://w.example.dev/chess?game=1111111111111111",
        "https://w.example.dev/chess?game=2222222222222222",
        "https://w.example.dev/chess?tab=games",  # all games
        "https://w.example.dev/chess?tab=games",  # play the bot
        "https://w.example.dev/chess?tab=profile",
    ]
    assert not [b.url for row in rows for b in row if b.url]


@pytest.mark.asyncio
async def test_group_menu_keeps_direct_links(d1_client) -> None:
    d1_client.list_chess_games.return_value = {"active": GAMES, "finished": []}
    update = _command_update()
    with patch.dict("os.environ", {**ENV, "D1_API_URL": "https://w.example.dev"}):
        await chess_command(update, _context())
    rows = update.message.reply_text.call_args.kwargs["reply_markup"].inline_keyboard
    assert not [b for row in rows for b in row if b.web_app]


def test_page_url_and_query() -> None:
    with patch.dict("os.environ", {"CHESS_APP_URL": "https://x.dev/board", "D1_API_URL": "https://w.dev"}):
        assert chess._page_url() == "https://x.dev/board"
    assert chess._page_query("p_42") == "?profile=42"
    assert chess._page_query("p_0") == "?tab=profile"
    assert chess._page_query("new") == "?tab=games"
    assert chess._page_query("") == "?tab=games"
    assert chess._page_query("abcdef0123456789") == "?game=abcdef0123456789"


def test_time_left_labels() -> None:
    soon = (datetime.now(UTC) + timedelta(minutes=30)).isoformat()
    hours = (datetime.now(UTC) + timedelta(hours=5, minutes=5)).isoformat()
    days = (datetime.now(UTC) + timedelta(days=3, hours=1)).isoformat().replace("+00:00", "Z")
    assert chess._time_left(soon) == "<1 год"
    assert chess._time_left(hours) == "5 год"
    assert chess._time_left(days) == "3 д"
    assert chess._time_left(None) == ""


# ── Rated / casual, stats, leaderboard ───────────────────────────────────────


@pytest.mark.asyncio
async def test_casual_choice_reaches_the_card_and_the_game(d1_client) -> None:
    update = _callback_update(f"ch:s:{OWNER}:{TARGET}:w:3:0", presser=OWNER)
    with (
        patch.dict("os.environ", ENV),
        patch.object(chess.Database, "get_user_first_names", AsyncMock(return_value={})),
    ):
        await handle_chess_callback(update, _context())
    data = _callbacks(update.callback_query.message.edit_text.call_args.kwargs["reply_markup"])
    assert f"ch:c:{OWNER}:{TARGET}:w:3:0" in data
    assert f"ch:s:{OWNER}:{TARGET}:w:3:1" in data  # switch back to rated

    accept = _callback_update(f"ch:a:{OWNER}:{TARGET}:w:3:0", presser=TARGET)
    with (
        patch.dict("os.environ", ENV),
        patch.object(chess.Database, "get_user_first_names", AsyncMock(return_value={})),
    ):
        await handle_chess_callback(accept, _context())
    assert d1_client.create_chess_game.call_args.kwargs["rated"] is False


@pytest.mark.asyncio
async def test_old_cards_without_the_flag_are_rated(d1_client) -> None:
    update = _callback_update(f"ch:a:{OWNER}:{TARGET}:w:3", presser=TARGET)
    with (
        patch.dict("os.environ", ENV),
        patch.object(chess.Database, "get_user_first_names", AsyncMock(return_value={})),
    ):
        await handle_chess_callback(update, _context())
    assert d1_client.create_chess_game.call_args.kwargs["rated"] is True


def test_challenge_text_names_the_kind() -> None:
    assert "товариська" in chess.challenge_text(OWNER, "A", TARGET, "B", "w", 1, rated=False)
    assert "рейтингова" in chess.challenge_text(OWNER, "A", TARGET, "B", "w", 1)


def test_stats_text() -> None:
    text = chess.stats_text(
        {
            "rating_label": "1624?",
            "games": 4,
            "wins": 2,
            "losses": 1,
            "draws": 1,
            "provisional": True,
            "streak": {"outcome": "win", "count": 2},
        },
        "Аня <3",
    )
    assert "1624?" in text and "Аня &lt;3" in text and "63%" in text and "2 перемог поспіль" in text
    assert "Ще жодної" in chess.stats_text({"rating_label": "1500?", "games": 0}, "X")


@pytest.mark.asyncio
async def test_stats_command(d1_client) -> None:
    d1_client.chess_stats = AsyncMock(return_value={"rating_label": "1700", "games": 1, "wins": 1})
    update = _command_update()
    with patch.dict("os.environ", ENV):
        await chess_command(update, _context(args=["stats"]))
    d1_client.chess_stats.assert_awaited_once_with(OWNER)
    kwargs = update.message.reply_text.call_args.kwargs
    assert kwargs["reply_markup"].inline_keyboard[0][0].url == f"https://t.me/TestBot/chess?startapp=p_{OWNER}"


@pytest.mark.asyncio
async def test_top_command(d1_client) -> None:
    d1_client.chess_top = AsyncMock(
        return_value={"players": [{"user_id": 1, "name": "Аня", "rating_label": "1624?", "games": 3}]}
    )
    update = _command_update()
    with patch.dict("os.environ", ENV):
        await chess_command(update, _context(args=["top"]))
    d1_client.chess_top.assert_awaited_once_with(CHAT)
    assert "🥇 Аня — <b>1624?</b>" in update.message.reply_text.call_args.args[0]


# ── Bot games and random opponents ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_menu_links_to_bot_games() -> None:
    with patch.dict("os.environ", ENV):
        markup = chess.menu_markup(OWNER, "TestBot")
    urls = [b.url for row in markup.inline_keyboard for b in row if b.url]
    assert "https://t.me/TestBot/chess?startapp=new" in urls


@pytest.mark.asyncio
async def test_random_opponent_waiting(d1_client) -> None:
    d1_client.chess_seek = AsyncMock(return_value={"status": "waiting", "since": "x", "expires_at": "y", "waiting": 0})
    update = _callback_update(f"ch:r:{OWNER}", presser=OWNER)
    with patch.dict("os.environ", ENV):
        await handle_chess_callback(update, _context())
    d1_client.chess_seek.assert_awaited_once()
    kwargs = update.callback_query.message.edit_text.call_args
    assert "Шукаю суперника" in kwargs.args[0]
    assert _callbacks(kwargs.kwargs["reply_markup"]) == [f"ch:q:{OWNER}"]


@pytest.mark.asyncio
async def test_random_opponent_matched(d1_client) -> None:
    d1_client.chess_seek = AsyncMock(
        return_value={"status": "matched", "game": {"id": "abcdef0123456789", "opponent_name": "Zed <x>"}}
    )
    update = _callback_update(f"ch:r:{OWNER}", presser=OWNER)
    with patch.dict("os.environ", ENV):
        await handle_chess_callback(update, _context())
    call = update.callback_query.message.edit_text.call_args
    assert "Zed &lt;x&gt;" in call.args[0]
    assert call.kwargs["reply_markup"].inline_keyboard[0][0].url.endswith("startapp=abcdef0123456789")


@pytest.mark.asyncio
async def test_cancel_search(d1_client) -> None:
    d1_client.chess_cancel_seek = AsyncMock(return_value={"cancelled": True})
    update = _callback_update(f"ch:q:{OWNER}", presser=OWNER)
    with patch.dict("os.environ", ENV):
        await handle_chess_callback(update, _context())
    d1_client.chess_cancel_seek.assert_awaited_once_with(OWNER)


@pytest.mark.asyncio
async def test_someone_else_cannot_search_from_your_menu(d1_client) -> None:
    d1_client.chess_seek = AsyncMock()
    update = _callback_update(f"ch:r:{OWNER}", presser=OTHER)
    with patch.dict("os.environ", ENV):
        await handle_chess_callback(update, _context())
    d1_client.chess_seek.assert_not_awaited()
