"""Unit tests for modules.flares_card, /flares (screenshot_command), and /cat."""

import io
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from PIL import Image
from telegram.constants import ParseMode

from modules.flares_card import (
    CARD_HEIGHT,
    CARD_WIDTH,
    METEOAGENT_WIDGET_URL,
    DayForecast,
    FlaresData,
    MetricValue,
    TodayMetric,
    _k_index_ratio,
    _schumann_ratio,
    _solar_flare_ratio,
    fetch_and_render_flares_card,
    parse_meteoagent_html,
    render_flares_card_bytes,
)
from modules.utils import cat_command, screenshot_command


def _build_day_html(
    date_iso_compact: str,
    date_label: str,
    flare: tuple[str, str],
    kindex: tuple[str, str],
    schumann: tuple[str, str],
    extra_class: str = "",
) -> str:
    cols = [
        ("solar_flares", flare[0], flare[1]),
        ("kindex", kindex[0], kindex[1]),
        ("schumann", schumann[0], schumann[1]),
    ]
    col_html = "".join(
        f"""
        <div class="colum">
            <div class="value">
                <div class="value__txt">{val}</div>
                <div class="value__color value__color_{sev}"></div>
            </div>
            <div class="icon icon_{sev}"><svg><use href="#icon.{icon}"></use></svg></div>
        </div>
        """
        for icon, val, sev in cols
    )
    cls = f"day date_{date_iso_compact} {extra_class}".strip()
    return f'<div class="{cls}"><div class="columns">{col_html}</div><div class="date">{date_label}</div></div>'


def _sample_widget_html(num_past_days: int = 15) -> str:
    days_html: list[str] = []
    # Past days
    for i in range(num_past_days):
        day_num = i + 1
        days_html.append(
            _build_day_html(
                f"202611{day_num:02d}",
                f"Nov {day_num:02d}",
                ("M1" if i % 4 == 0 else "C3", "bad" if i % 4 == 0 else "normal"),
                ("5" if i % 4 == 0 else "2.7", "bad" if i % 4 == 0 else "good"),
                ("H" if i % 3 == 0 else "g", "high" if i % 3 == 0 else "good"),
            )
        )
    # Today
    days_html.append(
        _build_day_html(
            "20261208",
            "Dec 08",
            ("C2", "normal"),
            ("2", "good"),
            ("g", "good"),
        )
    )
    # 2 forecast days
    days_html.append(
        _build_day_html(
            "20261209",
            "Dec 09",
            ("N/A", ""),
            ("4", "normal"),
            ("N/A", ""),
        )
    )
    days_html.append(
        _build_day_html(
            "20261210",
            "Dec 10",
            ("N/A", ""),
            ("6", "bad"),
            ("N/A", ""),
        )
    )

    return f"""
    <!DOCTYPE html>
    <html lang="en">
    <body>
      <div class="widget-title">
        Solar flares, geomagnetic activity, and Schumann resonance forecast, 08 Dec 2026 <sup>utc</sup>
      </div>
      <div class="widget-today">
        <div class="widget-today__item">
          <div class="item__name">Solar flare</div>
          <div class="item__value item__value_normal">C2</div>
        </div>
        <div class="widget-today__item">
          <div class="item__name">K-Index</div>
          <div class="item__value item__value_good">2</div>
        </div>
        <div class="widget-today__item">
          <div class="item__name">Schumann</div>
          <div class="item__value item__value_high">high</div>
        </div>
      </div>
      <div class="widget-chart">
        {"".join(days_html)}
      </div>
    </body>
    </html>
    """


