import json
from datetime import date
from pathlib import Path

import pytest

from hike_planner.tools import weather

FIXTURE = Path(__file__).parent / "fixtures" / "forecast_richetlipass.json"
DAY = date(2026, 12, 12)


@pytest.fixture
def raw() -> dict:
    return json.loads(FIXTURE.read_text())


def test_parses_daylight_and_hiking_hours(raw):
    day = weather.parse_forecast(raw, DAY)
    assert day.elevation_m == 2261
    assert f"{day.sunrise:%H:%M}" == "07:59"
    assert f"{day.sunset:%H:%M}" == "16:34"
    assert day.min_temp_c <= day.max_temp_c < 0  # December on a 2261 m pass


def test_snow_depth_is_reported_in_cm(raw):
    assert weather.parse_forecast(raw, DAY).snow_depth_cm > 50


def test_summary_is_one_short_paragraph(raw):
    summary = weather.parse_forecast(raw, DAY).summary()
    assert summary.startswith("Sat 12.12 at 2261 m: sunrise 07:59, sunset 16:34.")
    assert "Snow on the ground about" in summary
    assert "\n" not in summary and len(summary) < 300


def test_hours_outside_the_window_are_ignored(raw):
    raw["hourly"]["temperature_2m"][3] = 40.0  # 03:00, before the hike
    assert weather.parse_forecast(raw, DAY).max_temp_c < 40


def test_days_outside_the_forecast_horizon_are_refused():
    today = date(2026, 12, 6)
    with pytest.raises(weather.ForecastUnavailable):
        weather.forecast(46.9, 9.1, date(2026, 12, 5), today=today)
    with pytest.raises(weather.ForecastUnavailable):
        weather.forecast(46.9, 9.1, date(2026, 12, 22), today=today)


def test_missing_model_data_is_reported_not_crashing(raw):
    raw["hourly"]["temperature_2m"] = [None] * len(raw["hourly"]["temperature_2m"])
    with pytest.raises(weather.ForecastUnavailable):
        weather.parse_forecast(raw, DAY)
