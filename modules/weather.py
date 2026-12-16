"""Weather module: the interactive /weather card.

/weather sends a card with the current conditions and buttons. The buttons
switch the same message between views that everyone in the chat sees:

- 👕 what to wear (outfit emojis + AI advice)
- 🧠 migraine risk (score breakdown + AI explanation)
- 📅 the next 24 hours
- 🔄 refresh, ⬅️ back to the card
"""

import asyncio
import html
import random
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Optional, TypeVar

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import CallbackContext

from config_v2.manager import get_config
from config_v2.schema import WeatherConfig
from modules.const import Config, Weather
from modules.gpt import gpt_response
from modules.logger import error_logger, general_logger
from modules.user_locations import get_last_used_city, save_user_location
from modules.utils import (
    country_code_to_emoji,
    get_city_translation,
    get_weather_emoji,
)

# Cache expiration time in seconds (10 minutes)
CACHE_EXPIRATION = 600
# 🔄 refetches only when the cached data is at least this old (OWM updates ~every 10 min)
REFRESH_MIN_AGE = 60

_AQI_LABELS = {1: "Добра", 2: "Прийнятна", 3: "Помірна", 4: "Погана", 5: "Дуже погана"}
_RISK_EMOJIS = {"Низький": "🟢", "Середній": "🟡", "Високий": "🔴"}
_RISK_TAGLINES = {
    "Низький": "Голова сьогодні у відпустці 🏖",
    "Середній": "Метеочутливим — пляшку води й знеболювальне під рукою 💊",
    "Високий": "Метеочутливим — режим енергозбереження 🔋",
}
_MAX_RISK_SCORE = 6

# Button callback data: wx:<view>:<lat>:<lon>. The coordinates make buttons
# work even after a restart, when the remembered city query is gone.
WEATHER_CALLBACK_PREFIX = "wx:"
VIEW_MAIN, VIEW_CLOTHES, VIEW_MIGRAINE, VIEW_FORECAST, VIEW_REFRESH = "w", "c", "m", "f", "r"
_VIEWS = {VIEW_MAIN, VIEW_CLOTHES, VIEW_MIGRAINE, VIEW_FORECAST, VIEW_REFRESH}
_FORECAST_STEPS = 8  # 8 × 3 h = the next 24 hours

# Fun one-liners under the card, by condition
_VIBES: dict[str, list[str]] = {
    "thunder": [
        "Зевс сьогодні в ударі — тримайся подалі від високих дерев ⚡",
        "Небо влаштувало рок-концерт. Квитки безкоштовні, але краще слухати з дому",
        "Ідеальна погода, щоб драматично дивитись у вікно",
    ],
    "drizzle": [
        "Мряка: ніби й не дощ, а зачіска все одно зіпсована",
        "Небо плаче, але так, по-тихому",
    ],
    "rain": [
        "Парасолька сьогодні — твій найкращий друг ☂️",
        "Калюжі відкрили сезон. Кеди — у відпустку",
        "Ідеальний день для чаю, пледу і серіалу",
    ],
    "snow": [
        "Зима прийшла — час діставати шапку, яку мама радила ❄️",
        "Сніжок! Ліпимо снігову бабу чи скаржимось на дороги?",
        "Пухнастий сніг: красиво, поки не треба чистити машину",
    ],
    "fog": [
        "Туман як у фільмі жахів. Не йди на дивні звуки 👻",
        "Видимість — як планів на життя: метрів на п'ять уперед",
    ],
    "clear_day": [
        "Сонце на місці, настрій теж ☀️",
        "Чисте небо — жодних виправдань сидіти вдома",
        "Ідеально для прогулянки. Або для того, щоб дивитись на неї з балкона",
    ],
    "clear_night": [
        "Ясна ніч — зорі на місці, можна загадувати бажання ✨",
        "Місяць світить, мрії наснюються 🌙",
    ],
    "clouds": [
        "Хмари вирішили, що сонцю сьогодні вихідний",
        "Небо в режимі «сірий понеділок» ☁️",
        "Не холодно, не жарко — просто хмарно і трохи філософськи",
    ],
    "freezing": [
        "Дубак такий, що навіть пінгвіни вдягли б шарф 🐧",
        "Мороз кусає за ніс — будь обережний, він не жартує",
    ],
    "hot": [
        "Спека: асфальт плавиться, ти теж. Пий воду 💧",
        "Сонце вирішило засмажити всіх до золотистої скоринки 🔥",
    ],
    "windy": [
        "Вітер такий, що можна летіти без квитка 🪁",
        "Тримай шапку — вона мріє про свободу",
    ],
}

# Extra one-liners mixed into the pool for a country (ISO code → condition → lines)
_COUNTRY_VIBES: dict[str, dict[str, list[str]]] = {
    "NL": {
        key: ["Небо в режимі «не дарма Ван Гогу тут було хуйово» 🌻"]
        for key in ("clouds", "drizzle", "rain", "fog")
    },
}


@dataclass
class WeatherCommand:
    """Weather command response data structure"""

    temperature: float
    feels_like: float
    description: str
    clothing_advice: str


@dataclass
class PressureTrend:
    """Pressure trend over ~3 hours."""

    current_hpa: int
    forecast_hpa: int
    delta_hpa: float  # positive = rising, negative = falling


@dataclass
class AirQualityData:
    """Air quality data relevant to headache risk."""

    aqi: int  # 1–5 scale
    pm2_5: float
    no2: float
    o3: float


@dataclass
class HeadacheRiskAssessment:
    """Combined headache/migraine risk from weather, air quality, and geomagnetic data."""

    risk_level: str  # Низький / Середній / Високий
    risk_score: int
    pressure_trend: PressureTrend | None
    air_quality: AirQualityData | None
    k_index: int | None
    explanation: str


