import json
from pathlib import Path

import pytest

from hike_planner.tools import trains

FIXTURE = Path(__file__).parent / "fixtures" / "connection_zurich_elm.json"


@pytest.fixture
def connection() -> trains.Connection:
    raw = json.loads(FIXTURE.read_text())["connections"][0]
    return trains.parse_connection(raw)


def test_parses_times_duration_and_transfers(connection):
    assert connection.departure.strftime("%Y-%m-%d %H:%M") == "2026-12-12 08:12"
    assert connection.arrival.strftime("%H:%M") == "09:50"
    assert connection.duration_min == 98
    assert connection.transfers == 2


def test_legs_include_lines_and_the_walk_between_stops(connection):
    assert [leg.line for leg in connection.legs] == ["IR35", "S6", "walk", "B541"]
    assert connection.legs[-1].to_stop == "Elm, Dorf"


def test_summary_is_short_and_readable(connection):
    summary = connection.summary()
    assert summary.splitlines()[0] == "Sat 12.12 08:12 -> 09:50 (98 min, 2 changes)"
    assert "  B541 Schwanden GL, Bahnhof 09:28 -> Elm, Dorf 09:50" in summary
    assert len(summary) < 400  # what the agent sees, so keep it small


@pytest.mark.parametrize(
    ("raw", "minutes"), [("00d01:38:00", 98), ("00d00:05:00", 5), ("01d00:00:00", 1440)]
)
def test_duration_parsing(raw, minutes):
    assert trains._duration_min(raw) == minutes


def test_legs_carry_stop_coordinates_for_the_map(connection):
    train, walk = connection.legs[0], connection.legs[2]
    assert len(train.path) == 6  # every stop between Zürich HB and Ziegelbrücke
    assert train.path[0] == pytest.approx((47.378, 8.540), abs=1e-3)
    assert len(walk.path) == 2  # a walk only has its two ends


def test_travel_times_are_compared_on_the_next_saturday():
    from datetime import date

    assert trains.reference_day(date(2026, 12, 6)) == date(2026, 12, 12)  # Sunday
    assert trains.reference_day(date(2026, 12, 12)) == date(2026, 12, 19)  # Saturday
