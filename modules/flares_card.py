"""Fetch MeteoAgent solar-activity HTML and render a dark-mode PNG forecast card."""

from __future__ import annotations

import asyncio
import functools
import io
import os
import re
from dataclasses import dataclass
from datetime import datetime

from PIL import Image, ImageDraw, ImageFont
from selectolax.lexbor import LexborHTMLParser, LexborNode

from modules.http_client import get_http_client

METEOAGENT_WIDGET_URL = "https://api.meteoagent.com/widgets/v1/kindex"
CARD_WIDTH = 1600
CARD_HEIGHT = 620
DISPLAY_DAYS = 14

_WIDGET_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

_DATE_CLASS_RE = re.compile(r"^date_(\d{4})(\d{2})(\d{2})$")
_TITLE_DATE_RE = re.compile(r"(\d{1,2}\s+[A-Za-z]{3}\s+\d{4})")
_FLARE_RE = re.compile(r"^([ABCMX])\s*(\d+(?:\.\d+)?)?$", re.IGNORECASE)

# Dark-mode palette
_BG_COLOR = (11, 17, 32)
_PANEL_COLOR = (15, 23, 42)
_CARD_COLOR = (19, 28, 49)
_BORDER_COLOR = (30, 41, 59)
_GRID_COLOR = (30, 41, 59)
_TODAY_BG = (23, 37, 84)
_TODAY_BORDER = (56, 189, 248)
_FORECAST_BG = (17, 25, 44)
_TEXT_PRIMARY = (248, 250, 252)
_TEXT_SECONDARY = (148, 163, 184)
_TEXT_MUTED = (100, 116, 139)

_SEVERITY_COLORS: dict[str, tuple[int, int, int]] = {
    "good": (34, 197, 94),
    "normal": (245, 158, 11),
    "bad": (239, 68, 68),
    "high": (192, 132, 252),
    "na": (71, 85, 105),
}

_SEVERITY_BADGE_BG: dict[str, tuple[int, int, int]] = {
    "good": (20, 52, 42),
    "normal": (58, 42, 18),
    "bad": (62, 24, 32),
    "high": (52, 28, 72),
    "na": (30, 41, 59),
}

_SEVERITY_LABELS: dict[str, str] = {
    "good": "LOW",
    "normal": "MODERATE",
    "bad": "STORM",
    "high": "HIGH",
    "na": "N/A",
}

_REGULAR_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "DejaVuSans.ttf",
    "segoeui.ttf",
    "arial.ttf",
)

_BOLD_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "DejaVuSans-Bold.ttf",
    "segoeuib.ttf",
    "arialbd.ttf",
)


@dataclass(frozen=True)
class MetricValue:
    """Single bar metric (value + normalized severity level)."""

    value: str
    severity: str


@dataclass(frozen=True)
class TodayMetric:
    """One summary item from the widget's today strip."""

    name: str
    value: str
    severity: str


@dataclass(frozen=True)
class DayForecast:
    """One day column from the widget chart."""

    date_label: str
    date_iso: str | None
    solar_flare: MetricValue
    k_index: MetricValue
    schumann: MetricValue
    is_today: bool = False
    is_forecast: bool = False


@dataclass(frozen=True)
class FlaresData:
    """Parsed MeteoAgent solar flares, geomagnetic K-index, and Schumann data."""

    title: str
    today_date_label: str | None
    today_metrics: list[TodayMetric]
    days: list[DayForecast]


def _extract_severity(class_attr: str | None, value_text: str = "") -> str:
    """Extract normalized severity ('good', 'normal', 'bad', 'high', 'na') from CSS classes."""
    if value_text.strip().upper() == "N/A":
        return "na"
    for token in (class_attr or "").split():
        for level in ("good", "normal", "bad", "high"):
            if token == level or token.endswith(f"_{level}") or token.endswith(f"-{level}"):
                return level
    return "na"


def _parse_title_date(title: str) -> tuple[str | None, str | None]:
    """Return (display_label, iso_date) extracted from the widget title if present."""
    match = _TITLE_DATE_RE.search(title)
    if not match:
        return None, None
    raw_date = " ".join(match.group(1).split())
    try:
        parsed = datetime.strptime(raw_date, "%d %b %Y")
        return raw_date, parsed.strftime("%Y-%m-%d")
    except ValueError:
        return raw_date, None


