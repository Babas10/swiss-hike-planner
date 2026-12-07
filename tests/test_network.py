import struct

import pytest

from hike_planner.network import load, route


def gpkg_blob(points):
    """A GeoPackage LineString Z blob with an XY envelope, as swisstopo ships it."""
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    header = b"GP" + bytes([0, 0b0000_0011]) + struct.pack("<i", 2056)
    envelope = struct.pack("<4d", min(xs), max(xs), min(ys), max(ys))
    wkb = struct.pack("<BII", 1, 1002, len(points)) + struct.pack(
        f"<{3 * len(points)}d", *(c for p in points for c in p)
    )
    return header + envelope + wkb


POINTS = [(2_600_000.0, 1_200_000.0, 500.0), (2_600_300.0, 1_200_400.0, 700.0)]


def test_reads_geopackage_linestrings():
    assert load.parse_gpkg_linestring(gpkg_blob(POINTS)) == POINTS


def test_writes_ewkb_with_srid_and_z():
    raw = bytes.fromhex(load.ewkb_hex(POINTS))
    order, geometry_type, srid, count = struct.unpack_from("<BIII", raw)
    assert (order, srid, count) == (1, 2056, 2)
    assert geometry_type & 0xFF == 2  # LineString
    assert geometry_type & 0x80000000 and geometry_type & 0x20000000  # Z and SRID flags


def test_uphill_takes_longer_than_downhill():
    stats = load.segment_stats(POINTS)  # 500 m long, 200 m up
    assert stats["length_m"] == pytest.approx(500)
    assert (stats["ascent_m"], stats["descent_m"], stats["max_alt_m"]) == (200, 0, 700)
    # Tobler: a 40 % slope is about 1.2 km/h up and 1.8 km/h down.
    assert stats["cost_s"] == pytest.approx(1.42 * stats["reverse_cost_s"], rel=0.02)


@pytest.mark.parametrize(
    ("label", "name"),
    [
        ("<i>Ort</i> <b>Griesalp</b> (BE) - Reichenbach im Kandertal", "Griesalp"),
        ("<i>Grat</i> <b>Gornergrat</b> (VS) - Zermatt", "Gornergrat"),
        ("<b>Lauterbrunnen (BE)</b>", "Lauterbrunnen"),
    ],
)
def test_place_names_from_search_labels(label, name):
    assert route.place_name(label) == name


def test_unknown_places_are_rejected_not_guessed(monkeypatch):
    results = {
        "results": [{"attrs": {"label": "<b>Ziefen (BL)</b>", "origin": "gg25", "y": 1, "x": 2}}]
    }
    monkeypatch.setattr(route, "cached_json", lambda *a, **k: results)
    monkeypatch.setattr(route, "_swissnames", lambda name: None)
    monkeypatch.setattr(route, "_wikidata", lambda name: None)
    with pytest.raises(route.RouteError, match="Closest names found: Ziefen"):
        route.find_place("Sefinenfurgge")


def test_typos_still_match(monkeypatch):
    results = {
        "results": [
            {"attrs": {"label": "<b>Lauterbrunnen (BE)</b>", "origin": "gg25", "y": 1, "x": 2}},
            {
                "attrs": {
                    "label": "<i>Ort</i> <b>Lauterbrunnen</b> (BE)",
                    "origin": "gazetteer",
                    "y": 3,
                    "x": 4,
                }
            },
        ]
    }
    monkeypatch.setattr(route, "cached_json", lambda *a, **k: results)
    monkeypatch.setattr(route, "_swissnames", lambda name: None)
    monkeypatch.setattr(route, "_wikidata", lambda name: None)
    place = route.find_place("Lauterbrunen")
    assert (place.name, place.east, place.north) == (
        "Lauterbrunnen",
        3,
        4,
    )  # the village, not the municipality


def test_exact_names_win_over_close_ones(monkeypatch):
    results = {
        "results": [
            {"attrs": {"label": "<b>Elmen</b>", "origin": "gazetteer", "y": 1, "x": 2}},
            {
                "attrs": {
                    "label": "<i>Ort</i> <b>Elm</b> (GL)",
                    "origin": "gazetteer",
                    "y": 3,
                    "x": 4,
                }
            },
            {
                "attrs": {
                    "label": "<i>Ort</i> <b>Elm</b> (AR)",
                    "origin": "gazetteer",
                    "y": 5,
                    "x": 6,
                }
            },
        ]
    }
    monkeypatch.setattr(route, "cached_json", lambda *a, **k: results)
    place = route.find_place("Elm")
    assert (place.east, place.north) == (3, 4)  # exact, and first in swisstopo's order


def test_reused_segments_cost_more_on_the_way_back():
    sql = route._edges_sql(1, "BOX", {7, 9})
    assert "id = ANY('{7,9}'::bigint[]) THEN cost_s * 4" in sql
    assert "rank <= 1" in sql
    assert "CASE" not in route._edges_sql(1, "BOX", set())


def test_loop_summary_mentions_paths_walked_twice():
    start = route.Place("Zürich", "Zürich", 0, 0)
    loop = route.Route([start, start], 0, length_m=14_700, seconds=10_620, title="Loop from Zürich")
    loop.meters_by_rank, loop.repeated_m = {0: 14_700}, 7_300
    assert loop.summary().startswith("Loop from Zürich: 14.7 km")
    assert loop.summary().endswith("7.3 km of it is walked twice.")


def test_loop_needs_hours_or_places():
    with pytest.raises(route.RouteError, match="duration"):
        route.plan_loop("Grindelwald")


def test_loop_direction_names():
    start = route.Place("A", "A", 0, 0)
    loop = route.Route([start, start], 0)
    loop.points = [(0, 0, 500), (0, 3000, 900), (100, 100, 500)]
    assert route._direction(loop) == "north"
    loop.points = [(0, 0, 500), (-2000, -2000, 900), (0, 0, 500)]
    assert route._direction(loop) == "south-west"


def test_loops_sharing_most_of_their_path_overlap():
    start = route.Place("A", "A", 0, 0)
    a, b = route.Route([start], 0), route.Route([start], 0)
    a.edges, b.edges = [1, 2, 3, 4], [3, 4, 5, 6]
    assert route._overlap(a, b) == 0.5


def test_custom_routes_with_the_same_name_get_different_ids():
    start = route.Place("Grindelwald", "Grindelwald", 2645202, 1163892)

    def loop(edges):
        r = route.Route([start, start], 1, title="Loop from Grindelwald (north-east)")
        r.edges = edges
        r.points = [(2645202, 1163892, 1000), (2646202, 1164892, 1500), (2645202, 1163892, 1000)]
        r.length_m, r.seconds = 3000, 3600
        return r

    first, _ = route.to_record(loop([1, 2, 3]))
    second, _ = route.to_record(loop([4, 5, 6]))
    assert first["id"] != second["id"]