def format_temp(celsius: float, units: str = "metric") -> str:
    """Format a °C value in the chat's display units."""
    if units == "imperial":
        return f"{round(celsius * 9 / 5 + 32)}°F"
    return f"{round(celsius)}°C"


def _local_dt(unix_ts: int, offset_seconds: int) -> datetime:
    """Naive datetime in the location's local time."""
    return datetime.fromtimestamp(unix_ts, UTC).replace(tzinfo=None) + timedelta(seconds=offset_seconds)


@dataclass
class WeatherData:
    """Structure for holding weather information."""

    city_name: str
    country_code: str
    weather_id: int
    description: str
    temperature: float
    feels_like: float
    humidity: int
    pressure: int  # hPa
    lat: float
    lon: float
    timezone_offset: int  # seconds from UTC
    local_time: int  # unix timestamp (UTC)
    # Display preference only: internal values stay metric (°C) so emoji
    # thresholds, GPT prompts and risk scores keep working; conversion to °F
    # happens at formatting time.
    units: str = "metric"
    wind_speed: float = 0.0  # m/s
    wind_gust: float | None = None  # m/s
    rain_1h: float = 0.0  # mm over the last hour
    snow_1h: float = 0.0  # mm over the last hour
    sunrise: int = 0  # unix timestamp (UTC), 0 if unknown
    sunset: int = 0  # unix timestamp (UTC), 0 if unknown

    def _display_temp(self, celsius: float) -> str:
        return format_temp(celsius, self.units)

    @property
    def is_night(self) -> bool:
        if not self.sunrise or not self.sunset:
            return False
        return not (self.sunrise <= self.local_time < self.sunset)

    async def get_clothing_advice(
        self, update: Update | None = None, context: CallbackContext[Any, Any, Any, Any] | None = None
    ) -> WeatherCommand:
        local_time_str = _local_dt(self.local_time, self.timezone_offset).strftime("%H:%M %d.%m.%Y")
        precipitation = []
        if self.rain_1h:
            precipitation.append(f"дощ {self.rain_1h} мм/год")
        if self.snow_1h:
            precipitation.append(f"сніг {self.snow_1h} мм/год")
        prompt = f"""Порадь, що вдягнути при такій погоді в місті {self.city_name}, {self.country_code} о {local_time_str}.
        2-3 речення: практично, але з легким гумором, як порада від дотепного друга.
        Температура: {round(self.temperature)}°C
        Відчувається як: {round(self.feels_like)}°C
        Вологість: {self.humidity}%
        Вітер: {self.wind_speed} м/с{f", пориви {self.wind_gust} м/с" if self.wind_gust else ""}
        Опади: {", ".join(precipitation) or "немає"}
        Погода: {self.description}
        """
        advice: str = ""
        if update is not None and context is not None:
            try:
                advice_result = await gpt_response(
                    update, context, response_type="weather", message_text_override=prompt, return_text=True
                )
                advice = advice_result if isinstance(advice_result, str) else ""
                general_logger.info(f"Clothing advice: {advice}")
            except httpx.HTTPStatusError as e:
                error_logger.error(f"HTTP status error getting clothing advice: {e}")
            except httpx.RequestError as e:
                error_logger.error(f"Request error getting clothing advice: {e}")
            except Exception as e:
                error_logger.error(f"Unexpected error getting clothing advice: {e}")
        return WeatherCommand(
            temperature=self.temperature,
            feels_like=self.feels_like,
            description=self.description,
            clothing_advice=advice or "",
        )

    async def get_headache_risk(
        self,
        weather_api: "WeatherAPI",
        geo_api: Any,
        update: Update | None = None,
        context: CallbackContext[Any, Any, Any, Any] | None = None,
    ) -> HeadacheRiskAssessment:
        """Fetch pressure trend, air quality, and geomagnetic data in parallel, then compute headache risk."""
        results = await asyncio.gather(
            weather_api.fetch_pressure_trend(self.lat, self.lon, self.pressure),
            weather_api.fetch_air_quality(self.lat, self.lon),
            geo_api.fetch_geomagnetic_data(),
            return_exceptions=True,
        )

        pressure_trend: PressureTrend | None = results[0] if isinstance(results[0], PressureTrend) else None
        air_quality: AirQualityData | None = results[1] if isinstance(results[1], AirQualityData) else None
        geo_data = results[2] if not isinstance(results[2], BaseException) else None

        if isinstance(results[0], BaseException):
            error_logger.error(f"Pressure trend fetch failed: {results[0]}")
        if isinstance(results[1], BaseException):
            error_logger.error(f"Air quality fetch failed: {results[1]}")
        if isinstance(results[2], BaseException):
            error_logger.error(f"Geomagnetic fetch failed: {results[2]}")

        k_index: int | None = geo_data.current_value if geo_data else None
        delta = pressure_trend.delta_hpa if pressure_trend else 0.0
        aqi = air_quality.aqi if air_quality else 1

        score = _compute_headache_risk_score(delta, aqi, k_index)
        risk_level = _risk_level_from_score(score)

        explanation = await _get_headache_explanation(
            city=self.city_name,
            pressure_trend=pressure_trend,
            air_quality=air_quality,
            k_index=k_index,
            risk_level=risk_level,
            update=update,
            context=context,
        )

        return HeadacheRiskAssessment(
            risk_level=risk_level,
            risk_score=score,
            pressure_trend=pressure_trend,
            air_quality=air_quality,
            k_index=k_index,
            explanation=explanation,
        )


