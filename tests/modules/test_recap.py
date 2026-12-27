"""Tests for modules.recap: header formatting, splitting, generation and the tick job."""

from datetime import date, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config_v2.schema import GPTConfig
from modules import recap
from modules.recap_moments import Engagement, Moment


@pytest.fixture(autouse=True)
def engagement():  # type: ignore[no-untyped-def]
    """Reactions/replies of the period; empty unless a test sets return_value."""
    with patch.object(recap, "get_engagement", new=AsyncMock(return_value=Engagement())) as mock:
        yield mock


class TestFormatRecapHeader:
    def test_single_day(self) -> None:
        header = recap.format_recap_header("Гурт", date(2026, 9, 27))
        assert header == "📜 <b>РЕКАП Гурт | 27 вересня</b>"

    def test_first_day_of_month(self) -> None:
        header = recap.format_recap_header("Гурт", date(2026, 10, 1))
        assert header == "📜 <b>РЕКАП Гурт | 1 жовтня</b>"

    def test_two_days_same_month(self) -> None:
        header = recap.format_recap_header("Чат", date(2026, 10, 30), days=2)
        assert "| 29–30 жовтня</b>" in header

    def test_range_across_months(self) -> None:
        header = recap.format_recap_header("Чат", date(2026, 11, 1), days=2)
        assert "| 31 жовтня – 1 листопада</b>" in header

    def test_no_title(self) -> None:
        header = recap.format_recap_header(None, date(2026, 9, 27))
        assert header == "📜 <b>РЕКАП | 27 вересня</b>"


class TestSplitRecap:
    def test_short_text_not_split(self) -> None:
        text = "short"
        assert recap._split_recap(text) == [text]

    def test_splits_on_section_boundary(self) -> None:
        # Two adjacent short sections should be combined into one chunk,
        # while a section that would overflow starts a new chunk.
        short_a, short_b, long_c = "a" * 500, "b" * 500, "c" * 3500
        text = "\n\n".join([short_a, short_b, long_c])
        chunks = recap._split_recap(text, max_len=4000)
        assert len(chunks) == 2
        assert chunks[0] == f"{short_a}\n\n{short_b}"
        assert chunks[1] == long_c
        for chunk in chunks:
            assert len(chunk) <= 4000

    def test_hard_splits_oversized_section(self) -> None:
        section = "y" * 9000
        chunks = recap._split_recap(section, max_len=4000)
        assert all(len(c) <= 4000 for c in chunks)
        assert "".join(chunks) == section


class TestBuildInputText:
    def test_username_preferred_over_first_name(self) -> None:
        rows = [(datetime(2026, 9, 26, 12, 0), 1, "someuser", "Ім'я", "привіт")]
        text = recap._build_input_text(rows)
        assert text == "[12:00] #1 @someuser: привіт"

    def test_falls_back_to_first_name(self) -> None:
        rows = [(datetime(2026, 9, 26, 12, 0), 1, None, "Ім'я", "привіт")]
        text = recap._build_input_text(rows)
        assert text == "[12:00] #1 Ім'я: привіт"

    def test_truncates_to_most_recent(self) -> None:
        rows = [(datetime(2026, 9, 26, h, 0), 1, "u", None, "x" * 100) for h in range(10)]
        with patch.object(recap, "RECAP_MAX_INPUT_CHARS", 250):
            text = recap._build_input_text(rows)
        # Only the most recent lines should survive, in chronological order.
        assert text.endswith("[09:00] #1 @u: " + "x" * 100)
        assert "[00:00]" not in text


PUBLIC_BASE = "https://t.me/psychochauffeur"


class TestMessageLinkBase:
    def test_public_group_uses_username(self) -> None:
        assert recap._message_link_base(-1001234567890, "psychochauffeur") == PUBLIC_BASE

    def test_private_supergroup_uses_internal_id(self) -> None:
        assert recap._message_link_base(-1001234567890, None) == "https://t.me/c/1234567890"

    def test_internal_id_longer_than_ten_digits(self) -> None:
        # "-100" is an offset, not a literal prefix: it carries for long ids.
        assert recap._message_link_base(-1012345678901, None) == "https://t.me/c/12345678901"

    @pytest.mark.parametrize("chat_id", [-123456789, -1001234567, 123456789])
    def test_basic_group_and_private_chat_have_no_links(self, chat_id: int) -> None:
        assert recap._message_link_base(chat_id, None) is None

    def test_private_chat_username_is_not_a_group(self) -> None:
        assert recap._message_link_base(123456789, "someuser") is None


