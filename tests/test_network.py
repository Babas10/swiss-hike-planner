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
    place = route.find_place("Lauterbrunen")
    assert (place.name, place.east, place.north) == (
        "Lauterbrunnen",
        3,
        4,
    )  # the village, not the municipality