def _compute_headache_risk_score(pressure_delta: float, aqi: int, k_index: int | None) -> int:
    score = 0
    abs_delta = abs(pressure_delta)
    if abs_delta >= 15:
        score += 2
    elif abs_delta >= 8:
        score += 1
    if aqi >= 4:
        score += 2
    elif aqi >= 3:
        score += 1
    if k_index is not None:
        if k_index >= 6:
            score += 2
        elif k_index >= 4:
            score += 1
    return score


def _risk_level_from_score(score: int) -> str:
    if score <= 1:
        return "Низький"
    elif score <= 3:
        return "Середній"
    return "Високий"


async def _get_headache_explanation(
    city: str,
    pressure_trend: PressureTrend | None,
    air_quality: AirQualityData | None,
    k_index: int | None,
    risk_level: str,
    update: Update | None,
    context: CallbackContext[Any, Any, Any, Any] | None,
) -> str:
    if update is None or context is None:
        return ""

    parts = []
    if pressure_trend:
        direction = "знижується" if pressure_trend.delta_hpa < 0 else "підвищується"
        parts.append(
            f"Атмосферний тиск {direction} на {abs(pressure_trend.delta_hpa):.0f} гПа за 3 год ({pressure_trend.current_hpa} → {pressure_trend.forecast_hpa} гПа)"
        )
    if air_quality:
        aqi_label = _AQI_LABELS.get(air_quality.aqi, "невідома")
        parts.append(
            f"Якість повітря: {aqi_label} (AQI {air_quality.aqi}/5), PM2.5={air_quality.pm2_5:.0f} мкг/м³, NO2={air_quality.no2:.0f} мкг/м³, O3={air_quality.o3:.0f} мкг/м³"
        )
    if k_index is not None:
        parts.append(f"Геомагнітна активність: K-індекс {k_index}")

    data_summary = "\n".join(parts) if parts else "Дані відсутні"
    prompt = (
        f"Місто: {city}\n"
        f"Рівень ризику мігрені/головного болю: {risk_level}\n"
        f"Дані:\n{data_summary}\n\n"
        f"Дай коротке пояснення (2-3 речення), які фактори найбільше впливають на ризик та кому варто бути обережним."
    )

    try:
        result = await gpt_response(
            update, context, response_type="headache_risk", message_text_override=prompt, return_text=True
        )
        return result if isinstance(result, str) else ""
    except Exception as e:
        error_logger.error(f"Error getting headache explanation: {e}")
        return ""


# --- Card rendering ---------------------------------------------------------


def _condition(weather_id: int) -> str:
    """OpenWeatherMap condition code → coarse category."""
    if 200 <= weather_id < 300:
        return "thunder"
    if 300 <= weather_id < 400:
        return "drizzle"
    if 500 <= weather_id < 600:
        return "rain"
    if 600 <= weather_id < 700:
        return "snow"
    if 700 <= weather_id < 800:
        return "fog"
    if weather_id == 800:
        return "clear"
    return "clouds"


def pick_vibe(weather: WeatherData, rng: random.Random | None = None) -> str:
    """A fun one-liner for the conditions; extremes beat the sky."""
    rng = rng or random.Random()
    condition = _condition(weather.weather_id)
    if condition in ("thunder", "snow"):
        key = condition
    elif weather.feels_like <= -10:
        key = "freezing"
    elif weather.feels_like >= 30:
        key = "hot"
    elif max(weather.wind_speed, weather.wind_gust or 0) >= 12:
        key = "windy"
    elif condition == "clear":
        key = "clear_night" if weather.is_night else "clear_day"
    else:
        key = condition
    extra = _COUNTRY_VIBES.get(weather.country_code.upper(), {}).get(key, [])
    return rng.choice(_VIBES[key] + extra)


def outfit_emojis(weather: WeatherData) -> str:
    """Quick outfit as emojis, by feels-like temperature and conditions."""
    t = weather.feels_like
    if t <= -10:
        items = ["🧥", "🧣", "🧤", "🧢", "🥾"]
    elif t <= 0:
        items = ["🧥", "🧣", "🧤", "🥾"]
    elif t <= 10:
        items = ["🧥", "👖", "👟"]
    elif t <= 18:
        items = ["👔", "👖", "👟"]
    elif t <= 25:
        items = ["👕", "👖", "👟"]
    else:
        items = ["👕", "🩳", "🩴"]
    condition = _condition(weather.weather_id)
    if condition in ("rain", "drizzle", "thunder"):
        items.append("☂️")
    if condition == "clear" and not weather.is_night and t >= 15:
        items.append("🕶")
    if t >= 25:
        items.append("🧴")
    return " ".join(items)


def _meter(level: int, filled: str, total: int = 5, empty: str = "▫️") -> str:
    return filled * level + empty * (total - level)


def temperature_meter(feels_like: float) -> str | None:
    """Дубак-метр for the cold, спеко-метр for the heat, None in between."""
    if feels_like <= 5:
        level = sum(feels_like <= edge for edge in (5, 0, -5, -10, -18))
        return f"🥶 Дубак-метр: {_meter(level, '❄️')}"
    if feels_like >= 25:
        level = sum(feels_like >= edge for edge in (25, 28, 31, 34, 38))
        return f"🥵 Спеко-метр: {_meter(level, '🔥')}"
    return None


def _wind_label(speed: float) -> str:
    if speed < 1:
        return "штиль"
    if speed < 4:
        return "легкий"
    if speed < 8:
        return "помірний"
    if speed < 14:
        return "сильний"
    return "штормовий"


async def _sky_emoji(weather_id: int, is_night: bool) -> str:
    if is_night and weather_id == 800:
        return "🌙"
    try:
        return await get_weather_emoji(weather_id)
    except Exception as e:  # emoji overrides live in config; never lose the card over them
        general_logger.warning(f"Weather emoji lookup failed: {e}")
        return next((e for r, e in Weather.CONDITION_EMOJIS.items() if weather_id in r), "🌈")