@pytest.mark.asyncio
class TestGetChatUsername:
    async def test_returns_username(self) -> None:
        bot = MagicMock(get_chat=AsyncMock(return_value=MagicMock(username="somegroup")))
        assert await recap.get_chat_username(bot, -1001234567890) == "somegroup"
        bot.get_chat.assert_awaited_once_with(-1001234567890)

    async def test_lookup_failure_returns_none(self) -> None:
        bot = MagicMock(get_chat=AsyncMock(side_effect=RuntimeError("timed out")))
        assert await recap.get_chat_username(bot, -1001234567890) is None


class TestLinkQuotes:
    def test_markers_become_numbered_links(self) -> None:
        body = "<blockquote>раз [[msg:10]]</blockquote>\n<blockquote>два [[msg:20]]</blockquote>"
        result = recap._link_quotes(body, {10, 20}, PUBLIC_BASE)
        assert '<blockquote>раз <a href="https://t.me/psychochauffeur/10">[1]</a></blockquote>' in result
        assert '<blockquote>два <a href="https://t.me/psychochauffeur/20">[2]</a></blockquote>' in result

    def test_repeated_id_reuses_number(self) -> None:
        result = recap._link_quotes("a [[msg:10]] b [[msg:20]] c [[msg:10]]", {10, 20}, PUBLIC_BASE)
        assert result.count(">[1]<") == 2
        assert result.count(">[2]<") == 1

    def test_unknown_id_dropped(self) -> None:
        result = recap._link_quotes("<blockquote>вигадка [[msg:999]]</blockquote>", {10}, PUBLIC_BASE)
        assert result == "<blockquote>вигадка</blockquote>"

    def test_no_link_base_drops_markers_cleanly(self) -> None:
        body = "<blockquote>раз [[msg:10]]</blockquote>\nдва [[msg:20]], три [[msg:10]] чотири [[msg:20]]"
        result = recap._link_quotes(body, {10, 20}, None)
        assert result == "<blockquote>раз</blockquote>\nдва, три чотири"


