from datetime import date, datetime

from hike_planner.safety import card_alerts, season_alerts
from hike_planner.tools import closures
from hike_planner.tools.weather import DayForecast
from hike_planner.web.views import weather_alerts


def forecast(**overrides) -> DayForecast:
    values = {
        "day": date(2026, 12, 19),
        "elevation_m": 1500,
        "sunrise": datetime(2026, 12, 19, 8, 7),
        "sunset": datetime(2026, 12, 19, 16, 36),
        "min_temp_c": -2,
        "max_temp_c": 4,
        "max_rain_chance_pct": 10,
        "total_precipitation_mm": 0,
        "max_gusts_kmh": 20,
        "snow_depth_cm": 0,
        "min_freezing_level_m": 2500,
        "conditions": ["sunny"],
    }
    return DayForecast(**(values | overrides))


def test_a_fine_day_has_no_alerts():
    assert weather_alerts(forecast(), 1500) == []


def test_deep_snow_warns_and_names_the_highest_point():
    [alert] = weather_alerts(forecast(snow_depth_cm=35), 1500)
    assert alert["level"] == "warn"
    assert "35 cm" in alert["text"] and "1500 m" in alert["text"]


def test_a_little_snow_is_a_note_about_ice():
    [alert] = weather_alerts(forecast(snow_depth_cm=3), 1500)
    assert alert["level"] == "info" and "icy" in alert["text"]


def test_fresh_snow_only_when_it_snows_below_the_top():
    assert weather_alerts(forecast(min_freezing_level_m=1200), 1500) == []
    [alert] = weather_alerts(forecast(min_freezing_level_m=1200, total_precipitation_mm=4), 1500)
    assert "1200 m" in alert["text"]


def test_wind_and_rain_add_up():
    alerts = weather_alerts(
        forecast(max_gusts_kmh=75, total_precipitation_mm=12, max_rain_chance_pct=90), 1500
    )
    assert [a["level"] for a in alerts] == ["warn", "info"]


def test_closure_attributes_become_plain_fields():
    c = closures.closure_json(
        {
            "sperrungen_type": "closed_way",
            "title_en": "Brücke Mühlau",
            "reason_en": "Structure removed or closed",
            "duration_en": "until further notice",
            "abstract_en": "Walk to Lütisburg and take the bus.",
            "url1_link_en": None,
        }
    )
    assert c == {
        "kind": "closure",
        "title": "Brücke Mühlau",
        "reason": "Structure removed or closed",
        "duration": "until further notice",
        "details": "Walk to Lütisburg and take the bus.",
        "url": None,
    }
    assert closures.closure_json({"sperrungen_type": "detour"})["kind"] == "diversion"


def test_no_track_no_lookup():
    assert closures.along([(47.0, 8.0)]) == []


def test_gpx_has_one_point_per_profile_point_and_escapes_the_name():
    from hike_planner.web.views import gpx_filename, to_gpx

    gpx = to_gpx("Rhein & Thur", [[0, 400, 47.1, 8.5], [1.2, 450, 47.11, 8.51]])
    assert gpx.count("<trkpt") == 2
    assert '<trkpt lat="47.11" lon="8.51"><ele>450</ele></trkpt>' in gpx
    assert "Rhein &amp; Thur" in gpx
    assert (
        gpx_filename("Zürichsee-Rundweg (Rapperswil SG - Stäfa)")
        == "zurichsee-rundweg-rapperswil-sg-stafa.gpx"
    )


def test_closures_use_the_visitors_language_with_fallbacks():
    a = {"sperrungen_type": "detour", "title_de": "Brücke", "title_fr": "Pont", "reason_de": "Bau"}
    assert closures.closure_json(a, "fr")["title"] == "Pont"
    assert closures.closure_json(a, "it")["title"] == "Brücke"  # no Italian, no English: German
    assert closures.closure_json(a, "xx")["reason"] == "Bau"


def test_alerts_carry_their_numbers_for_the_page():
    [alert] = weather_alerts(forecast(snow_depth_cm=35), 1500.4)
    assert (alert["kind"], alert["cm"], alert["top_m"]) == ("deep_snow", 35, 1500)


def test_closure_lines_become_short_lat_lon_paths():
    line = {"type": "LineString", "coordinates": [[2600000 + i, 1200000, 500] for i in range(1000)]}
    path = closures._path(line)
    assert len(path) <= closures.MAX_PATH_POINTS
    assert 46.9 < path[0][0] < 47.0 and 7.4 < path[0][1] < 7.5  # Bern, as [lat, lon]
    assert closures._path({"type": "Point", "coordinates": [2600000, 1200000]}) == []


def test_alpine_trail_and_winter_height_warn_without_a_forecast():
    route = {"max_alt_m": 2600, "trails": {"1": 8000, "2": 1500}}
    kinds = [a["kind"] for a in card_alerts(route, date(2027, 1, 10))]
    assert kinds == ["alpine", "season_snow"]
    assert [a["kind"] for a in season_alerts(route, date(2027, 1, 10))] == ["season_snow"]
    assert season_alerts(route, date(2027, 8, 10)) == []
    assert season_alerts({"max_alt_m": 900}, date(2027, 1, 10)) == []
