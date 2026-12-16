"""Ski tours: reading the routes, the terrain analysis, the bulletin and the advice."""

import json
import struct
from datetime import date, datetime

import numpy as np
import pytest

from hike_planner import safety
from hike_planner.ski import terrain, tours
from hike_planner.tools import avalanche

# ------------------------------------------------------------------ reading the routes


def _gpkg_multiline(lines: list[list[tuple[float, float]]]) -> bytes:
    """A GeoPackage geometry blob: the 8-byte header without envelope, then WKB (Z values)."""
    wkb = struct.pack("<BII", 1, 1005, len(lines))
    for line in lines:
        wkb += struct.pack("<BII", 1, 1002, len(line))
        for x, y in line:
            wkb += struct.pack("<ddd", x, y, 0.0)
    return b"GP\x00\x01" + struct.pack("<i", 2056) + wkb


def test_lines_are_read_from_a_geopackage_blob():
    blob = _gpkg_multiline([[(1, 2), (3, 4)], [(5, 6), (7, 8), (9, 10)]])
    assert tours.lines_from_gpkg(blob) == [[(1, 2), (3, 4)], [(5, 6), (7, 8), (9, 10)]]


def test_pieces_are_chained_end_to_end_not_in_file_order():
    # The second piece in the file is the far one; the third continues the first, reversed.
    pieces = [[(0, 0), (100, 0)], [(500, 0), (600, 0)], [(300, 0), (110, 0)]]
    assert tours.chain(pieces) == [(0, 0), (100, 0), (110, 0), (300, 0), (500, 0), (600, 0)]


@pytest.mark.parametrize(
    ("grade", "rank"), [("L", 0), ("WS-", 0.7), ("WS", 1), ("ZS+", 2.3), ("S", 3), ("?", None)]
)
def test_sac_grades_become_comparable_numbers(grade, rank):
    assert tours.grade_rank(grade) == pytest.approx(rank) if rank is not None else rank is None


# ------------------------------------------------------------------ terrain


def test_resampling_jumps_gaps_between_pieces():
    points = [(0, 0), (100, 0), (1000, 0), (1040, 0)]  # 100 m, a 900 m jump, 40 m
    out = terrain.resample(points, step_m=20)
    xs = [round(p[0]) for p in out]
    assert xs[:6] == [0, 20, 40, 60, 80, 100]
    assert 500 not in xs  # nothing sampled inside the jump
    assert xs[-3:] == [1000, 1020, 1040]


def test_opening_drops_thin_steep_lines_and_keeps_open_slopes():
    grid = np.zeros((30, 30), np.uint8)
    grid[5, :] = 5  # a one-pixel cliff band
    grid[15:25, 10:20] = 2  # a 10 x 10 pixel slope of 35-40°
    opened = terrain.open_slopes(grid)
    assert opened[5].max() == 0
    assert (opened[15:25, 10:20] == 2).all()


def test_aspect_is_the_downhill_direction():
    rows, cols = np.mgrid[0:10, 0:10].astype(np.float32)
    falls_to_east = 1000 - cols * 10
    falls_to_south = 1000 - rows * 10
    assert terrain.aspect_of(falls_to_east, 5, 5) == "E"
    assert terrain.aspect_of(falls_to_south, 5, 5) == "S"


def test_consecutive_steep_samples_make_sections():
    def sample(km, on, above=0, alt=2000.0):
        return terrain.Sample(km, alt, 46.5, 8.0, on, above, "N" if on or above else None)

    samples = [sample(0.00, 0), sample(0.02, 2), sample(0.04, 3), sample(0.06, 2), sample(0.08, 0)]
    samples += [sample(0.10, 1), sample(0.12, 0)]  # 20 m: too short to count
    samples += [sample(0.14, 0, 1), sample(0.16, 0, 1), sample(0.18, 0, 1), sample(0.20, 0)]
    first, second = terrain.sections(samples)
    # 35-40° held for 60 m; the single 40-45° sample is not a 40° slope.
    assert (first.from_km, first.to_km, first.steepest, first.on_track) == (0.02, 0.06, 2, True)
    assert (second.steepest, second.on_track, second.steepest_on_track) == (1, False, 0)


def test_a_class_counts_only_when_held_for_60_m():
    assert terrain.held_class([5, 0, 2, 2, 2, 0]) == 2
    assert terrain.held_class([1, 1, 4, 4, 4, 1]) == 4
    assert terrain.held_class([3, 0, 3, 0]) == 0


# ------------------------------------------------------------------ the bulletin