@pytest.mark.asyncio
class TestGenerateRecap:
    async def test_below_threshold_returns_none(self) -> None:
        with patch.object(
            recap,
            "get_messages_for_recap",
            new=AsyncMock(return_value=[(datetime(2026, 9, 26, 12, 0), 1, "u", None, "hi")]),
        ):
            result = await recap.generate_recap(123, date(2026, 9, 26), min_messages=5)
        assert result is None

    async def test_now_bypasses_threshold(self) -> None:
        rows = [(datetime(2026, 9, 26, 12, 0), 1, "u", None, "hi")]
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(
            return_value={"choices": [{"message": {"content": "Тіло рекапу"}}]}
        )
        mock_cm = MagicMock()
        mock_cm.ensure_chat = AsyncMock()
        gpt_cfg = GPTConfig()
        mock_prompt = AsyncMock(return_value="prompt")
        with (
            patch.object(recap, "get_messages_for_recap", new=AsyncMock(return_value=rows)),
            patch.object(
                recap.Database, "get_chat_info", new=AsyncMock(return_value={"title": "Чат", "chat_type": "group"})
            ),
            patch.object(recap, "config_manager", new=MagicMock(return_value=mock_cm)),
            patch.object(recap, "get_config", new=AsyncMock(return_value=gpt_cfg)),
            patch.object(recap, "get_system_prompt", new=mock_prompt),
            patch.object(recap, "client", new=mock_client),
        ):
            result = await recap.generate_recap(123, date(2026, 9, 26), min_messages=1)
        assert result is not None
        assert "Тіло рекапу" in result
        assert "РЕКАП" in result
        mock_cm.ensure_chat.assert_awaited_once_with("123", "group", "Чат")
        mock_prompt.assert_awaited_once_with("recap", gpt_cfg)

    async def test_multiple_days_fetched_oldest_first(self) -> None:
        fetch_range = AsyncMock(
            return_value=[
                (datetime(2026, 10, 29, 12, 0), 1, "u", None, "day one"),
                (datetime(2026, 10, 30, 12, 0), 2, "u", None, "day two"),
            ]
        )
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value={"choices": [{"message": {"content": "Тіло"}}]})
        mock_cm = MagicMock()
        mock_cm.ensure_chat = AsyncMock()
        with (
            patch.object(recap, "get_messages_for_recap_range", new=fetch_range),
            patch.object(recap.Database, "get_chat_info", new=AsyncMock(return_value={"title": "Чат"})),
            patch.object(recap, "config_manager", new=MagicMock(return_value=mock_cm)),
            patch.object(recap, "get_config", new=AsyncMock(return_value=GPTConfig())),
            patch.object(recap, "get_system_prompt", new=AsyncMock(return_value="prompt")),
            patch.object(recap, "client", new=mock_client),
        ):
            result = await recap.generate_recap(123, date(2026, 10, 30), min_messages=1, days=2)

        fetch_range.assert_awaited_once_with(123, date(2026, 10, 29), date(2026, 10, 30))
        assert mock_client.chat.completions.create.await_args is not None
        user_message = mock_client.chat.completions.create.await_args.kwargs["messages"][1]["content"]
        assert user_message.index("[29.10 12:00]") < user_message.index("[30.10 12:00]")
        assert result is not None and "29–30 жовтня" in result

    async def _generate(
        self, content: str, chat_id: int = -1001234567890, chat_username: str | None = None, bot: object = None
    ) -> tuple[str | None, str]:
        """Run generate_recap over two messages; returns the recap and the LLM's user message."""
        rows = [
            (datetime(2026, 9, 26, 12, 0), 1, "olena", None, "жарт <3"),
            (datetime(2026, 9, 26, 12, 1), 2, "petro", None, "новина"),
        ]
        mock_client = MagicMock()
        create = AsyncMock(return_value={"choices": [{"message": {"content": content}}]})
        mock_client.chat.completions.create = create
        with (
            patch.object(recap, "get_messages_for_recap", new=AsyncMock(return_value=rows)),
            patch.object(recap.Database, "get_chat_info", new=AsyncMock(return_value=None)),
            patch.object(recap, "config_manager", new=MagicMock(return_value=MagicMock(ensure_chat=AsyncMock()))),
            patch.object(recap, "get_config", new=AsyncMock(return_value=GPTConfig())),
            patch.object(recap, "get_system_prompt", new=AsyncMock(return_value="prompt")),
            patch.object(recap, "client", new=mock_client),
        ):
            result = await recap.generate_recap(
                chat_id, date(2026, 9, 26), min_messages=1, chat_username=chat_username, bot=bot
            )
        assert create.await_args is not None
        return result, create.await_args.kwargs["messages"][1]["content"]

    async def test_key_moments_reach_llm_and_recap(self, engagement: AsyncMock) -> None:
        engagement.return_value = Engagement(
            reactions={50: 4, 2: 1},
            replies={2: 3},
            top_reacted=Moment(50, "@olena", "[фото] кіт"),
            top_replied=Moment(2, "@petro", "новина"),
            most_active=("@petro", 12),
        )
        result, llm_input = await self._generate("Вступ\n\n[[funny:1]]")

        assert "#2 @petro (реакцій: 1; відповідей: 3): новина" in llm_input
        assert "#50 @olena (реакцій: 4): [фото] кіт" in llm_input
        assert result is not None
        assert "[[" not in result
        # The block goes right under the header, before the intro.
        assert result.index("РЕКАП") < result.index("Ключові моменти") < result.index("Вступ")
        assert "Найбільше реакцій: 4" in result
        assert "Найбільше відповідей: 3" in result
        assert "Найсмішніше\n<blockquote>@olena: жарт &lt;3 <a href=" in result
        assert "@petro (повідомлень: 12)" in result
        # Media is not in the text rows but still gets its link.
        assert "https://t.me/c/1234567890/50" in result

    @pytest.mark.parametrize(
        ("chat_id", "username", "expected"),
        [
            (-1001234567890, "somegroup", 'Цитата <a href="https://t.me/somegroup/1">[1]</a>'),
            (-1001234567890, None, 'Цитата <a href="https://t.me/c/1234567890/1">[1]</a>'),
            (-123456789, None, "Цитата"),
        ],
        ids=["public", "private-supergroup", "basic-group"],
    )
    async def test_quotes_link_to_own_chat(self, chat_id: int, username: str | None, expected: str) -> None:
        result, _ = await self._generate("Цитата [[msg:1]]", chat_id, username)
        assert result is not None
        assert result.endswith(f"\n\n{expected}")

    async def test_described_pictures_join_the_messages(self, engagement: AsyncMock) -> None:
        async def describe(moments: Engagement, chat_id: int, bot: object) -> list:
            text = "[фото: мем про каву]"
            moments.top_reacted = Moment(3, "@olena", text)
            return [(datetime(2026, 9, 26, 12, 2), 3, "olena", None, text)]

        engagement.return_value = Engagement(reactions={3: 4}, top_reacted=Moment(3, None, ""))
        with patch.object(recap, "describe_popular_images", new=AsyncMock(side_effect=describe)) as images:
            _, without_bot = await self._generate("Вступ")
            images.assert_not_awaited()
            result, llm_input = await self._generate("Вступ", bot=MagicMock())

        assert "мем" not in without_bot
        assert llm_input.endswith("[12:02] #3 @olena (реакцій: 4): [фото: мем про каву]")
        assert result is not None and "@olena: [фото: мем про каву]" in result

    async def test_recap_survives_engagement_failure(self, engagement: AsyncMock) -> None:
        engagement.side_effect = RuntimeError("db down")
        result, _ = await self._generate("Вступ\n\n[[funny:999]]")
        assert result is not None
        assert result.endswith("Вступ")

    async def test_llm_failure_raises(self) -> None:
        rows = [(datetime(2026, 9, 26, 12, 0), 1, "u", None, "hi")] * 25
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(side_effect=RuntimeError("boom"))
        mock_cm = MagicMock()
        mock_cm.ensure_chat = AsyncMock()
        with (
            patch.object(recap, "get_messages_for_recap", new=AsyncMock(return_value=rows)),
            patch.object(recap.Database, "get_chat_info", new=AsyncMock(return_value=None)),
            patch.object(recap, "config_manager", new=MagicMock(return_value=mock_cm)),
            patch.object(recap, "get_config", new=AsyncMock(return_value=GPTConfig())),
            patch.object(recap, "get_system_prompt", new=AsyncMock(return_value="prompt")),
            patch.object(recap, "client", new=mock_client),
        ):
            with pytest.raises(recap.RecapError):
                await recap.generate_recap(123, date(2026, 9, 26))


