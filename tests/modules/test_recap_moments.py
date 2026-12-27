"""Tests for modules.recap_moments and the reaction tracking behind it."""

from collections import Counter
from collections.abc import Iterator
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram import Chat, MessageReactionUpdated, ReactionTypeCustomEmoji, ReactionTypeEmoji, User

from modules import privacy
from modules import recap_moments as rm
from modules.database import Database
from modules.event_tracker import record_message_reactions
from modules.handlers.reaction_update_handler import handle_reaction_update


@pytest.fixture(autouse=True)
def reset_privacy() -> Iterator[None]:
    privacy._reset_for_tests()
    yield
    privacy._reset_for_tests()


class TestTopMessage:
    def test_ties_use_other_count_then_earliest(self) -> None:
        assert rm._top_message({1: 3, 2: 3, 3: 3}, {2: 1, 3: 1}, 2) == 2

    def test_below_minimum(self) -> None:
        assert rm._top_message({1: 1}, {}, 2) is None
        assert rm._top_message({}, {}, 2) is None


class TestFunniest:
    def test_marker_is_cut_out(self) -> None:
        assert rm.extract_funniest("Текст\n\n[[funny: #7]]", {7}) == ("Текст", 7)

    def test_made_up_id_is_ignored(self) -> None:
        assert rm.extract_funniest("Текст [[funny:8]]", {7}) == ("Текст", None)

    def test_laughs_decide_over_llm(self) -> None:
        top, pick = rm.Moment(1, "@a", "мем"), rm.Moment(2, "@b", "жарт")
        engagement = rm.Engagement(emojis={1: Counter({"🤣": 2, "😁": 1}), 2: Counter({"🔥": 9})}, top_laughed=top)
        assert engagement.laughs(1) == 3
        assert engagement.laughs(2) == 0
        assert rm.pick_funniest(engagement, pick) == top
        assert "😂 Найсмішніше (реакцій сміху: 3)" in rm.format_moments(engagement, top)

    def test_llm_decides_ties_and_quiet_days(self) -> None:
        top, pick = rm.Moment(1, "@a", "мем"), rm.Moment(2, "@b", "жарт")
        tie = rm.Engagement(emojis={1: Counter({"🤣": 2}), 2: Counter({"😁": 2})}, top_laughed=top)
        assert rm.pick_funniest(tie, pick) == pick
        single_laugh = rm.Engagement(emojis={1: Counter("🤣")}, top_laughed=top)
        assert rm.pick_funniest(single_laugh, pick) == pick
        assert rm.pick_funniest(single_laugh, None) == top
        assert rm.pick_funniest(rm.Engagement(), None) is None


class TestFormatMoments:
    def test_empty(self) -> None:
        assert rm.format_moments(rm.Engagement(), None) == ""

    def test_message_with_several_titles_is_shown_once(self) -> None:
        top = rm.Moment(5, "@a", "смішно")
        engagement = rm.Engagement(
            reactions={5: 3}, emojis={5: Counter({"🤣": 2, "🔥": 1})}, replies={5: 2}, top_reacted=top, top_replied=top
        )
        text = rm.format_moments(engagement, top)
        assert "🔥 Найбільше реакцій: 3 🤣🔥 · 💬 Найбільше відповідей: 2 · 😂 Найсмішніше (реакцій сміху: 2)" in text
        assert text.count("[[msg:5]]") == 1

    def test_blank_line_between_moments(self) -> None:
        engagement = rm.Engagement(replies={5: 3}, top_replied=rm.Moment(5, "@a", "hi"), most_active=("@b", 9))
        assert rm.format_moments(engagement, None) == (
            "<b>🏆 Ключові моменти</b>\n\n"
            "💬 Найбільше відповідей: 3\n<blockquote>@a: hi [[msg:5]]</blockquote>\n\n"
            "⌨️ Найактивніше: @b (повідомлень: 9)"
        )

    def test_funniest_is_shown_in_full(self) -> None:
        joke = "слово " * 60 + "кінцівка"
        moment = rm.Moment(5, "@a", joke)
        engagement = rm.Engagement(replies={5: 3}, top_replied=moment)
        assert f"{joke} [[msg:5]]" in rm.format_moments(engagement, moment)
        assert "кінцівка" not in rm.format_moments(engagement, None)

    def test_long_quote_is_cut_between_words(self) -> None:
        assert rm._quote(rm.Moment(5, "@a", "один два три"), 10) == "@a: один два… [[msg:5]]"
        assert rm._quote(rm.Moment(5, "@a", "x" * 20), 10) == f"@a: {'x' * 9}… [[msg:5]]"

    def test_unknown_author(self) -> None:
        engagement = rm.Engagement(reactions={5: 3}, top_reacted=rm.Moment(5, None, ""))
        assert f"{rm.UNKNOWN_MESSAGE_LABEL} [[msg:5]]" in rm.format_moments(engagement, None)