def _bulletin_feature(level: str, problems: list[dict], periods=("all_day",)) -> dict:
    ring = [[5.9, 45.8], [10.5, 45.8], [10.5, 47.9], [5.9, 47.9], [5.9, 45.8]]
    return {
        "type": "Feature",
        "geometry": {"type": "Polygon", "coordinates": [ring]},
        "properties": {
            "regions": [{"regionID": "CH-0000", "name": "Everywhere"}],
            "validTime": {"startTime": "2027-01-14T16:00:00Z", "endTime": "2027-01-15T16:00:00Z"},
            "dangerRatings": [
                {
                    "mainValue": level,
                    "validTimePeriod": p,
                    "customData": {"CH": {"subdivision": "plus"}},
                }
                for p in periods
            ],
            "avalancheProblems": problems,
        },
    }


WIND_SLAB_NORTH = {
    "problemType": "wind_slab",
    "dangerRatingValue": "considerable",
    "validTimePeriod": "all_day",
    "aspects": ["NW", "N", "NE"],
    "elevation": {"lowerBound": "2200"},
}


@pytest.fixture
def bulletin_file(tmp_path, monkeypatch):
    def write(feature: dict):
        path = tmp_path / "bulletin.json"
        path.write_text(json.dumps({"type": "FeatureCollection", "features": [feature]}))
        monkeypatch.setenv(avalanche.FIXTURE_ENV, str(path))

    return write


def test_the_bulletin_is_found_for_a_point_and_a_day(bulletin_file):
    bulletin_file(_bulletin_feature("considerable", [WIND_SLAB_NORTH]))
    b = avalanche.for_point(46.6, 8.0, date(2027, 1, 15))
    assert (b.region, b.level, b.subdivision, b.level_text) == (
        "Everywhere",
        3,
        "+",
        "3+ (considerable)",
    )
    assert b.problems[0].aspects == ["NW", "N", "NE"] and b.problems[0].lower_m == 2200
    assert avalanche.for_point(46.6, 8.0, date(2027, 1, 16)) is None  # not covered yet
    assert avalanche.for_point(52.0, 8.0, date(2027, 1, 15)) is None  # outside every region


def _section(steepest, aspect, low, high, on_track=True):
    return {
        "from_km": 1.0,
        "to_km": 1.2,
        "steepest": steepest,
        "on_track": on_track,
        "aspect": aspect,
        "min_alt_m": low,
        "max_alt_m": high,
    }


def _bulletin(level: int, problems: list[avalanche.Problem]) -> avalanche.Bulletin:
    t = datetime(2027, 1, 15)
    return avalanche.Bulletin("CH-0000", "Everywhere", level, "", t, t, problems)


NORTH_HIGH = avalanche.Problem("wind_slab", 3, ["NW", "N", "NE"], 2200, None, "all_day")


def test_considerable_flags_35_degrees_in_the_core_zone_only():
    sections = [
        _section(2, "N", 2300, 2400),  # 35-40° north, high: core zone, over 35°
        _section(2, "S", 2300, 2400),  # same steepness facing south: outside the core zone
        _section(1, "N", 2300, 2400),  # 30-35° in the core zone: within the rule
        _section(2, "N", 1800, 1900),  # below the core zone
    ]
    a = avalanche.assess(sections, _bulletin(3, [NORTH_HIGH]))
    assert [(m.in_core, m.over_limit) for m in a.matches] == [
        (True, True),
        (False, False),
        (True, False),
        (False, False),
    ]
    assert a.verdict == "over_limit"


def test_considerable_also_flags_40_degrees_anywhere():
    a = avalanche.assess([_section(3, "S", 1500, 1600)], _bulletin(3, [NORTH_HIGH]))
    assert a.verdict == "over_limit"


def test_high_danger_flags_any_30_degree_slope_even_above_the_track():
    a = avalanche.assess([_section(1, "S", 1500, 1600, on_track=False)], _bulletin(4, []))
    assert a.verdict == "over_limit"


def test_moderate_danger_allows_35_degrees_in_the_core_zone():
    a = avalanche.assess([_section(2, "N", 2300, 2400)], _bulletin(2, [NORTH_HIGH]))
    assert a.verdict == "within_rule" and a.in_core


def test_gliding_snow_does_not_make_a_core_zone():
    glide = avalanche.Problem("gliding_snow", 2, [], None, None, "all_day")
    a = avalanche.assess([_section(3, "S", 2000, 2100)], _bulletin(2, [glide]))
    assert a.verdict == "within_rule" and not a.in_core