@pytest.mark.asyncio
class TestSendRecap:
    async def test_sends_html(self) -> None:
        bot = MagicMock()
        bot.send_message = AsyncMock()
        await recap.send_recap(bot, 1, "short text", pin=False)
        bot.send_message.assert_awaited_once()
        _, kwargs = bot.send_message.call_args
        assert kwargs.get("parse_mode") is not None

    async def test_falls_back_to_plain_text_on_bad_request(self) -> None:
        from telegram.error import BadRequest

        bot = MagicMock()
        bot.send_message = AsyncMock(side_effect=[BadRequest("bad html"), None])
        await recap.send_recap(bot, 1, "<b>broken", pin=False)
        assert bot.send_message.await_count == 2
        second_call_args = bot.send_message.call_args_list[1]
        assert "<b>" not in second_call_args.args[1]

    async def test_pins_first_sent_message_by_default(self) -> None:
        bot = MagicMock()
        sent_message = MagicMock(message_id=555)
        bot.send_message = AsyncMock(return_value=sent_message)
        with patch.object(recap, "_pin_recap_message", new=AsyncMock()) as mock_pin:
            await recap.send_recap(bot, 1, "short text")
        mock_pin.assert_awaited_once_with(bot, 1, sent_message)

    async def test_pin_false_skips_pinning(self) -> None:
        bot = MagicMock()
        bot.send_message = AsyncMock(return_value=MagicMock(message_id=555))
        with patch.object(recap, "_pin_recap_message", new=AsyncMock()) as mock_pin:
            await recap.send_recap(bot, 1, "short text", pin=False)
        mock_pin.assert_not_called()

    async def test_no_pin_when_every_chunk_failed_to_send(self) -> None:
        bot = MagicMock()
        bot.send_message = AsyncMock(side_effect=RuntimeError("network down"))
        with patch.object(recap, "_pin_recap_message", new=AsyncMock()) as mock_pin:
            delivered = await recap.send_recap(bot, 1, "short text")
        mock_pin.assert_not_called()
        assert delivered is False