async def format_main_view(weather: WeatherData, rng: random.Random | None = None) -> str:
    """The card itself (HTML)."""
    esc = html.escape
    flag = country_code_to_emoji(weather.country_code)
    sky = await _sky_emoji(weather.weather_id, weather.is_night)
    local_time = _local_dt(weather.local_time, weather.timezone_offset).strftime("%H:%M")

    lines = [
        f"{flag} <b>{esc(weather.city_name)}</b>, {esc(weather.country_code)} · 🕒 {local_time}",
        "",
        f"{sky} <b>{format_temp(weather.temperature, weather.units)}</b> · {esc(weather.description.capitalize())}",
        f"🤔 Відчувається як {format_temp(weather.feels_like, weather.units)}",
    ]
    meter = temperature_meter(weather.feels_like)
    if meter:
        lines.append(meter)
    lines.append("")

    wind = f"💨 Вітер {_wind_label(weather.wind_speed)}, {weather.wind_speed:.0f} м/с"
    if weather.wind_gust and weather.wind_gust - weather.wind_speed >= 2:
        wind += f" (пориви до {weather.wind_gust:.0f})"
    lines += [wind, f"💧 Вологість {weather.humidity}% · 📊 {weather.pressure} гПа"]
    if weather.rain_1h:
        lines.append(f"☔ Дощ {weather.rain_1h:g} мм за годину")
    if weather.snow_1h:
        lines.append(f"🌨 Сніг {weather.snow_1h:g} мм за годину")
    if weather.sunrise and weather.sunset:
        sunrise = _local_dt(weather.sunrise, weather.timezone_offset).strftime("%H:%M")
        sunset = _local_dt(weather.sunset, weather.timezone_offset).strftime("%H:%M")
        lines.append(f"🌅 {sunrise} · 🌇 {sunset}")

    lines += ["", f"<i>{esc(pick_vibe(weather, rng))}</i>"]
    return "\n".join(lines)


def _view_header(weather: WeatherData, title: str) -> str:
    return f"{title} · <b>{html.escape(weather.city_name)}</b> {country_code_to_emoji(weather.country_code)}"


def format_clothes_view(weather: WeatherData, advice: str | None) -> str:
    """👕 view: outfit emojis and the AI advice (None while it loads)."""
    lines = [
        _view_header(weather, "👕 <b>Що вдягнути</b>"),
        "",
        f"🌡 {format_temp(weather.temperature, weather.units)}, відчувається як {format_temp(weather.feels_like, weather.units)}",
        f"Образ дня: {outfit_emojis(weather)}",
        "",
    ]
    if advice is None:
        lines.append("⏳ <i>Стиліст думає…</i>")
    elif advice:
        lines.append(html.escape(advice.strip()))
    else:
        lines.append("<i>Стиліст сьогодні на лікарняному — орієнтуйся на образ вище 🤷</i>")
    return "\n".join(lines)


def _points(value: int, medium: int, high: int) -> str:
    return " <b>+2</b>" if value >= high else " <b>+1</b>" if value >= medium else ""


def format_migraine_view(weather: WeatherData, headache: HeadacheRiskAssessment | None) -> str:
    """🧠 view: score, factor breakdown and the AI explanation (None while it loads)."""
    header = _view_header(weather, "🧠 <b>Ризик мігрені</b>")
    if headache is None:
        return f"{header}\n\n⏳ <i>Міряю тиск, повітря і магнітні бурі…</i>"

    score = headache.risk_score
    emoji = _RISK_EMOJIS.get(headache.risk_level, "⚪")
    lines = [
        header,
        "",
        f"{emoji} <b>{headache.risk_level}</b> — {score}/{_MAX_RISK_SCORE}",
        "▰" * score + "▱" * (_MAX_RISK_SCORE - score),
        f"<i>{_RISK_TAGLINES.get(headache.risk_level, '')}</i>",
        "",
    ]
    trend = headache.pressure_trend
    if trend:
        # Truncate (not round) so integer thresholds give the same points as the risk score
        delta = int(trend.delta_hpa)
        arrow = "↓" if delta < 0 else "↑" if delta > 0 else "→"
        lines.append(f"📊 Тиск: {arrow} {abs(delta)} гПа за 3 год{_points(abs(delta), 8, 15)}")
    else:
        lines.append("📊 Тиск: немає прогнозу")
    aq = headache.air_quality
    if aq:
        lines.append(f"🌫 Повітря: {_AQI_LABELS.get(aq.aqi, 'невідома')} (AQI {aq.aqi}/5){_points(aq.aqi, 3, 4)}")
    else:
        lines.append("🌫 Повітря: немає даних")
    if headache.k_index is not None:
        lines.append(f"🧲 Магнітні бурі: K={headache.k_index}{_points(headache.k_index, 4, 6)}")
    else:
        lines.append("🧲 Магнітні бурі: немає даних")

    if headache.explanation:
        lines += ["", f"<blockquote expandable>{html.escape(headache.explanation.strip())}</blockquote>"]
    return "\n".join(lines)