@pytest.mark.asyncio
class TestGetEngagement:
    async def test_private_users_stay_anonymous(self) -> None:
        privacy._apply(privacy.SCOPE_USER, 1, True)
        conn = MagicMock(execute=AsyncMock())
        conn.fetch = AsyncMock(
            side_effect=[
                [{"message_id": 10, "total": 2, "emojis": "🤣 🔥"}, {"message_id": 11, "total": 1, "emojis": None}],
                [{"message_id": 12, "total": 2}],
                [
                    {"user_id": 1, "username": "secret", "first_name": "S", "total": 9},
                    {"user_id": 2, "username": "bob", "first_name": "B", "total": 3},
                ],
                [
                    {
                        "message_id": 10,
                        "user_id": 2,
                        "username": "bob",
                        "first_name": "B",
                        "text": "hi @secret",
                        "media": "фото",
                    }
                ],
            ]
        )
        pool = MagicMock()
        pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
        pool.acquire.return_value.__aexit__ = AsyncMock(return_value=None)
        with patch.object(rm.Database, "get_pool", new=AsyncMock(return_value=pool)):
            result = await rm.get_engagement(-100, date(2026, 9, 26), date(2026, 9, 26))

        assert result.top_reacted == rm.Moment(10, "@bob", f"[фото] hi {privacy.ANON_LABEL}")
        assert result.top_replied == rm.Moment(12, None, "")
        assert result.most_active == (privacy.ANON_LABEL, 9)
        assert result.note(10) == " (реакцій: 2 🤣🔥, з них сміх: 1)"
        assert result.top_laughed == result.top_reacted


def _reaction(new: list, old: list, user: User | None = None, actor_chat: Chat | None = None) -> MessageReactionUpdated:
    return MessageReactionUpdated(
        chat=Chat(-100, "supergroup"),
        message_id=5,
        date=datetime(2026, 9, 26, 12, 0, tzinfo=UTC),
        old_reaction=old,
        new_reaction=new,
        user=user,
        actor_chat=actor_chat,
    )


@pytest.mark.asyncio
class TestReactionTracking:
    async def test_stores_current_reactions(self) -> None:
        reaction = _reaction([ReactionTypeEmoji("🔥"), ReactionTypeCustomEmoji("123")], [], User(7, "A", False))
        with patch.object(Database, "save_message_reactions", new=AsyncMock()) as save:
            await record_message_reactions(reaction)
        save.assert_awaited_once_with(-100, 5, 7, 2, "🔥", reaction.date)

    async def test_removal_is_stored_for_anonymous_actor_too(self) -> None:
        reaction = _reaction([], [ReactionTypeEmoji("🔥")], actor_chat=Chat(-100, "supergroup"))
        with (
            patch.object(Database, "save_message_reactions", new=AsyncMock()) as save,
            patch("modules.event_tracker.record_bot_event", new=AsyncMock()) as event,
        ):
            await handle_reaction_update(MagicMock(message_reaction=reaction), MagicMock())
        save.assert_awaited_once_with(-100, 5, -100, 0, "", reaction.date)
        event.assert_not_called()