def _extract_date_iso(class_attr: str | None) -> str | None:
    for token in (class_attr or "").split():
        match = _DATE_CLASS_RE.match(token)
        if match:
            return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    return None


def _parse_column_metric(col_node: LexborNode) -> MetricValue:
    txt_node = col_node.css_first(".value__txt")
    color_node = col_node.css_first(".value__color") or col_node.css_first(".icon")
    value = txt_node.text(strip=True) if txt_node is not None else "N/A"
    value = value or "N/A"
    class_attr = color_node.attributes.get("class") if color_node is not None else None
    severity = _extract_severity(class_attr, value)
    return MetricValue(value=value, severity=severity)


def parse_meteoagent_html(html: str) -> FlaresData:
    """Parse MeteoAgent widget HTML into structured solar flare, K-index, and Schumann data."""
    tree = LexborHTMLParser(html)

    title_node = tree.css_first(".widget-title")
    title = " ".join(title_node.text().split()) if title_node is not None else ""
    today_date_label, today_iso = _parse_title_date(title)

    today_metrics: list[TodayMetric] = []
    for item in tree.css(".widget-today__item"):
        name_node = item.css_first(".item__name")
        value_node = item.css_first(".item__value")
        if name_node is None or value_node is None:
            continue
        name = " ".join(name_node.text().split())
        value = " ".join(value_node.text().split()) or "N/A"
        severity = _extract_severity(value_node.attributes.get("class"), value)
        today_metrics.append(TodayMetric(name=name, value=value, severity=severity))

    raw_days: list[tuple[str, str | None, bool, MetricValue, MetricValue, MetricValue]] = []
    for day_node in tree.css(".widget-chart .day"):
        date_node = day_node.css_first(".date")
        date_label = " ".join(date_node.text().split()) if date_node is not None else ""
        day_class = day_node.attributes.get("class")
        date_iso = _extract_date_iso(day_class)
        class_tokens = set((day_class or "").split())
        explicit_today = bool(class_tokens & {"today", "is-today", "active"})

        cols = day_node.css(".colum")
        metrics = [_parse_column_metric(col) for col in cols[:3]]
        while len(metrics) < 3:
            metrics.append(MetricValue(value="N/A", severity="na"))

        raw_days.append((date_label, date_iso, explicit_today, metrics[0], metrics[1], metrics[2]))

    if not today_metrics and not raw_days:
        raise ValueError("No MeteoAgent widget data found in HTML")

    # Locate Today in the day sequence
    today_index: int | None = None
    for idx, (_, date_iso, explicit_today, _, _, _) in enumerate(raw_days):
        if explicit_today or (today_iso is not None and date_iso == today_iso):
            today_index = idx
            break

    if today_index is None and raw_days:
        # Fallback: last day with observed (non-N/A) solar flare or Schumann data
        for idx in range(len(raw_days) - 1, -1, -1):
            _, _, _, flare, _, schumann = raw_days[idx]
            if flare.value.upper() != "N/A" or schumann.value.upper() != "N/A":
                today_index = idx
                break
        if today_index is None:
            today_index = max(0, len(raw_days) - 3) if len(raw_days) >= 3 else len(raw_days) - 1

    days: list[DayForecast] = []
    for idx, (date_label, date_iso, _, flare, k_index, schumann) in enumerate(raw_days):
        is_today = today_index is not None and idx == today_index
        is_forecast = today_index is not None and idx > today_index
        days.append(
            DayForecast(
                date_label=date_label,
                date_iso=date_iso,
                solar_flare=flare,
                k_index=k_index,
                schumann=schumann,
                is_today=is_today,
                is_forecast=is_forecast,
            )
        )

    return FlaresData(
        title=title or "Solar Flares & Geomagnetic Forecast",
        today_date_label=today_date_label,
        today_metrics=today_metrics,
        days=days,
    )