@pytest.mark.asyncio
class TestPinRecapMessage:
    async def test_pins_message_silently_and_records_it(self) -> None:
        bot = MagicMock()
        bot.pin_chat_message = AsyncMock()
        message = MagicMock(message_id=42)
        with patch.object(recap.Database, "set_recap_pinned_message", new=AsyncMock()) as mock_set:
            await recap._pin_recap_message(bot, 1, message)

        bot.pin_chat_message.assert_awaited_once_with(1, 42, disable_notification=True)
        mock_set.assert_awaited_once_with(1, 42)

    async def test_leaves_earlier_recap_pins_in_place(self) -> None:
        # Pinning a new recap must never unpin an earlier one — pins are meant
        # to accumulate into a browsable history in the chat.
        bot = MagicMock()
        bot.pin_chat_message = AsyncMock()
        bot.unpin_chat_message = AsyncMock()
        message = MagicMock(message_id=99)
        with patch.object(recap.Database, "set_recap_pinned_message", new=AsyncMock()):
            await recap._pin_recap_message(bot, 1, message)

        bot.unpin_chat_message.assert_not_called()

    async def test_pin_failure_is_swallowed(self) -> None:
        bot = MagicMock()
        bot.pin_chat_message = AsyncMock(side_effect=RuntimeError("bot lacks rights"))
        message = MagicMock(message_id=42)
        with patch.object(recap.Database, "set_recap_pinned_message", new=AsyncMock()):
            await recap._pin_recap_message(bot, 1, message)  # must not raise


@pytest.mark.asyncio
class TestRecapTick:
    async def test_skips_chat_already_sent_today(self) -> None:
        today = date(2026, 9, 27)
        rows = [{"chat_id": 1, "send_time": "09:00", "last_sent_date": today}]
        context = MagicMock()
        context.bot = MagicMock()

        with (
            patch.object(recap.Database, "get_enabled_recap_chats", new=AsyncMock(return_value=rows)),
            patch.object(recap, "datetime") as mock_dt,
            patch.object(recap, "generate_recap", new=AsyncMock()) as mock_generate,
            patch.object(recap.Database, "mark_recap_sent", new=AsyncMock()) as mock_mark,
        ):
            mock_dt.now.return_value = datetime(2026, 9, 27, 10, 0)
            await recap.recap_tick(context)

        mock_generate.assert_not_called()
        mock_mark.assert_not_called()

    async def test_skips_chat_before_send_time(self) -> None:
        rows = [{"chat_id": 1, "send_time": "09:30", "last_sent_date": None}]
        context = MagicMock()
        context.bot = MagicMock()

        with (
            patch.object(recap.Database, "get_enabled_recap_chats", new=AsyncMock(return_value=rows)),
            patch.object(recap, "datetime") as mock_dt,
            patch.object(recap, "generate_recap", new=AsyncMock()) as mock_generate,
        ):
            mock_dt.now.return_value = datetime(2026, 9, 27, 9, 0)
            await recap.recap_tick(context)

        mock_generate.assert_not_called()

    async def test_sends_due_chat_and_marks_sent_first(self) -> None:
        rows = [{"chat_id": 1, "send_time": "09:00", "last_sent_date": None}]
        context = MagicMock()
        context.bot = MagicMock(get_chat=AsyncMock(return_value=MagicMock(username="somegroup")))
        call_order = []

        async def fake_mark(chat_id: int, sent_date: date) -> bool:
            call_order.append("mark")
            return True

        async def fake_generate(
            chat_id: int, target_date: date, chat_username: str | None = None, bot: object = None
        ) -> str:
            call_order.append("generate")
            assert chat_username == "somegroup"
            return "the recap"

        with (
            patch.object(recap.Database, "get_enabled_recap_chats", new=AsyncMock(return_value=rows)),
            patch.object(recap, "datetime") as mock_dt,
            patch.object(recap.Database, "mark_recap_sent", new=fake_mark),
            patch.object(recap, "generate_recap", new=fake_generate),
            patch.object(recap, "send_recap", new=AsyncMock()) as mock_send,
        ):
            mock_dt.now.return_value = datetime(2026, 9, 27, 9, 30)
            await recap.recap_tick(context)

        assert call_order == ["mark", "generate"]
        mock_send.assert_awaited_once_with(context.bot, 1, "the recap")

    async def test_skips_when_claim_lost_to_another_process(self) -> None:
        # mark_recap_sent returning False means another process/tick already
        # claimed today for this chat (the WHERE clause matched no row).
        rows = [{"chat_id": 1, "send_time": "09:00", "last_sent_date": None}]
        context = MagicMock()
        context.bot = MagicMock()

        with (
            patch.object(recap.Database, "get_enabled_recap_chats", new=AsyncMock(return_value=rows)),
            patch.object(recap, "datetime") as mock_dt,
            patch.object(recap.Database, "mark_recap_sent", new=AsyncMock(return_value=False)),
            patch.object(recap, "generate_recap", new=AsyncMock()) as mock_generate,
            patch.object(recap, "send_recap", new=AsyncMock()) as mock_send,
        ):
            mock_dt.now.return_value = datetime(2026, 9, 27, 9, 30)
            await recap.recap_tick(context)

        mock_generate.assert_not_called()
        mock_send.assert_not_called()


