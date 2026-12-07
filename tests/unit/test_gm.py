from modules.geomagnetic import GeomagneticData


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
