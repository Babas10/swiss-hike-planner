"""Weather, snow and daylight for a point and a day, via Open-Meteo (CC BY 4.0).

Free, no API key, forecasts up to 16 days. The `elevation` parameter adjusts the
forecast to a given altitude, so a route can be checked at its highest point.
Like the train tool, the agent only sees a short summary.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from hike_planner.http import cached_json

API = "https://api.open-meteo.com/v1/forecast"
FORECAST_DAYS = 16
CACHE_S = 3600
HOURLY = [
    "temperature_2m",
    "precipitation_probability",
    "precipitation",
    "weather_code",
    "wind_gusts_10m",
    "snow_depth",
    "freezing_level_height",
]

# WMO weather codes, grouped coarsely: the agent needs "rain or not", not 28 nuances.
WEATHER = {
    0: "clear",
    1: "mostly clear",
    2: "partly cloudy",
    3: "overcast",
    45: "fog",
    48: "fog",
    **dict.fromkeys((51, 53, 55, 56, 57), "drizzle"),
    **dict.fromkeys((61, 63, 65, 66, 67, 80, 81, 82), "rain"),
    **dict.fromkeys((71, 73, 75, 77, 85, 86), "snow"),
    **dict.fromkeys((95, 96, 99), "thunderstorm"),
}


class ForecastUnavailable(ValueError):
    """The requested day is in the past or beyond the forecast horizon."""


@dataclass
class DayForecast:
    day: date
    elevation_m: float
    sunrise: datetime
    sunset: datetime
    min_temp_c: float
    max_temp_c: float
    max_rain_chance_pct: int
    total_precipitation_mm: float
    max_gusts_kmh: float
    snow_depth_cm: int
    min_freezing_level_m: int
    conditions: list[str]  # distinct conditions over the hiking hours, in order

    def summary(self) -> str:
        return (
            f"{self.day:%a %d.%m} at {self.elevation_m:.0f} m: "
            f"sunrise {self.sunrise:%H:%M}, sunset {self.sunset:%H:%M}. "
            f"{', '.join(self.conditions)}; {self.min_temp_c:.0f} to {self.max_temp_c:.0f} °C, "
            f"precipitation chance up to {self.max_rain_chance_pct}%, "
            f"{self.total_precipitation_mm:.1f} mm precipitation, "
            f"gusts up to {self.max_gusts_kmh:.0f} km/h. "
            f"Snow on the ground about {self.snow_depth_cm} cm, "
            f"freezing level down to {self.min_freezing_level_m} m."
        )


def forecast(
    lat: float,
    lon: float,
    day: date,
    *,
    elevation_m: float | None = None,
    from_hour: int = 8,
    to_hour: int = 18,
    today: date | None = None,
) -> DayForecast:
    """Forecast for `day` between `from_hour` and `to_hour` local time."""
    raw = _raw(lat, lon, day, elevation_m, today)
    return parse_forecast(raw, day, from_hour, to_hour)


def temperatures(
    lat: float, lon: float, day: date, *, elevation_m: float, today: date | None = None
) -> tuple[list[tuple[int, float]], datetime]:
    """(hour, °C) for every hour of `day` at `elevation_m`, and the sunrise: when the snow
    froze overnight and when it warms up (see avalanche.timing)."""
    raw = _raw(lat, lon, day, elevation_m, today)
    hourly = raw["hourly"]
    temps = [
        (datetime.fromisoformat(stamp).hour, value)
        for stamp, value in zip(hourly["time"], hourly["temperature_2m"], strict=True)
        if value is not None
    ]
    return temps, datetime.fromisoformat(raw["daily"]["sunrise"][0])


def _raw(lat: float, lon: float, day: date, elevation_m: float | None, today: date | None) -> dict:
    today = today or date.today()
    if not today <= day < today + timedelta(days=FORECAST_DAYS):
        raise ForecastUnavailable(
            f"No forecast for {day}: only today to {today + timedelta(days=FORECAST_DAYS - 1)}."
        )
    params = {
        "latitude": f"{lat:.4f}",
        "longitude": f"{lon:.4f}",
        "hourly": ",".join(HOURLY),
        "daily": "sunrise,sunset",
        "timezone": "Europe/Zurich",
        "start_date": day.isoformat(),
        "end_date": day.isoformat(),
    }
    if elevation_m is not None:
        params["elevation"] = f"{elevation_m:.0f}"
    return cached_json("open-meteo", "GET", API, params=params, max_age_s=CACHE_S)


def parse_forecast(raw: dict, day: date, from_hour: int = 8, to_hour: int = 18) -> DayForecast:
    hourly = raw["hourly"]
    hours = [
        i
        for i, stamp in enumerate(hourly["time"])
        if from_hour <= datetime.fromisoformat(stamp).hour <= to_hour
    ]

    def values(name: str) -> list[float]:
        return [hourly[name][i] for i in hours if hourly[name][i] is not None]

    temps = values("temperature_2m")
    if not temps:
        raise ForecastUnavailable(f"The weather service returned no data for {day}.")

    conditions: list[str] = []
    for code in values("weather_code"):
        label = WEATHER.get(int(code), "unknown")
        if label not in conditions:
            conditions.append(label)

    return DayForecast(
        day=day,
        elevation_m=raw["elevation"],
        sunrise=datetime.fromisoformat(raw["daily"]["sunrise"][0]),
        sunset=datetime.fromisoformat(raw["daily"]["sunset"][0]),
        min_temp_c=min(temps),
        max_temp_c=max(temps),
        max_rain_chance_pct=int(max(values("precipitation_probability"), default=0)),
        total_precipitation_mm=sum(values("precipitation")),
        max_gusts_kmh=max(values("wind_gusts_10m"), default=0.0),
        snow_depth_cm=round(max(values("snow_depth"), default=0.0) * 100),
        min_freezing_level_m=round(min(values("freezing_level_height"), default=0.0)),
        conditions=conditions,
    )