@pytest.mark.asyncio
class TestRecapRetry:
    ROW = {"chat_id": 1, "send_time": "09:00", "last_sent_date": None}

    @pytest.fixture(autouse=True)
    def clear_retries(self):  # type: ignore[no-untyped-def]
        recap._pending_retries.clear()
        yield
        recap._pending_retries.clear()

    async def _tick(self, now: datetime, generate: AsyncMock, send: AsyncMock, release: AsyncMock) -> None:
        context = MagicMock()
        with (
            patch.object(recap.Database, "get_enabled_recap_chats", new=AsyncMock(return_value=[self.ROW])),
            patch.object(recap, "datetime") as mock_dt,
            patch.object(recap.Database, "mark_recap_sent", new=AsyncMock(return_value=True)),
            patch.object(recap.Database, "release_recap_claim", new=release),
            patch.object(recap, "generate_recap", new=generate),
            patch.object(recap, "send_recap", new=send),
        ):
            mock_dt.now.return_value = now
            await recap.recap_tick(context)

    async def test_failure_releases_claim_and_waits_before_retrying(self) -> None:
        generate = AsyncMock(side_effect=recap.RecapError("boom"))
        release = AsyncMock()

        await self._tick(datetime(2026, 9, 27, 9, 30), generate, AsyncMock(), release)
        release.assert_awaited_once_with(1, date(2026, 9, 27))

        await self._tick(datetime(2026, 9, 27, 9, 31), generate, AsyncMock(), release)
        assert generate.await_count == 1

        await self._tick(datetime(2026, 9, 27, 9, 45), generate, AsyncMock(), release)
        assert generate.await_count == 2

    async def test_gives_up_after_max_attempts(self) -> None:
        generate = AsyncMock(side_effect=recap.RecapError("boom"))
        release = AsyncMock()

        for minute in (0, 15, 30):
            await self._tick(datetime(2026, 9, 27, 10, minute), generate, AsyncMock(), release)

        # The final failure keeps the claim; in production that stops the ticks.
        assert release.await_count == recap.RECAP_MAX_ATTEMPTS - 1

    async def test_quiet_day_keeps_claim(self) -> None:
        release = AsyncMock()
        await self._tick(datetime(2026, 9, 27, 9, 30), AsyncMock(return_value=None), AsyncMock(), release)
        release.assert_not_called()

    async def test_undelivered_recap_is_retried(self) -> None:
        release = AsyncMock()
        await self._tick(
            datetime(2026, 9, 27, 9, 30), AsyncMock(return_value="text"), AsyncMock(return_value=False), release
        )
        release.assert_awaited_once()

    async def test_success_clears_retry_state(self) -> None:
        release = AsyncMock()
        await self._tick(
            datetime(2026, 9, 27, 9, 30), AsyncMock(side_effect=recap.RecapError("boom")), AsyncMock(), release
        )
        await self._tick(
            datetime(2026, 9, 27, 9, 45), AsyncMock(return_value="text"), AsyncMock(return_value=True), release
        )
        assert recap._pending_retries == {}