async def format_forecast_view(weather: WeatherData, forecast: dict[str, Any] | None) -> str:
    """📅 view: the next 24 hours in 3-hour steps."""
    header = _view_header(weather, "📅 <b>Найближчі 24 години</b>")
    entries = (forecast or {}).get("list", [])[:_FORECAST_STEPS]
    if not entries:
        return f"{header}\n\n<i>Прогноз зараз недоступний — синоптики пішли на каву ☕</i>"

    offset = (forecast or {}).get("city", {}).get("timezone", weather.timezone_offset)
    emoji_cache: dict[tuple[int, bool], str] = {}
    lines = [header, ""]
    temps: list[float] = []
    for item in entries:
        ts = item.get("dt", 0)
        wid = item.get("weather", [{}])[0].get("id", 0)
        # Forecast entries carry "pod": "d"/"n" (part of day)
        night = item.get("sys", {}).get("pod") == "n"
        if (wid, night) not in emoji_cache:
            emoji_cache[(wid, night)] = await _sky_emoji(wid, night)
        temp = item.get("main", {}).get("temp", 0.0)
        temps.append(temp)
        line = f"<code>{_local_dt(ts, offset).strftime('%H:%M')}</code> {emoji_cache[(wid, night)]} {format_temp(temp, weather.units)}"
        pop = round(item.get("pop", 0.0) * 100)
        if pop >= 20:
            line += f" · ☔ {pop}%"
        lines.append(line)

    lines += ["", f"🔻 {format_temp(min(temps), weather.units)} · 🔺 {format_temp(max(temps), weather.units)}"]
    if any(item.get("pop", 0.0) >= 0.5 for item in entries):
        lines.append("<i>Парасольку краще взяти ☂️</i>")
    return "\n".join(lines)


def build_weather_callback(view: str, lat: float, lon: float) -> str:
    """Callback data for a card button (well under Telegram's 64-byte limit)."""
    return f"{WEATHER_CALLBACK_PREFIX}{view}:{lat:.4f}:{lon:.4f}"


def parse_weather_callback(data: str) -> tuple[str, float, float] | None:
    """(view, lat, lon) from callback data, or None if it isn't a card button."""
    if not data or not data.startswith(WEATHER_CALLBACK_PREFIX):
        return None
    parts = data[len(WEATHER_CALLBACK_PREFIX) :].split(":")
    if len(parts) != 3 or parts[0] not in _VIEWS:
        return None
    try:
        lat, lon = float(parts[1]), float(parts[2])
    except ValueError:
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return parts[0], lat, lon