class TestParseMeteoAgentHtml:
    def test_parses_title_today_items_and_chart_days(self) -> None:
        data = parse_meteoagent_html(_sample_widget_html())

        assert "08 Dec 2026" in data.title
        assert data.today_date_label == "08 Dec 2026"
        assert data.today_metrics == [
            TodayMetric(name="Solar flare", value="C2", severity="normal"),
            TodayMetric(name="K-Index", value="2", severity="good"),
            TodayMetric(name="Schumann", value="high", severity="high"),
        ]
        assert len(data.days) == 18

        today_days = [d for d in data.days if d.is_today]
        assert len(today_days) == 1
        assert today_days[0].date_iso == "2026-12-08"
        assert today_days[0].date_label == "Dec 08"
        assert today_days[0].solar_flare == MetricValue("C2", "normal")
        assert today_days[0].k_index == MetricValue("2", "good")
        assert today_days[0].schumann == MetricValue("g", "good")

        forecast_days = [d for d in data.days if d.is_forecast]
        assert [d.date_label for d in forecast_days] == ["Dec 09", "Dec 10"]
        assert forecast_days[0].solar_flare == MetricValue("N/A", "na")
        assert forecast_days[1].k_index == MetricValue("6", "bad")

    def test_fallback_today_detection_without_title_date(self) -> None:
        html = """
        <div class="widget-title">Solar Forecast</div>
        <div class="widget-chart">
          <div class="day"><div class="columns">
            <div class="colum"><div class="value__txt">C1</div><div class="value__color value__color_normal"></div></div>
            <div class="colum"><div class="value__txt">3</div><div class="value__color value__color_good"></div></div>
            <div class="colum"><div class="value__txt">g</div><div class="value__color value__color_good"></div></div>
          </div><div class="date">Dec 07</div></div>
          <div class="day"><div class="columns">
            <div class="colum"><div class="value__txt">C4</div><div class="value__color value__color_normal"></div></div>
            <div class="colum"><div class="value__txt">4</div><div class="value__color value__color_normal"></div></div>
            <div class="colum"><div class="value__txt">g</div><div class="value__color value__color_good"></div></div>
          </div><div class="date">Dec 08</div></div>
          <div class="day"><div class="columns">
            <div class="colum"><div class="value__txt">N/A</div><div class="value__color value__color_"></div></div>
            <div class="colum"><div class="value__txt">5</div><div class="value__color value__color_bad"></div></div>
            <div class="colum"><div class="value__txt">N/A</div><div class="value__color value__color_"></div></div>
          </div><div class="date">Dec 09</div></div>
        </div>
        """
        data = parse_meteoagent_html(html)
        assert [d.is_today for d in data.days] == [False, True, False]
        assert [d.is_forecast for d in data.days] == [False, False, True]

    def test_raises_on_empty_or_unrecognized_html(self) -> None:
        with pytest.raises(ValueError, match="No MeteoAgent widget data"):
            parse_meteoagent_html("<html><body><p>nothing here</p></body></html>")


class TestRenderFlaresCard:
    def test_renders_valid_1600x620_png(self) -> None:
        data = parse_meteoagent_html(_sample_widget_html())
        png_bytes = render_flares_card_bytes(data)

        assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        img = Image.open(io.BytesIO(png_bytes))
        assert img.format == "PNG"
        assert img.size == (CARD_WIDTH, CARD_HEIGHT)

    def test_renders_minimal_data_and_missing_today_metrics(self) -> None:
        data = FlaresData(
            title="Forecast",
            today_date_label=None,
            today_metrics=[],
            days=[
                DayForecast(
                    date_label="Dec 08",
                    date_iso="2026-12-08",
                    solar_flare=MetricValue("X2", "bad"),
                    k_index=MetricValue("8.5", "bad"),
                    schumann=MetricValue("N/A", "na"),
                    is_today=True,
                )
            ],
        )
        png_bytes = render_flares_card_bytes(data)
        img = Image.open(io.BytesIO(png_bytes))
        assert img.size == (CARD_WIDTH, CARD_HEIGHT)

    def test_bar_height_ratios_are_proportional(self) -> None:
        assert _k_index_ratio(MetricValue("2", "good")) < _k_index_ratio(MetricValue("5", "bad"))
        assert _k_index_ratio(MetricValue("5", "bad")) < _k_index_ratio(MetricValue("9", "bad"))
        assert _solar_flare_ratio(MetricValue("B5", "good")) < _solar_flare_ratio(MetricValue("C5", "normal"))
        assert _solar_flare_ratio(MetricValue("C5", "normal")) < _solar_flare_ratio(MetricValue("M5", "bad"))
        assert _solar_flare_ratio(MetricValue("M5", "bad")) < _solar_flare_ratio(MetricValue("X2", "bad"))
        assert _schumann_ratio(MetricValue("g", "good")) < _schumann_ratio(MetricValue("H", "high"))

    @pytest.mark.asyncio
    async def test_fetch_and_render_flares_card_uses_shared_client(self) -> None:
        html = _sample_widget_html()
        requests_seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests_seen.append(request)
            return httpx.Response(200, text=html)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as fake_client:
            with patch("modules.flares_card.get_http_client", return_value=fake_client):
                png_bytes = await fetch_and_render_flares_card()

        assert len(requests_seen) == 1
        assert str(requests_seen[0].url) == METEOAGENT_WIDGET_URL
        assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        assert Image.open(io.BytesIO(png_bytes)).size == (CARD_WIDTH, CARD_HEIGHT)

    @pytest.mark.asyncio
    async def test_fetch_and_render_flares_card_raises_on_http_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="Service Unavailable")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as fake_client:
            with patch("modules.flares_card.get_http_client", return_value=fake_client):
                with pytest.raises(httpx.HTTPStatusError):
                    await fetch_and_render_flares_card()


