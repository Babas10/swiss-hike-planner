import pytest

from hike_planner import geo


def test_lv95_to_wgs84_bern_reference_point():
    # Old observatory in Bern, the origin of the Swiss grid.
    lat, lon = geo.lv95_to_wgs84(2_600_000, 1_200_000)
    assert lat == pytest.approx(46.95108, abs=1e-4)
    assert lon == pytest.approx(7.43864, abs=1e-4)


def test_sample_keeps_endpoints_and_size():
    points = [(float(i), 0.0) for i in range(1000)]
    picked = geo.sample(points, 50)
    assert len(picked) == 50
    assert picked[0] == points[0]
    assert picked[-1] == points[-1]


def test_sample_returns_short_lists_unchanged():
    points = [(0.0, 0.0), (1.0, 1.0)]
    assert geo.sample(points, 50) == points


def test_elevation_stats():
    stats = geo.elevation_stats([500, 700, 600, 900])
    assert stats == {"ascent_m": 500, "descent_m": 100, "min_alt_m": 500, "max_alt_m": 900}


def test_hiking_time_flat():
    # Tobler on the flat: 6 * exp(-0.175) = 5.04 km/h -> 10 km in ~119 min
    assert geo.hiking_time_min([(0, 500), (10_000, 500)]) == 119


def test_hiking_time_climb_is_slower_than_descent():
    up = geo.hiking_time_min([(0, 500), (5_000, 1_500)])
    down = geo.hiking_time_min([(0, 1_500), (5_000, 500)])
    assert up > down > geo.hiking_time_min([(0, 500), (5_000, 500)]) * 0.9


def test_hiking_time_ignores_terrain_spikes():
    smooth = [(d, 500 + d * 0.1) for d in range(0, 5001, 100)]
    spiky = sorted(smooth + [(2500.5, 900.0), (2501.0, 750.0)])  # a cliff next to the path
    assert geo.hiking_time_min(spiky) < geo.hiking_time_min(smooth) * 1.2


def test_hiking_time_is_bounded_on_vertical_steps():
    assert geo.hiking_time_min([(0, 500), (1, 1500), (1000, 1500)]) < 600


def test_wgs84_to_lv95_round_trips():
    # Bern, Bundeshaus: the reference point of the Swiss grid is close by.
    east, north = geo.wgs84_to_lv95(46.94653, 7.44386)
    assert (east, north) == pytest.approx((2_600_400, 1_199_600), abs=200)
    lat, lon = geo.lv95_to_wgs84(east, north)
    assert (lat, lon) == pytest.approx((46.94653, 7.44386), abs=1e-5)