@functools.lru_cache(maxsize=32)
def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = _BOLD_FONT_CANDIDATES if bold else _REGULAR_FONT_CANDIDATES
    for candidate in candidates:
        if os.path.isabs(candidate) and not os.path.exists(candidate):
            continue
        try:
            return ImageFont.truetype(candidate, size=size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _k_index_ratio(metric: MetricValue) -> float:
    """Normalize K-index (0..9) to a 0.08..1.0 bar height ratio."""
    try:
        numeric = float(metric.value.replace(",", "."))
    except ValueError:
        return 0.08
    return max(0.10, min(numeric, 9.0) / 9.0)


def _solar_flare_ratio(metric: MetricValue) -> float:
    """Normalize solar flare class (A/B/C/M/X) to a 0.08..1.0 bar height ratio."""
    val = metric.value.strip().upper()
    if val in ("", "N/A", "-"):
        return 0.07
    match = _FLARE_RE.match(val)
    if match:
        letter = match.group(1).upper()
        magnitude = min(float(match.group(2) or "1"), 9.9)
        frac = (magnitude - 1.0) / 9.0
        ranges = {
            "A": (0.12, 0.20),
            "B": (0.22, 0.32),
            "C": (0.36, 0.58),
            "M": (0.64, 0.84),
            "X": (0.88, 1.00),
        }
        low, high = ranges[letter]
        return low + max(0.0, min(frac, 1.0)) * (high - low)
    return {"good": 0.25, "normal": 0.50, "bad": 0.78, "high": 0.92}.get(metric.severity, 0.07)


def _schumann_ratio(metric: MetricValue) -> float:
    """Normalize Schumann resonance status to a 0.07..0.92 bar height ratio."""
    val = metric.value.strip().lower()
    if val in ("", "n/a", "-"):
        return 0.07
    if val in ("h", "high") or metric.severity == "high":
        return 0.88
    if val in ("b", "bad") or metric.severity == "bad":
        return 0.72
    if val in ("n", "normal", "m", "moderate") or metric.severity == "normal":
        return 0.48
    if val in ("g", "good", "l", "low") or metric.severity == "good":
        return 0.28
    return 0.25


def _draw_centered_text(
    draw: ImageDraw.ImageDraw,
    center_x: float,
    y: float,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, int, int],
) -> None:
    bbox = draw.textbbox((0, 0), text, font=font)
    text_w = bbox[2] - bbox[0]
    draw.text((center_x - text_w / 2, y), text, font=font, fill=fill)