def build_keyboard(view: str, lat: float, lon: float) -> InlineKeyboardMarkup:
    """Buttons for a view: the other sections, plus back (or refresh on the card)."""

    def button(text: str, target: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(text, callback_data=build_weather_callback(target, lat, lon))

    sections = [
        button("👕 Що вдягнути", VIEW_CLOTHES),
        button("🧠 Мігрень", VIEW_MIGRAINE),
        button("📅 24 години", VIEW_FORECAST),
    ]
    targets = (VIEW_CLOTHES, VIEW_MIGRAINE, VIEW_FORECAST)
    if view == VIEW_MAIN:
        return InlineKeyboardMarkup([sections[:2], [sections[2], button("🔄 Оновити", VIEW_REFRESH)]])
    others = [b for b, t in zip(sections, targets, strict=True) if t != view]
    return InlineKeyboardMarkup([others, [button("⬅️ Назад", VIEW_MAIN)]])


_COORDS_RE = re.compile(r"^\s*(-?\d{1,2}(?:\.\d+)?)\s*[,;\s]\s*(-?\d{1,3}(?:\.\d+)?)\s*$")


def parse_coordinates(text: str) -> tuple[float, float] | None:
    """Parse "lat,lon" input (e.g. "51.78,56.35"); None if not coordinates."""
    match = _COORDS_RE.match(text or "")
    if not match:
        return None
    lat, lon = float(match.group(1)), float(match.group(2))
    if -90 <= lat <= 90 and -180 <= lon <= 180:
        return lat, lon
    return None


async def _location_params(city: str) -> dict[str, Any]:
    """Build OpenWeatherMap location params: lat/lon for coordinates, q otherwise."""
    coords = parse_coordinates(city)
    if coords:
        return {"lat": coords[0], "lon": coords[1]}
    return {"q": await get_city_translation(city)}


class WeatherAPI:
    """Handler for OpenWeatherMap API interactions."""

    BASE_URL = "https://api.openweathermap.org/data/2.5/weather"
    FORECAST_URL = "https://api.openweathermap.org/data/2.5/forecast"
    AIR_POLLUTION_URL = "https://api.openweathermap.org/data/2.5/air_pollution"
    _MAX_CACHE_ENTRIES = 256

    def __init__(self) -> None:
        self.cache: OrderedDict[str, tuple[WeatherData, float]] = OrderedDict()
        self._forecast_cache: OrderedDict[tuple[float, float], tuple[PressureTrend, float]] = OrderedDict()
        self._aq_cache: OrderedDict[tuple[float, float], tuple[AirQualityData, float]] = OrderedDict()
        self._city_forecast_cache: OrderedDict[str, tuple[dict[str, Any], float]] = OrderedDict()
        self.api_key = Config.OPENWEATHER_API_KEY
        if self.api_key and len(self.api_key) > 4:
            general_logger.info(f"WeatherAPI initialized with key ending in '...{self.api_key[-4:]}'")
        else:
            error_logger.error("WeatherAPI initialized WITHOUT a valid API key.")
        self.client = httpx.AsyncClient(
            http2=True,
            timeout=httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=10.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10, keepalive_expiry=30.0),
        )

    async def aclose(self) -> None:
        """Close the underlying HTTP/2 client cleanly."""
        if not self.client.is_closed:
            await self.client.aclose()

    def _cache_set(self, cache: "OrderedDict[Any, Any]", key: Any, value: Any) -> None:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > self._MAX_CACHE_ENTRIES:
            cache.popitem(last=False)

    def _is_cache_valid(self, city: str) -> bool:
        if city not in self.cache:
            return False
        _, timestamp = self.cache[city]
        return (time.time() - timestamp) < CACHE_EXPIRATION

    def invalidate(self, city: str, min_age: float = 0) -> bool:
        """Drop the city's cached weather and forecast if at least min_age seconds old.

        Returns False (keeping the cache) when the data is fresher than that.
        """
        cached = self.cache.get(city)
        if cached and time.time() - cached[1] < min_age:
            return False
        self.cache.pop(city, None)
        self._city_forecast_cache.pop(city, None)
        return True

    async def fetch_weather(self, city: str) -> WeatherData | None:
        """Fetch weather data from OpenWeatherMap API."""
        if self._is_cache_valid(city):
            self.cache.move_to_end(city)
            weather_data, _ = self.cache[city]
            general_logger.info(f"Using cached weather data for {city}")
            return weather_data

        if city in self.cache:
            del self.cache[city]

        location = await _location_params(city)
        general_logger.info(f"Fetching fresh weather data for {location} (original: {city})")

        params = {
            **location,
            "appid": self.api_key,
            "units": "metric",
            "lang": "uk",
        }

        try:
            response = await self.client.get(self.BASE_URL, params=params)
            data = response.json()

            cod = data.get("cod")
            general_logger.info(f"Weather API response code: {cod} (type: {type(cod).__name__})")

            if str(cod) != "200":
                error_logger.error(f"Weather API error response: {data}")
                raise ValueError(f"API Error: {data.get('message', 'Unknown error')}")
            else:
                general_logger.info(
                    f"Weather API successful response for {data.get('name', 'Unknown')} with temp {data.get('main', {}).get('temp')}°C"
                )

            weather = data.get("weather", [{}])[0]
            main = data.get("main", {})
            coord = data.get("coord", {})
            weather_data = WeatherData(
                city_name=data.get("name", "Unknown city"),
                country_code=data.get("sys", {}).get("country", "Unknown"),
                weather_id=weather.get("id", 0),
                description=weather.get("description", "No description"),
                temperature=main.get("temp", 0),
                feels_like=main.get("feels_like", 0),
                humidity=main.get("humidity", 0),
                pressure=main.get("pressure", 1013),
                lat=coord.get("lat", 0.0),
                lon=coord.get("lon", 0.0),
                timezone_offset=data.get("timezone", 0),
                local_time=data.get("dt", 0),
                wind_speed=data.get("wind", {}).get("speed", 0.0),
                wind_gust=data.get("wind", {}).get("gust"),
                rain_1h=data.get("rain", {}).get("1h", 0.0),
                snow_1h=data.get("snow", {}).get("1h", 0.0),
                sunrise=data.get("sys", {}).get("sunrise", 0),
                sunset=data.get("sys", {}).get("sunset", 0),
            )

            self._cache_set(self.cache, city, (weather_data, time.time()))
            general_logger.info(f"Cached fresh weather data for {city}")
            return weather_data
        except httpx.RequestError as e:
            error_logger.error(f"Network or request error fetching weather data: {e}")
            return None
        except httpx.HTTPStatusError as e:
            error_logger.error(f"HTTP status error fetching weather data: {e}")
            return None
        except ValueError as e:
            error_logger.error(f"Value error fetching weather data: {e}")
            return None
        except Exception as e:
            error_logger.error(f"Unexpected error fetching weather data: {e}")
            return None

    async def fetch_pressure_trend(self, lat: float, lon: float, current_pressure: int) -> PressureTrend | None:
        """Fetch the next 3h forecast pressure to compute trend."""
        cache_key = (round(lat, 2), round(lon, 2))
        cached = self._forecast_cache.get(cache_key)
        if cached and (time.time() - cached[1]) < CACHE_EXPIRATION:
            self._forecast_cache.move_to_end(cache_key)
            return cached[0]

        try:
            params = {
                "lat": lat,
                "lon": lon,
                "appid": self.api_key,
                "units": "metric",
                "cnt": 1,
            }
            response = await self.client.get(self.FORECAST_URL, params=params)
            response.raise_for_status()
            data = response.json()
            forecast_list = data.get("list", [])
            if not forecast_list:
                return None
            forecast_pressure = forecast_list[0].get("main", {}).get("pressure", current_pressure)
            trend = PressureTrend(
                current_hpa=current_pressure,
                forecast_hpa=int(forecast_pressure),
                delta_hpa=round(forecast_pressure - current_pressure, 1),
            )
            self._cache_set(self._forecast_cache, cache_key, (trend, time.time()))
            return trend
        except Exception as e:
            error_logger.error(f"Error fetching pressure trend: {e}")
            return None

    async def fetch_air_quality(self, lat: float, lon: float) -> AirQualityData | None:
        """Fetch current air quality data."""
        cache_key = (round(lat, 2), round(lon, 2))
        cached = self._aq_cache.get(cache_key)
        if cached and (time.time() - cached[1]) < CACHE_EXPIRATION:
            self._aq_cache.move_to_end(cache_key)
            return cached[0]

        try:
            params = {"lat": lat, "lon": lon, "appid": self.api_key}
            response = await self.client.get(self.AIR_POLLUTION_URL, params=params)
            response.raise_for_status()
            data = response.json()
            items = data.get("list", [])
            if not items:
                return None
            item = items[0]
            aqi = item.get("main", {}).get("aqi", 1)
            components = item.get("components", {})
            aq = AirQualityData(
                aqi=int(aqi),
                pm2_5=float(components.get("pm2_5", 0)),
                no2=float(components.get("no2", 0)),
                o3=float(components.get("o3", 0)),
            )
            self._cache_set(self._aq_cache, cache_key, (aq, time.time()))
            return aq
        except Exception as e:
            error_logger.error(f"Error fetching air quality: {e}")
            return None

    async def fetch_forecast(self, city: str) -> dict[str, Any] | None:
        """Fetch the 5-day / 3-hour forecast for a city.

        Returns the raw OpenWeatherMap payload: ``city`` (name, country, timezone
        offset in seconds) and ``list`` of 3-hour entries.
        """
        cached = self._city_forecast_cache.get(city)
        if cached and (time.time() - cached[1]) < CACHE_EXPIRATION:
            self._city_forecast_cache.move_to_end(city)
            return cached[0]

        location = await _location_params(city)
        translated_city = location.get("q", city)
        params = {
            **location,
            "appid": self.api_key,
            "units": "metric",
            "lang": "uk",
        }
        try:
            response = await self.client.get(self.FORECAST_URL, params=params)
            data = response.json()
            if str(data.get("cod")) != "200" or not data.get("list"):
                error_logger.error(f"Forecast API error response for {translated_city}: {data}")
                return None
            self._cache_set(self._city_forecast_cache, city, (data, time.time()))
            return dict(data)
        except Exception as e:
            error_logger.error(f"Error fetching forecast for {translated_city}: {e}")
            return None


