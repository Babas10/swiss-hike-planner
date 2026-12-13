"""Hikerli's base map: swisstopo's light base map (vector tiles), tuned so the hike, the
trains and the closures are the strongest things on it.

The tuned style is a static file served with the page. Regenerate it when swisstopo
publishes a new version of their style:

    python -m hike_planner.web.map_style
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx

SOURCE = "https://vectortiles.geo.admin.ch/styles/ch.swisstopo.lightbasemap.vt/style.json"
OUT = Path(__file__).parent / "static" / "map" / "summer.json"

# Layers left out: buildings and built-up areas, street names and road numbers, footpaths
# (the hiking trails come from their own layer), points of interest, airports, parking.
DROP = {
    "building",
    "building_casing",
    "building_ln",
    "construct",
    "construct_line",
    "landuse_parking",
    "landuse_parking_outline",
    "aeroway_polygon_casing",
    "aeroway_polygon_fill",
    "aerodrome_label",
    "transportation_label",
    "road_number",
    "poi_rank1",
    "poi_rank2",
    "road_via_ferrata_trail",
    "tunnel_road",
    "tunnel_pedestrian",
    "l1_2_pedestrian",
}

# Roads stay as faint lines: main roads help to find your way, small ones are noise.
# The footpath layer also draws the ferries, which keep their look.
ROAD_LAYERS = {
    "road_casing",
    "road_fill",
    "l1_road_casing",
    "l1_fill",
    "l2_road_casing",
    "l2_fill",
    "road_path_footway_ferry",
}
ROAD_OPACITY = [
    "match",
    ["get", "class"],
    ["motorway", "trunk"],
    0.45,
    ["primary", "secondary"],
    0.3,
    "tertiary",
    0.15,
    ["minor", "service", "track", "path", "footway", "raceway", "busway"],
    0,
    1,  # ferries, cable cars and lifts keep their look
]


def tune(style: dict) -> dict:
    ids = {layer["id"] for layer in style["layers"]}
    if missing := (DROP | ROAD_LAYERS) - ids:
        raise ValueError(f"swisstopo renamed layers, update map_style.py: {sorted(missing)}")
    layers = []
    for layer in style["layers"]:
        if layer["id"] in DROP:
            continue
        if layer["id"] in ROAD_LAYERS:
            layer.setdefault("paint", {})["line-opacity"] = ROAD_OPACITY
        layers.append(layer)
    return {**style, "name": "Hikerli summer", "layers": layers}


def main() -> None:
    style = httpx.get(SOURCE, timeout=30, follow_redirects=True).raise_for_status().json()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(tune(style), ensure_ascii=False, separators=(",", ":")))
    print(f"wrote {OUT} ({len(style['layers'])} layers in, {len(tune(style)['layers'])} out)")


if __name__ == "__main__":
    main()