def render_flares_card_bytes(data: FlaresData) -> bytes:
    """Render a crisp dark-mode 1600x620 PNG card from parsed FlaresData."""
    image = Image.new("RGB", (CARD_WIDTH, CARD_HEIGHT), _BG_COLOR)
    draw = ImageDraw.Draw(image)

    font_title = _load_font(26, bold=True)
    font_subtitle = _load_font(15, bold=False)
    font_card_label = _load_font(14, bold=True)
    font_card_value = _load_font(34, bold=True)
    font_pill = _load_font(12, bold=True)
    font_bar_val = _load_font(12, bold=True)
    font_date = _load_font(13, bold=True)
    font_axis = _load_font(12, bold=False)
    font_legend = _load_font(13, bold=False)
    font_legend_bold = _load_font(13, bold=True)

    # Outer frame
    draw.rounded_rectangle(
        (10, 10, CARD_WIDTH - 10, CARD_HEIGHT - 10),
        radius=18,
        fill=_BG_COLOR,
        outline=_BORDER_COLOR,
        width=2,
    )

    # Header bar
    draw.text((38, 26), "Solar Flares, Geomagnetic & Schumann Forecast", font=font_title, fill=_TEXT_PRIMARY)
    date_badge_text = f"{data.today_date_label} UTC" if data.today_date_label else "UTC"
    badge_bbox = draw.textbbox((0, 0), date_badge_text, font=font_subtitle)
    badge_w = (badge_bbox[2] - badge_bbox[0]) + 28
    badge_x0 = CARD_WIDTH - 38 - badge_w
    draw.rounded_rectangle(
        (badge_x0, 26, CARD_WIDTH - 38, 56),
        radius=12,
        fill=_CARD_COLOR,
        outline=_BORDER_COLOR,
        width=1,
    )
    _draw_centered_text(draw, badge_x0 + badge_w / 2, 32, date_badge_text, font_subtitle, _TEXT_SECONDARY)

    # Top summary cards (Solar Flare, K-Index, Schumann)
    summary_items = data.today_metrics[:3]
    if not summary_items:
        summary_items = [
            TodayMetric("Solar flare", "N/A", "na"),
            TodayMetric("K-Index", "N/A", "na"),
            TodayMetric("Schumann", "N/A", "na"),
        ]

    card_y0, card_y1 = 74, 158
    card_gap = 20
    total_w = CARD_WIDTH - 76
    card_w = (total_w - card_gap * (len(summary_items) - 1)) / len(summary_items)

    for idx, item in enumerate(summary_items):
        x0 = 38 + idx * (card_w + card_gap)
        x1 = x0 + card_w
        accent = _SEVERITY_COLORS.get(item.severity, _SEVERITY_COLORS["na"])
        pill_bg = _SEVERITY_BADGE_BG.get(item.severity, _SEVERITY_BADGE_BG["na"])
        pill_label = _SEVERITY_LABELS.get(item.severity, "N/A")

        draw.rounded_rectangle((x0, card_y0, x1, card_y1), radius=14, fill=_CARD_COLOR, outline=_BORDER_COLOR, width=1)
        # Left colored accent bar
        draw.rounded_rectangle((x0 + 12, card_y0 + 14, x0 + 18, card_y1 - 14), radius=3, fill=accent)

        # Label and value
        draw.text((x0 + 34, card_y0 + 14), item.name.upper(), font=font_card_label, fill=_TEXT_SECONDARY)
        draw.text((x0 + 34, card_y0 + 36), item.value, font=font_card_value, fill=accent)

        # Severity pill on the right
        p_bbox = draw.textbbox((0, 0), pill_label, font=font_pill)
        p_w = (p_bbox[2] - p_bbox[0]) + 24
        px1 = x1 - 18
        px0 = px1 - p_w
        draw.rounded_rectangle((px0, card_y0 + 28, px1, card_y0 + 56), radius=12, fill=pill_bg, outline=accent, width=1)
        _draw_centered_text(draw, (px0 + px1) / 2, card_y0 + 35, pill_label, font_pill, accent)

    # Main 14-day chart panel
    chart_x0, chart_y0 = 38, 174
    chart_x1, chart_y1 = CARD_WIDTH - 38, 552
    draw.rounded_rectangle(
        (chart_x0, chart_y0, chart_x1, chart_y1),
        radius=16,
        fill=_PANEL_COLOR,
        outline=_BORDER_COLOR,
        width=1,
    )

    visible_days = data.days[-DISPLAY_DAYS:] if data.days else []
    plot_left = chart_x0 + 54
    plot_right = chart_x1 - 18
    plot_top = chart_y0 + 46
    plot_bottom = chart_y1 - 54
    max_bar_h = plot_bottom - plot_top

    # Horizontal K-index reference gridlines
    for k_level in (2, 4, 5, 7, 9):
        gy = int(plot_bottom - (k_level / 9.0) * max_bar_h)
        line_color = (70, 38, 46) if k_level == 5 else _GRID_COLOR
        draw.line((plot_left, gy, plot_right, gy), fill=line_color, width=1)
        label = f"K{k_level}"
        draw.text((chart_x0 + 14, gy - 7), label, font=font_axis, fill=_TEXT_MUTED)

    # Baseline
    draw.line((plot_left, plot_bottom, plot_right, plot_bottom), fill=_BORDER_COLOR, width=2)

    if visible_days:
        col_w = (plot_right - plot_left) / len(visible_days)
        for i, day in enumerate(visible_days):
            cx0 = plot_left + i * col_w
            cx1 = cx0 + col_w
            center_x = (cx0 + cx1) / 2

            # Day column highlight (Today / Forecast)
            if day.is_today:
                draw.rounded_rectangle(
                    (cx0 + 3, chart_y0 + 10, cx1 - 3, chart_y1 - 10),
                    radius=12,
                    fill=_TODAY_BG,
                    outline=_TODAY_BORDER,
                    width=2,
                )
                # TODAY pill
                draw.rounded_rectangle(
                    (center_x - 30, chart_y0 + 16, center_x + 30, chart_y0 + 35),
                    radius=8,
                    fill=_TODAY_BORDER,
                )
                _draw_centered_text(draw, center_x, chart_y0 + 19, "TODAY", font_pill, _BG_COLOR)
            elif day.is_forecast:
                draw.rounded_rectangle(
                    (cx0 + 3, chart_y0 + 10, cx1 - 3, chart_y1 - 10),
                    radius=10,
                    fill=_FORECAST_BG,
                    outline=_BORDER_COLOR,
                    width=1,
                )
                _draw_centered_text(draw, center_x, chart_y0 + 18, "FCST", font_pill, _TEXT_MUTED)

            # Three bars per day: Solar Flare (left), K-Index (center), Schumann (right)
            bar_specs = [
                (day.solar_flare, _solar_flare_ratio(day.solar_flare), 20, "F"),
                (day.k_index, _k_index_ratio(day.k_index), 24, "K"),
                (day.schumann, _schumann_ratio(day.schumann), 20, "S"),
            ]
            bar_gap = 6
            group_w = sum(spec[2] for spec in bar_specs) + bar_gap * (len(bar_specs) - 1)
            bx = center_x - group_w / 2

            for metric, ratio, bw, short_tag in bar_specs:
                bar_h = max(14, int(ratio * max_bar_h))
                by0 = plot_bottom - bar_h
                color = _SEVERITY_COLORS.get(metric.severity, _SEVERITY_COLORS["na"])
                draw.rounded_rectangle(
                    (bx, by0, bx + bw, plot_bottom),
                    radius=5,
                    fill=color,
                )

                val_label = "–" if metric.value.upper() == "N/A" else metric.value
                val_fill = _TEXT_MUTED if val_label == "–" else _TEXT_PRIMARY
                _draw_centered_text(draw, bx + bw / 2, by0 - 17, val_label, font_bar_val, val_fill)
                _draw_centered_text(draw, bx + bw / 2, plot_bottom + 5, short_tag, font_axis, _TEXT_MUTED)
                bx += bw + bar_gap

            date_fill = _TODAY_BORDER if day.is_today else (_TEXT_SECONDARY if day.is_forecast else _TEXT_PRIMARY)
            _draw_centered_text(draw, center_x, plot_bottom + 24, day.date_label, font_date, date_fill)

    # Footer legend
    footer_y = 572
    draw.text(
        (42, footer_y),
        "Bars per day:  F = Solar Flare   |   K = K-Index (0–9)   |   S = Schumann Resonance",
        font=font_legend,
        fill=_TEXT_SECONDARY,
    )

    legend_items = [
        ("Low / Good", _SEVERITY_COLORS["good"]),
        ("Moderate", _SEVERITY_COLORS["normal"]),
        ("Storm / Bad", _SEVERITY_COLORS["bad"]),
        ("High", _SEVERITY_COLORS["high"]),
        ("N/A", _SEVERITY_COLORS["na"]),
    ]
    lx = CARD_WIDTH - 42
    for label, color in reversed(legend_items):
        bbox = draw.textbbox((0, 0), label, font=font_legend_bold)
        tw = bbox[2] - bbox[0]
        lx -= tw
        draw.text((lx, footer_y), label, font=font_legend_bold, fill=_TEXT_SECONDARY)
        lx -= 18
        draw.ellipse((lx, footer_y + 3, lx + 11, footer_y + 14), fill=color)
        lx -= 20

    buf = io.BytesIO()
    image.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


async def fetch_and_render_flares_card() -> bytes:
    """Fetch live MeteoAgent widget HTML and render the forecast PNG card in memory."""
    client = get_http_client()
    response = await client.get(METEOAGENT_WIDGET_URL, headers=_WIDGET_HEADERS, timeout=15.0)
    response.raise_for_status()
    data = parse_meteoagent_html(response.text)
    return await asyncio.to_thread(render_flares_card_bytes, data)
