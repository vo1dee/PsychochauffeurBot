"""Tests for the interactive /weather card and its buttons."""

import random
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram.error import BadRequest

import modules.weather as weather_module
from modules.weather import (
    VIEW_CLOTHES,
    VIEW_FORECAST,
    VIEW_MAIN,
    VIEW_MIGRAINE,
    AirQualityData,
    HeadacheRiskAssessment,
    PressureTrend,
    WeatherCommand,
    WeatherCommandHandler,
    WeatherData,
    build_keyboard,
    build_weather_callback,
    format_clothes_view,
    format_forecast_view,
    format_main_view,
    format_migraine_view,
    handle_weather_callback,
    outfit_emojis,
    parse_weather_callback,
    pick_vibe,
    temperature_meter,
)


def make_weather(**overrides: Any) -> WeatherData:
    values: dict[str, Any] = dict(
        city_name="Київ",
        country_code="UA",
        weather_id=801,
        description="хмарно",
        temperature=3.4,
        feels_like=-1.2,
        humidity=80,
        pressure=1012,
        lat=50.4501,
        lon=30.5234,
        timezone_offset=7200,
        local_time=1700000000,
        wind_speed=5.0,
    )
    values.update(overrides)
    return WeatherData(**values)


@pytest.fixture(autouse=True)
def fixed_emoji():
    weather_module._shared_weather_api = None
    weather_module._active_handler = None
    with patch("modules.weather.get_weather_emoji", AsyncMock(return_value="☁️")):
        yield
    weather_module._shared_weather_api = None
    weather_module._active_handler = None


def button_texts(markup: Any) -> list[str]:
    return [b.text for row in markup.inline_keyboard for b in row]


# --- callback data & keyboard -------------------------------------------------


def test_callback_roundtrip_and_size() -> None:
    data = build_weather_callback(VIEW_MIGRAINE, -33.86882, 151.20929)
    assert data == "wx:m:-33.8688:151.2093"
    assert len(data.encode()) <= 64
    assert parse_weather_callback(data) == ("m", -33.8688, 151.2093)


@pytest.mark.parametrize(
    "data",
    [
        "wx:h:2:-9:3:n",  # the removed private-popup button
        "wx:x:50.0:30.0",  # unknown view
        "wx:c:abc:30.0",
        "wx:c:95.0:30.0",  # latitude out of range
        "cfg:c:50.0:30.0",
        "",
    ],
)
def test_parse_rejects_bad_data(data: str) -> None:
    assert parse_weather_callback(data) is None


def test_main_keyboard_has_sections_and_refresh() -> None:
    texts = button_texts(build_keyboard(VIEW_MAIN, 50.45, 30.52))
    assert texts == ["👕 Що вдягнути", "🧠 Мігрень", "📅 24 години", "🔄 Оновити"]
    assert not any("лише ви" in t for t in texts)


def test_section_keyboard_has_other_sections_and_back() -> None:
    markup = build_keyboard(VIEW_CLOTHES, 50.45, 30.52)
    assert button_texts(markup) == ["🧠 Мігрень", "📅 24 години", "⬅️ Назад"]
    back = markup.inline_keyboard[-1][0]
    assert parse_weather_callback(back.callback_data) == (VIEW_MAIN, 50.45, 30.52)


# --- views ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_main_view_escapes_and_shows_conditions() -> None:
    text = await format_main_view(make_weather(city_name="<Київ>", wind_gust=11.0), random.Random(1))
    assert "<b>&lt;Київ&gt;</b>" in text
    assert "<b>3°C</b> · Хмарно" in text
    assert "Відчувається як -1°C" in text
    assert "Дубак-метр" in text
    assert "пориви до 11" in text
    assert text.rstrip().endswith("</i>")  # the vibe line


@pytest.mark.asyncio
async def test_main_view_imperial_units_and_sun_times() -> None:
    weather = make_weather(units="imperial", sunrise=1699939000, sunset=1699973000)
    text = await format_main_view(weather)
    assert "<b>38°F</b>" in text
    assert "🌅" in text and "🌇" in text


@pytest.mark.parametrize(
    "feels_like, expected",
    [
        (15, None),
        (5, "🥶 Дубак-метр: ❄️▫️▫️▫️▫️"),
        (-20, "🥶 Дубак-метр: ❄️❄️❄️❄️❄️"),
        (29, "🥵 Спеко-метр: 🔥🔥▫️▫️▫️"),
    ],
)
def test_temperature_meter(feels_like: float, expected: Any) -> None:
    assert temperature_meter(feels_like) == expected


def test_outfit_emojis() -> None:
    assert "☂️" in outfit_emojis(make_weather(weather_id=500, feels_like=8))
    assert outfit_emojis(make_weather(feels_like=-15)).startswith("🧥 🧣 🧤")
    assert "🩳" in outfit_emojis(make_weather(weather_id=800, feels_like=30))