class TestScreenshotAndCatCommands:
    @pytest.mark.asyncio
    async def test_screenshot_command_sends_png_bytes_directly(self) -> None:
        update = MagicMock()
        update.effective_chat.id = 12345
        status_msg = MagicMock()
        status_msg.delete = AsyncMock()
        update.message.reply_text = AsyncMock(return_value=status_msg)
        update.message.reply_photo = AsyncMock()

        context = MagicMock()

        fake_png = b"\x89PNG\r\n\x1a\nfake-image-bytes"
        with patch("modules.utils.fetch_and_render_flares_card", new=AsyncMock(return_value=fake_png)):
            await screenshot_command(update, context)

        # One message: the photo carries the caption and the forecast button
        update.message.reply_photo.assert_awaited_once()
        assert update.message.reply_photo.await_args is not None
        kwargs = update.message.reply_photo.await_args.kwargs
        assert kwargs["photo"] == fake_png
        assert kwargs["parse_mode"] == ParseMode.MARKDOWN
        assert "MeteoAgent" in kwargs["caption"]
        button = kwargs["reply_markup"].inline_keyboard[0][0]
        assert button.url == "https://meteoagent.com/solar-flares-storms"
        # Only the status message goes out as text
        update.message.reply_text.assert_awaited_once()
        status_msg.delete.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_screenshot_command_handles_fetch_failure(self) -> None:
        update = MagicMock()
        update.effective_chat.id = 12345
        status_msg = MagicMock()
        status_msg.delete = AsyncMock()
        update.message.reply_text = AsyncMock(side_effect=[status_msg, MagicMock()])

        context = MagicMock()
        update.message.reply_photo = AsyncMock()

        with patch("modules.utils.fetch_and_render_flares_card", new=AsyncMock(side_effect=RuntimeError("boom"))):
            await screenshot_command(update, context)

        update.message.reply_photo.assert_not_awaited()
        status_msg.delete.assert_awaited_once()
        last_reply_text = update.message.reply_text.await_args_list[-1].args[0]
        assert "Не вдалося завантажити дані" in last_reply_text

    @pytest.mark.asyncio
    async def test_cat_command_success_uses_shared_client(self) -> None:
        update = MagicMock()
        update.message.reply_photo = AsyncMock()
        update.message.reply_text = AsyncMock()
        context = MagicMock()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=[{"url": "https://cdn2.thecatapi.com/images/cat.jpg"}])

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as fake_client:
            with patch("modules.utils.get_http_client", return_value=fake_client):
                await cat_command(update, context)

        update.message.reply_photo.assert_awaited_once_with("https://cdn2.thecatapi.com/images/cat.jpg")
        update.message.reply_text.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_cat_command_handles_non_200(self) -> None:
        update = MagicMock()
        update.message.reply_photo = AsyncMock()
        update.message.reply_text = AsyncMock()
        context = MagicMock()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(502, text="bad gateway")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as fake_client:
            with patch("modules.utils.get_http_client", return_value=fake_client):
                await cat_command(update, context)

        update.message.reply_photo.assert_not_awaited()
        update.message.reply_text.assert_awaited_once()
        assert update.message.reply_text.await_args is not None
        assert "could not fetch" in update.message.reply_text.await_args.args[0]