T = TypeVar("T")

_shared_weather_api: WeatherAPI | None = None
_active_handler: Optional["WeatherCommandHandler"] = None


def get_weather_api() -> WeatherAPI:
    """Return the shared WeatherAPI singleton (one HTTP client and bounded caches)."""
    global _shared_weather_api
    if _shared_weather_api is None:
        _shared_weather_api = WeatherAPI()
    return _shared_weather_api


def get_weather_handler() -> "WeatherCommandHandler":
    """The handler serving /weather (so buttons share its caches)."""
    global _active_handler
    if _active_handler is None:
        _active_handler = WeatherCommandHandler()
    return _active_handler


def _place(lat: float, lon: float) -> str:
    return f"{lat:.2f},{lon:.2f}"


class WeatherCommandHandler:
    """Handler for /weather and its card buttons."""

    _MAX_CARDS = 1000

    def __init__(self) -> None:
        global _active_handler
        self.weather_api = get_weather_api()
        from modules.geomagnetic import GeomagneticAPI

        self.geo_api = GeomagneticAPI()
        # (chat_id, message_id) -> the city query a card was made for. Lost on
        # restart; buttons then fall back to the coordinates in their data.
        self._cards: OrderedDict[tuple[Any, Any], str] = OrderedDict()
        # (kind, place) -> (task, started_at): AI results shared by every tap
        # (and every card for the same place) for CACHE_EXPIRATION.
        self._insights: dict[tuple[str, str], tuple[asyncio.Future[Any], float]] = {}
        _active_handler = self

    async def shutdown(self) -> None:
        """Close WeatherAPI's HTTP/2 client on application shutdown."""
        await self.weather_api.aclose()

    # --- state ---------------------------------------------------------------

    def _remember_card(self, key: tuple[Any, Any], city: str) -> None:
        self._cards[key] = city
        self._cards.move_to_end(key)
        while len(self._cards) > self._MAX_CARDS:
            self._cards.popitem(last=False)

    def _insight_ready(self, kind: str, place: str) -> bool:
        entry = self._insights.get((kind, place))
        if not entry or time.time() - entry[1] >= CACHE_EXPIRATION:
            return False
        task = entry[0]
        return task.done() and not task.cancelled() and task.exception() is None

    def _drop_insights(self, place: str) -> None:
        for key in [k for k in self._insights if k[1] == place]:
            del self._insights[key]

    async def _insight(
        self,
        kind: str,
        place: str,
        factory: Callable[[], Awaitable[T]],
        keep: Callable[[T], bool],
    ) -> T:
        """Run factory once per (kind, place) and share the result; drop it unless keep(result)."""
        now = time.time()
        for key, (task, started) in list(self._insights.items()):
            if task.done() and now - started >= CACHE_EXPIRATION:
                del self._insights[key]

        entry = self._insights.get((kind, place))
        if entry is None or now - entry[1] >= CACHE_EXPIRATION:
            entry = (asyncio.ensure_future(factory()), now)
            self._insights[(kind, place)] = entry
        try:
            result: T = await asyncio.shield(entry[0])
        except Exception:
            if self._insights.get((kind, place)) is entry:
                del self._insights[(kind, place)]
            raise
        if not keep(result) and self._insights.get((kind, place)) is entry:
            del self._insights[(kind, place)]  # e.g. GPT failed: let the next tap retry
        return result

    async def _with_chat_units(self, weather: WeatherData, update: Update) -> WeatherData:
        """A copy of the (shared, cached) data in the chat's display units (config: weather.units)."""
        units = "metric"
        try:
            chat = update.effective_chat
            chat_id = str(chat.id) if chat else "global"
            weather_cfg = await get_config(chat_id, WeatherConfig)
            units = weather_cfg.units
        except Exception as e:
            general_logger.warning(f"Failed to read weather units config: {e}")
        return replace(weather, units=units)

    # --- /weather --------------------------------------------------------------

    async def __call__(self, update: Update, context: CallbackContext[Any, Any, Any, Any]) -> None:
        """Handle /weather: send the card with its buttons."""
        user_id: int | None = update.effective_user.id if update.effective_user else None
        chat_id: int | None = update.effective_chat.id if update.effective_chat else None

        try:
            if context.args:
                city = " ".join(context.args)
            else:
                city = await get_last_used_city(user_id if user_id is not None else 0, chat_id) or ""
                if not city:
                    if update.message:
                        await update.message.reply_text(
                            "Будь ласка, вкажіть назву міста: /weather Київ (або збережіть його в /webapp)."
                        )
                    return

            weather_data = await self.weather_api.fetch_weather(city)
            if not weather_data:
                if update.message:
                    await update.message.reply_text("Не вдалося отримати дані про погоду 😕 Перевірте назву міста.")
                return

            # Remember the city only once it is known to work
            if context.args and user_id is not None:
                try:
                    await save_user_location(user_id, city, chat_id)
                except Exception as e:
                    error_logger.error(f"Failed to save weather location: {e}")

            if not update.message:
                return
            weather = await self._with_chat_units(weather_data, update)
            sent = await update.message.reply_text(
                await format_main_view(weather),
                parse_mode=ParseMode.HTML,
                reply_markup=build_keyboard(VIEW_MAIN, weather.lat, weather.lon),
            )
            if sent is not None:
                self._remember_card((sent.chat_id, sent.message_id), city)

        except httpx.HTTPStatusError as e:
            error_logger.error(f"HTTP status error in weather command: {e}")
            if update.message:
                await update.message.reply_text(f"Виникла помилка HTTP при отриманні погоди. {e}.")
        except httpx.RequestError as e:
            error_logger.error(f"Request error in weather command: {e}")
            if update.message:
                await update.message.reply_text(f"Виникла помилка запиту при отриманні погоди. {e}.")
        except ValueError as e:
            error_logger.error(f"Value error in weather command: {e}")
            if update.message:
                await update.message.reply_text(f"Виникла помилка значення при отриманні погоди. {e}.")
        except Exception as e:
            error_logger.error(f"Unexpected error in weather command: {e}")
            if update.message:
                await update.message.reply_text(f"Виникла несподівана помилка при отриманні погоди. {e}.")

    # --- buttons ---------------------------------------------------------------

    async def handle_callback(
        self,
        update: Update,
        context: CallbackContext[Any, Any, Any, Any],
        view: str,
        lat: float,
        lon: float,
    ) -> None:
        """Switch the card to another view. Answers the query exactly once."""
        query = update.callback_query
        if not query:
            return
        answered = False

        async def answer(text: str | None = None) -> None:
            nonlocal answered
            if not answered:
                answered = True
                await query.answer(text)

        async def edit(text: str, target_view: str, lat_: float, lon_: float, with_keyboard: bool = True) -> None:
            try:
                await query.edit_message_text(
                    text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=build_keyboard(target_view, lat_, lon_) if with_keyboard else None,
                )
            except BadRequest as e:
                if "not modified" not in str(e).lower():
                    raise

        try:
            message = query.message
            card_key = (message.chat.id, message.message_id) if message else None
            city = (self._cards.get(card_key) if card_key else None) or f"{lat},{lon}"
            place = _place(lat, lon)

            refreshed = False
            if view == VIEW_REFRESH:
                refreshed = self.weather_api.invalidate(city, min_age=REFRESH_MIN_AGE)
                if refreshed:
                    self._drop_insights(place)

            weather_data = await self.weather_api.fetch_weather(city)
            if weather_data is None:
                await answer("Не вдалося отримати погоду 😕 Спробуйте пізніше.")
                return
            weather = await self._with_chat_units(weather_data, update)
            if card_key:
                self._remember_card(card_key, city)
            wlat, wlon = weather.lat, weather.lon

            if view in (VIEW_MAIN, VIEW_REFRESH):
                if view == VIEW_REFRESH:
                    await answer("🔄 Оновлено" if refreshed else "Дані й так свіжі ✨")
                await edit(await format_main_view(weather), VIEW_MAIN, wlat, wlon)

            elif view == VIEW_FORECAST:
                forecast = await self.weather_api.fetch_forecast(city)
                await edit(await format_forecast_view(weather, forecast), VIEW_FORECAST, wlat, wlon)

            elif view == VIEW_CLOTHES:
                if not self._insight_ready("clothes", place):
                    await answer("👕 Підбираю образ…")
                    await edit(format_clothes_view(weather, None), VIEW_CLOTHES, wlat, wlon, with_keyboard=False)
                clothing = await self._insight(
                    "clothes",
                    place,
                    lambda: weather.get_clothing_advice(update, context),
                    keep=lambda result: bool(result.clothing_advice),
                )
                await edit(format_clothes_view(weather, clothing.clothing_advice), VIEW_CLOTHES, wlat, wlon)

            elif view == VIEW_MIGRAINE:
                if not self._insight_ready("migraine", place):
                    await answer("🧠 Рахую ризик…")
                    await edit(format_migraine_view(weather, None), VIEW_MIGRAINE, wlat, wlon, with_keyboard=False)
                headache = await self._insight(
                    "migraine",
                    place,
                    lambda: weather.get_headache_risk(self.weather_api, self.geo_api, update, context),
                    keep=lambda result: bool(result.explanation),
                )
                await edit(format_migraine_view(weather, headache), VIEW_MIGRAINE, wlat, wlon)

            await answer()
        except Exception as e:
            error_logger.error(f"Error handling weather button {view}: {e}", exc_info=True)
            if not answered:
                await answer("Щось пішло не так 😕 Спробуйте ще раз.")
            else:
                # Don't leave the card stuck on a loading view without buttons
                try:
                    await query.edit_message_reply_markup(reply_markup=build_keyboard(VIEW_MAIN, lat, lon))
                except Exception:
                    pass


async def handle_weather_callback(update: Update, context: CallbackContext[Any, Any, Any, Any]) -> None:
    """Route a /weather card button press."""
    query = update.callback_query
    if not query:
        return
    parsed = parse_weather_callback(query.data or "")
    if not parsed:
        await query.answer("Ця кнопка застаріла — викличте /weather ще раз.")
        return
    await get_weather_handler().handle_callback(update, context, *parsed)
