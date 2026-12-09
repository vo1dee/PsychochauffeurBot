from unittest.mock import patch

import httpx
import pytest

from modules.geomagnetic import METEOFOR_URL, GeomagneticAPI, GeomagneticData


def _sample_data() -> GeomagneticData:
    data = GeomagneticData()
    data.current_value = 3
    data.current_description = "Зараз невеликі збурення"
    data.forecast = [
        {"date": "20.03", "time": "00:00", "value": 2},
        {"date": "20.03", "time": "03:00", "value": 4},
        {"date": "21.03", "time": "00:00", "value": 5},
        {"date": "21.03", "time": "03:00", "value": 5},
    ]
    return data


_SAMPLE_METEOFOR_HTML = """
<html><body>
  <div class="gm-current">
    <div class="value">4</div>
    <div class="description">Невеликі збурення</div>
  </div>
  <div class="gm-wrap">
    <div class="time">00:00</div>
    <div class="time">12:00</div>
    <div class="date">20.03</div>
    <div class="date">21.03</div>
    <div class="value is-past">2</div>
    <div class="value is-past">3</div>
    <div class="value is-past">3</div>
    <div class="value">5</div>
    <div class="value">6</div>
    <div class="value">4</div>
  </div>
  <div class="legend-gm">
    <div class="legend-item">
      <div class="legend-icon">4</div>
      <div class="legend-description">Невеликі збурення</div>
    </div>
    <div class="legend-item">
      <div class="legend-icon">5</div>
      <div class="legend-description">Слабка буря</div>
    </div>
  </div>
</body></html>
"""


def test_geomagnetic_data():
    """Formatting geomagnetic data: current state plus today's and tomorrow's averages."""
    message = _sample_data().format_message()

    assert message.splitlines() == [
        "🧲 Геомагнітна активність у Києві:",
        "Поточний стан: 3 \\- Зараз невеликі збурення",
        "Середнє сьогодні: 3 \\- Невеликі збурення",
        "Середнє завтра: 5 \\- Слабка буря",
    ]


def test_geomagnetic_data_missing():
    """Without data the message says it could not be fetched."""
    assert GeomagneticData().format_message() == "Не вдалося отримати дані про геомагнітну активність\\."


@pytest.mark.asyncio
async def test_fetch_geomagnetic_data_parses_meteofor_and_caches():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert str(request.url) == METEOFOR_URL
        return httpx.Response(200, text=_SAMPLE_METEOFOR_HTML)

    api = GeomagneticAPI()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as fake_client:
        with patch("modules.geomagnetic.get_http_client", return_value=fake_client):
            data = await api.fetch_geomagnetic_data()
            cached = await api.fetch_geomagnetic_data()

    assert calls == 1
    assert data is not None
    assert cached is data
    assert data.current_value == 4
    assert data.current_description == "Невеликі збурення"
    assert data.forecast == [
        {"date": "20.03", "time": "00:00", "value": 3, "isPast": True},
        {"date": "20.03", "time": "12:00", "value": 5, "isPast": False},
        {"date": "21.03", "time": "00:00", "value": 6, "isPast": False},
        {"date": "21.03", "time": "12:00", "value": 4, "isPast": False},
    ]
    assert data.legend == {"4": "Невеликі збурення", "5": "Слабка буря"}


@pytest.mark.asyncio
async def test_fetch_geomagnetic_data_returns_none_on_http_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="server error")

    api = GeomagneticAPI()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as fake_client:
        with patch("modules.geomagnetic.get_http_client", return_value=fake_client):
            assert await api.fetch_geomagnetic_data() is None