def test_vibe_follows_conditions() -> None:
    assert pick_vibe(make_weather(weather_id=211)) in weather_module._VIBES["thunder"]
    night = make_weather(weather_id=800, feels_like=10, local_time=200, sunrise=100, sunset=150)
    assert pick_vibe(night) in weather_module._VIBES["clear_night"]
    assert pick_vibe(make_weather(feels_like=-14)) in weather_module._VIBES["freezing"]


def test_country_vibes_join_the_rotation() -> None:
    dutch = make_weather(country_code="NL", feels_like=8)
    van_gogh = weather_module._COUNTRY_VIBES["NL"]["clouds"][0]
    picks = {pick_vibe(dutch, random.Random(seed)) for seed in range(50)}
    assert van_gogh in picks
    assert picks <= set(weather_module._VIBES["clouds"]) | {van_gogh}
    kyiv = make_weather(feels_like=8)
    assert all(pick_vibe(kyiv, random.Random(seed)) != van_gogh for seed in range(50))


def test_clothes_view_states() -> None:
    weather = make_weather()
    assert "Стиліст думає" in format_clothes_view(weather, None)
    assert "Куртка &amp; шарф" in format_clothes_view(weather, "Куртка & шарф")
    assert "лікарняному" in format_clothes_view(weather, "")


def test_migraine_view_breakdown() -> None:
    headache = HeadacheRiskAssessment(
        risk_level="Високий",
        risk_score=4,
        pressure_trend=PressureTrend(current_hpa=1010, forecast_hpa=995, delta_hpa=-15.4),
        air_quality=AirQualityData(aqi=3, pm2_5=20, no2=10, o3=50),
        k_index=7,
        explanation="Тиск < норми & бурі",
    )
    text = format_migraine_view(make_weather(), headache)
    assert "🔴 <b>Високий</b> — 4/6" in text
    assert "▰▰▰▰▱▱" in text
    assert "↓ 15 гПа за 3 год <b>+2</b>" in text
    assert "Помірна (AQI 3/5) <b>+1</b>" in text
    assert "K=7 <b>+2</b>" in text
    assert "<blockquote expandable>Тиск &lt; норми &amp; бурі</blockquote>" in text

    # Just under a threshold earns no points, like the score itself
    headache.pressure_trend = PressureTrend(current_hpa=1010, forecast_hpa=1002, delta_hpa=-7.6)
    assert "↓ 7 гПа за 3 год\n" in format_migraine_view(make_weather(), headache)

    assert "⏳" in format_migraine_view(make_weather(), None)


def forecast_payload() -> dict[str, Any]:
    return {
        "city": {"timezone": 7200},
        "list": [
            {
                "dt": 1700000000 + i * 10800,
                "main": {"temp": float(i)},
                "weather": [{"id": 500 if i == 2 else 801}],
                "pop": 0.7 if i == 2 else 0.0,
                "sys": {"pod": "d"},
            }
            for i in range(10)
        ],
    }


@pytest.mark.asyncio
async def test_forecast_view() -> None:
    text = await format_forecast_view(make_weather(), forecast_payload())
    assert text.count("<code>") == 8
    assert "☔ 70%" in text
    assert "🔻 0°C · 🔺 7°C" in text
    assert "Парасольку" in text
    assert "недоступний" in await format_forecast_view(make_weather(), None)


# --- handler -----------------------------------------------------------------------


def make_handler() -> WeatherCommandHandler:
    handler = WeatherCommandHandler()
    handler.config_manager = MagicMock(get_config=AsyncMock(return_value={}))
    handler.weather_api.fetch_weather = AsyncMock(return_value=make_weather())  # type: ignore
    return handler


def make_callback_update(data: str, message_id: int = 789) -> MagicMock:
    update = MagicMock()
    update.effective_chat.id = 456
    update.effective_chat.type = "supergroup"
    query = update.callback_query
    query.data = data
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.edit_message_reply_markup = AsyncMock()
    query.message.chat.id = 456
    query.message.message_id = message_id
    return update


@pytest.mark.asyncio
@patch("modules.weather.save_user_location", new_callable=AsyncMock)
async def test_command_sends_card_with_buttons(mock_save: AsyncMock) -> None:
    handler = make_handler()
    update = MagicMock()
    update.effective_user.id = 123
    update.effective_chat.id = 456
    update.message.reply_text = AsyncMock(return_value=MagicMock(chat_id=456, message_id=789))
    context = MagicMock(args=["Київ"])

    await handler(update, context)

    update.message.reply_text.assert_awaited_once()
    args, kwargs = update.message.reply_text.call_args
    assert "<b>Київ</b>" in args[0]
    assert kwargs["parse_mode"] == "HTML"
    assert button_texts(kwargs["reply_markup"])[0] == "👕 Що вдягнути"
    assert handler._cards[(456, 789)] == "Київ"
    mock_save.assert_awaited_once_with(123, "Київ", 456)