def test_without_a_bulletin_nothing_is_judged():
    a = avalanche.assess([_section(5, "N", 2300, 2400)], None)
    assert a.verdict == "no_bulletin" and "none covers this day" in a.text()


def test_the_card_says_the_tour_is_over_the_rule(bulletin_file):
    bulletin_file(_bulletin_feature("considerable", [WIND_SLAB_NORTH]))
    route = {
        "kind": "ski",
        "top_lat": 46.6,
        "top_lon": 8.0,
        "sections": [_section(2, "N", 2300, 2400)],
        "wildlife": [{"name": "Wildruhezone X", "binding": True, "period": "01.12. - 30.04."}],
    }
    kinds = [a["kind"] for a in safety.card_alerts(route, date(2027, 1, 15))]
    assert kinds == ["avalanche_level", "avalanche_over", "wildlife"]


# ------------------------------------------------------------------ when to go


def test_a_wet_snow_day_says_when_to_be_off_the_sunny_slopes():
    wet = avalanche.Problem("wet_snow", 2, ["E", "S", "W"], None, None, "later")
    temps = [(h, -4.0) for h in range(10)] + [(h, 2.0) for h in range(10, 24)]
    timing = avalanche.timing(_bulletin(2, [wet]), temps, datetime(2027, 3, 20, 6, 30), 2400)
    (alert,) = timing.alerts()
    assert alert["kind"] == "thaw" and alert["start"] == "06:00" and alert["thaw"] == "10:00"


def test_no_frost_overnight_is_a_warning_on_its_own():
    temps = [(h, 1.0) for h in range(24)]
    timing = avalanche.timing(_bulletin(2, []), temps, datetime(2027, 3, 20, 6, 30), 2400)
    assert [a["kind"] for a in timing.alerts()] == ["no_refreeze"]


def test_dry_slabs_are_not_helped_by_an_early_start():
    temps = [(h, -8.0) for h in range(24)]
    timing = avalanche.timing(_bulletin(3, [NORTH_HIGH]), temps, datetime(2027, 1, 15, 8), 2400)
    assert [a["kind"] for a in timing.alerts()] == ["dry_slab_all_day"]


def test_the_warming_is_taken_at_the_highest_steep_sunny_slope():
    sections = [_section(2, "N", 2500, 2700), _section(1, "SE", 2100, 2300)]
    assert avalanche.timing_elevation(sections, 2900) == 2300
    assert avalanche.timing_elevation([_section(2, "N", 2500, 2700)], 2900) == 2900


def test_a_route_without_a_time_gets_the_sac_estimate():
    # 4 km and 800 m up: 4 + 8 = 12 effort kilometres, 3 hours at 4 an hour.
    assert tours.uphill_minutes(4.0, 800) == 180


def test_a_region_without_a_rating_has_no_bulletin(tmp_path, monkeypatch):
    feature = _bulletin_feature("considerable", [WIND_SLAB_NORTH])
    feature["properties"] = {"fill": None, "regions": [{"regionID": "CH-6131", "name": "Lugano"}]}
    path = tmp_path / "bulletin.json"
    path.write_text(json.dumps({"type": "FeatureCollection", "features": [feature]}))
    monkeypatch.setenv(avalanche.FIXTURE_ENV, str(path))
    assert avalanche.for_point(46.6, 8.0, date(2027, 1, 15)) is None


def test_two_lines_to_one_summit_meet_at_the_top():
    up = [(0, 0), (500, 500), (1000, 1000)]  # valley at (0, 0), summit at (1000, 1000)
    down = [(2000, 0), (1500, 500), (1010, 1000)]  # drawn from its valley end
    assert tours.valley_ends(up, down) == ((0, 0), (2000, 0))
    assert tours.valley_ends(up[::-1], down[::-1]) == ((0, 0), (2000, 0))


@pytest.mark.parametrize(
    ("descent", "words"),
    [
        ({"kind": "same_way"}, "the same way"),
        ({"kind": "other_line", "name": "Abfahrt nach Jenaz"}, "traverse"),
        ({"kind": "elsewhere"}, "not drawn"),
    ],
)
def test_each_tour_says_how_it_comes_down(descent, words):
    r = {"descent": descent, "descent_m": 1600, "end_alt_m": 722}
    assert words in tours.descent_text(r)


def test_a_descent_elsewhere_is_a_warning_on_the_card():
    route = {"descent": {"kind": "elsewhere"}, "descent_m": 1300, "sections": [], "wildlife": []}
    kinds = [a["kind"] for a in safety.ski_alerts(route, avalanche.assess([], None))]
    assert "ski_down_elsewhere" in kinds
