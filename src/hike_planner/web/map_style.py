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


# The relief shading comes as thousands of vector shapes, which made panning slow (about
# 2.7 times the frame time). swisstopo publishes the same shading as ready-made images,
# which draw far faster: they replace the vector shapes at the same place in the map.
VECTOR_RELIEF = {"hillshade_grey", "hillshade_yellow"}
RELIEF_TILES = (
    "https://wmts.geo.admin.ch/1.0.0/ch.swisstopo.leichte-basiskarte_reliefschattierung"
    "/default/current/3857/{z}/{x}/{y}.png"
)
RELIEF = {"id": "relief", "type": "raster", "source": "relief_images"}
DETAIL_ZOOM = 13


def tune(style: dict) -> dict:
    ids = {layer["id"] for layer in style["layers"]}
    if missing := (DROP | ROAD_LAYERS | VECTOR_RELIEF) - ids:
        raise ValueError(f"swisstopo renamed layers, update map_style.py: {sorted(missing)}")
    layers = []
    for layer in style["layers"]:
        if layer["id"] in DROP:
            continue
        if layer["id"] in VECTOR_RELIEF:
            if RELIEF not in layers:
                layers.append(RELIEF)
            continue
        if layer.get("source", "").startswith("relief_v"):
            # Rock hatching and scree, from a heavy tile set: only where they can be seen.
            layer["minzoom"] = max(layer.get("minzoom", 0), DETAIL_ZOOM)
        if layer["id"] in ROAD_LAYERS:
            layer.setdefault("paint", {})["line-opacity"] = ROAD_OPACITY
        layers.append(layer)
    relief = {
        "type": "raster",
        "tiles": [RELIEF_TILES],
        # Each 256 px image covers 512 px of screen: a quarter of the downloads on sharp
        # screens, and the soft shading looks the same.
        "tileSize": 512,
        "maxzoom": 18,
        "bounds": [5.9, 45.8, 10.5, 47.9],  # Switzerland and Liechtenstein: no images elsewhere
        "attribution": "",
    }
    sources = {**style["sources"], "relief_images": relief}
    return {**style, "name": "Hikerli summer", "sources": sources, "layers": layers}


def main() -> None:
    style = httpx.get(SOURCE, timeout=30, follow_redirects=True).raise_for_status().json()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(tune(style), ensure_ascii=False, separators=(",", ":")))
    print(f"wrote {OUT} ({len(style['layers'])} layers in, {len(tune(style)['layers'])} out)")


if __name__ == "__main__":
    main()