@pytest.mark.asyncio
async def test_clothes_button_loads_then_shows_cached_advice() -> None:
    handler = make_handler()
    handler._remember_card((456, 789), "Київ")
    advice = AsyncMock(return_value=WeatherCommand(3, -1, "хмарно", "Шапку не забудь"))
    context = MagicMock()

    with patch.object(WeatherData, "get_clothing_advice", advice):
        update = make_callback_update(build_weather_callback(VIEW_CLOTHES, 50.4501, 30.5234))
        await handle_weather_callback(update, context)

        query = update.callback_query
        query.answer.assert_awaited_once_with("👕 Підбираю образ…")
        loading, final = query.edit_message_text.call_args_list
        assert "Стиліст думає" in loading.args[0] and loading.kwargs["reply_markup"] is None
        assert "Шапку не забудь" in final.args[0]
        assert button_texts(final.kwargs["reply_markup"])[-1] == "⬅️ Назад"
        handler.weather_api.fetch_weather.assert_awaited_with("Київ")

        # Second tap: straight to the cached advice, no loading screen, no new GPT call
        update2 = make_callback_update(build_weather_callback(VIEW_CLOTHES, 50.4501, 30.5234))
        await handle_weather_callback(update2, context)
        update2.callback_query.answer.assert_awaited_once_with(None)
        update2.callback_query.edit_message_text.assert_awaited_once()
        advice.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_advice_is_retried_on_next_tap() -> None:
    handler = make_handler()
    advice = AsyncMock(return_value=WeatherCommand(3, -1, "хмарно", ""))
    with patch.object(WeatherData, "get_clothing_advice", advice):
        for _ in range(2):
            await handle_weather_callback(
                make_callback_update(build_weather_callback(VIEW_CLOTHES, 50.4501, 30.5234)), MagicMock()
            )
    assert advice.await_count == 2
    assert handler is weather_module.get_weather_handler()


@pytest.mark.asyncio
async def test_migraine_button_shows_score() -> None:
    make_handler()
    risk = AsyncMock(
        return_value=HeadacheRiskAssessment(
            risk_level="Середній",
            risk_score=2,
            pressure_trend=None,
            air_quality=None,
            k_index=None,
            explanation="Пий воду",
        )
    )
    with patch.object(WeatherData, "get_headache_risk", risk):
        update = make_callback_update(build_weather_callback(VIEW_MIGRAINE, 50.4501, 30.5234))
        await handle_weather_callback(update, MagicMock())
    final = update.callback_query.edit_message_text.call_args_list[-1]
    assert "🟡 <b>Середній</b> — 2/6" in final.args[0]
    assert "Пий воду" in final.args[0]


@pytest.mark.asyncio
async def test_button_after_restart_uses_coordinates() -> None:
    handler = make_handler()
    handler.weather_api.fetch_forecast = AsyncMock(return_value=forecast_payload())  # type: ignore
    update = make_callback_update(build_weather_callback(VIEW_FORECAST, 50.4501, 30.5234), message_id=1)
    await handle_weather_callback(update, MagicMock())
    handler.weather_api.fetch_weather.assert_awaited_once_with("50.4501,30.5234")
    handler.weather_api.fetch_forecast.assert_awaited_once_with("50.4501,30.5234")
    assert "Найближчі 24 години" in update.callback_query.edit_message_text.call_args.args[0]


@pytest.mark.asyncio
async def test_refresh_respects_min_age_and_ignores_not_modified() -> None:
    handler = make_handler()
    handler.weather_api.invalidate = MagicMock(return_value=False)  # type: ignore
    update = make_callback_update(build_weather_callback("r", 50.4501, 30.5234))
    update.callback_query.edit_message_text.side_effect = BadRequest("Message is not modified")
    await handle_weather_callback(update, MagicMock())
    update.callback_query.answer.assert_awaited_once_with("Дані й так свіжі ✨")
    handler.weather_api.invalidate.assert_called_once()


@pytest.mark.asyncio
async def test_weather_unavailable_answers_with_toast() -> None:
    handler = make_handler()
    handler.weather_api.fetch_weather = AsyncMock(return_value=None)  # type: ignore
    update = make_callback_update(build_weather_callback(VIEW_MAIN, 50.4501, 30.5234))
    await handle_weather_callback(update, MagicMock())
    update.callback_query.answer.assert_awaited_once()
    assert "Не вдалося" in update.callback_query.answer.call_args.args[0]
    update.callback_query.edit_message_text.assert_not_called()


def test_invalidate_keeps_fresh_cache() -> None:
    api = make_handler().weather_api
    api.cache["Київ"] = (make_weather(), weather_module.time.time())
    assert api.invalidate("Київ", min_age=60) is False
    assert "Київ" in api.cache
    assert api.invalidate("Київ") is True
    assert "Київ" not in api.cache
