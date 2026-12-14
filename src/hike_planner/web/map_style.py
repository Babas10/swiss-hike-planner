"""Hikerli's base map: swisstopo's light base map (vector tiles), tuned so the hike, the
trains and the closures are the strongest things on it, in a summer and a winter edition.

Villages are drawn as small chalets and forests as patches of fir trees (the icons are
in static/map/icons and the page loads them). The winter edition paints the land white
above a snow line the page sets for the hike's day.

The tuned styles are static files served with the page. Regenerate them when swisstopo
publishes a new version of their style:

    python -m hike_planner.web.map_style
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import httpx

SOURCE = "https://vectortiles.geo.admin.ch/styles/ch.swisstopo.lightbasemap.vt/style.json"
OUT = Path(__file__).parent / "static" / "map"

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
SWITZERLAND = [5.9, 45.8, 10.5, 47.9]  # with Liechtenstein: swisstopo's images stop here

# Chalets instead of dots: a church among chalets for cities from zoom 5 and towns from 7,
# a cluster of chalets for villages from 10, a single one for hamlets and farms from 11.
# The names move right to make room, and an icon shows only with its name, so zoomed out
# only the places whose names fit get one. From zoom 14 the built-up areas are drawn instead.
CITIES_ZOOM = 5
TOWNS_ZOOM = 7
VILLAGES_ZOOM = 10
HAMLETS_ZOOM = 11
BUILDINGS_ZOOM = 14
# Zooms here are MapLibre's: one less than the page's (Leaflet's), whose tiles are half the size.
NAME_BESIDE_CITY = ["literal", [1.25, 0.15]]
# Town and village names move around their point to fit (swisstopo's variable anchors), so
# they keep a distance on every side instead, in ems of the name's size.
NAME_AROUND_TOWN = 0.85
NAME_AROUND_VILLAGE = 0.75
NAME_BESIDE_CHALET = ["literal", [0.9, 0.15]]
# Cities and towns far out get smaller icons, which grow as you zoom in.
CITY_ICON_SIZE = ["interpolate", ["linear"], ["zoom"], CITIES_ZOOM, 0.85, 10, 1.25]
TOWN_ICON_SIZE = ["interpolate", ["linear"], ["zoom"], TOWNS_ZOOM, 0.75, VILLAGES_ZOOM, 1]

# Close up, built-up areas (swisstopo's residential land) fill with a pattern of chalets,
# like the forests with firs: villages show where they really are, and lone barns on the
# mountain stay out. Churches and chapels keep their own icon, as landmarks.
HOUSES = {
    "id": "village_chalets",
    "type": "fill",
    "source": "base_v1.0.0",
    "source-layer": "landuse",
    "minzoom": BUILDINGS_ZOOM - 1,
    "filter": ["==", ["get", "class"], "residential"],
    "paint": {
        # The pattern keeps its size on screen, so closer in it gets fewer chalets per tile.
        "fill-pattern": [
            "step",
            ["zoom"],
            "hikerli-houses",
            BUILDINGS_ZOOM + 1,
            "hikerli-houses-few",
            BUILDINGS_ZOOM + 2,
            "hikerli-houses-fewer",
        ],
        "fill-opacity": [
            "interpolate",
            ["linear"],
            ["zoom"],
            BUILDINGS_ZOOM - 1,
            0,
            BUILDINGS_ZOOM,
            0.9,
        ],
    },
}
# A soft tint under the chalets, so a village keeps its shape between the scattered houses.
VILLAGE_AREA = {
    "id": "village_area",
    "type": "fill",
    "source": "base_v1.0.0",
    "source-layer": "landuse",
    "minzoom": BUILDINGS_ZOOM - 2,
    "filter": ["==", ["get", "class"], "residential"],
    "paint": {
        "fill-color": "rgb(236, 226, 208)",
        "fill-opacity": [
            "interpolate",
            ["linear"],
            ["zoom"],
            BUILDINGS_ZOOM - 2,
            0,
            BUILDINGS_ZOOM - 1,
            0.5,
        ],
    },
}
CHURCHES = {
    "id": "churches",
    "type": "symbol",
    "source": "base_v1.0.0",
    "source-layer": "building",
    "minzoom": BUILDINGS_ZOOM,
    "filter": ["==", ["get", "class"], "place_of_worship"],
    "layout": {
        "icon-image": "hikerli-church",
        "icon-size": ["interpolate", ["linear"], ["zoom"], 14, 0.6, 16, 1.05],
        "icon-padding": 0,
    },
}

# Forests get a pattern of small firs over swisstopo's green, from zoom 11.
FIRS = {
    "id": "forest_firs",
    "type": "fill",
    "source": "base_v1.0.0",
    "source-layer": "landcover",
    "minzoom": 11,
    "filter": ["match", ["get", "class"], ["forest", "wood"], True, False],
    "paint": {
        "fill-pattern": "hikerli-firs",
        "fill-opacity": ["interpolate", ["linear"], ["zoom"], 11, 0, 12, 0.45, 15, 0.65],
    },
}

# Winter: free elevation tiles (Mapzen terrain on AWS) colour the land white above the snow
# line. The page moves the line for the hike's day; 1000 m is a December default.
ELEVATION = {
    "type": "raster-dem",
    "tiles": ["https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"],
    "encoding": "terrarium",
    "tileSize": 512,  # as for the relief: a quarter of the downloads, smooth enough for snow
    "maxzoom": 10,  # heights every ~75 m are enough to place the snow, and load 4x less
    "bounds": SWITZERLAND,
    "attribution": "Elevation: Mapzen, AWS Terrain Tiles",
}
SNOW_LINE_M = 1000


def snow_colors(line_m: int) -> list:
    """White above `line_m`, fading in over 150 m; the page uses the same expression."""
    return [
        "interpolate", ["linear"], ["elevation"],
        line_m - 150, "rgba(255, 255, 255, 0)",
        line_m, "rgba(255, 255, 255, 0.8)",
    ]  # fmt: skip


SNOW = {
    "id": "snow",
    "type": "color-relief",
    "source": "elevation",
    "paint": {"color-relief-color": snow_colors(SNOW_LINE_M)},
}
WINTER_COLORS = {  # layer id -> paint property -> colour
    "background": {"background-color": "rgb(246, 248, 250)"},
    "water": {"fill-color": "rgb(188, 213, 231)"},
    "landcover": {
        "fill-color": [
            "match",
            ["get", "class"],
            ["forest", "wood"],
            "rgb(168, 190, 176)",
            ["ice", "glacier"],
            "rgb(214, 236, 248)",
            "rgb(226, 232, 230)",
        ],
    },
}


def tune(style: dict) -> dict:
    """The summer edition."""
    style = copy.deepcopy(style)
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
        if layer["id"] == "place_city":
            _chalets(layer, [("city", CITIES_ZOOM, "hikerli-town", NAME_BESIDE_CITY)])
            layer["layout"]["icon-size"] = CITY_ICON_SIZE
        if layer["id"] == "place_town_village":
            _chalets(
                layer,
                [
                    ("town", TOWNS_ZOOM, "hikerli-town", NAME_AROUND_TOWN),
                    ("village", VILLAGES_ZOOM, "hikerli-village", NAME_AROUND_VILLAGE),
                ],
            )
            layer["layout"]["icon-size"] = TOWN_ICON_SIZE
        if layer["id"] == "place_other":
            hamlets = ["hamlet", "isolated_dwelling"]
            _chalets(layer, [(hamlets, HAMLETS_ZOOM, "hikerli-chalet", NAME_BESIDE_CHALET)])
        if layer["type"] == "symbol" and CHURCHES not in layers:
            layers.append(CHURCHES)  # under every name and label
        layers.append(layer)
        if layer["id"] == "landcover":
            layers.append(FIRS)
        if layer["id"] == "landuse":
            layers += [VILLAGE_AREA, HOUSES]
    relief = {
        "type": "raster",
        "tiles": [RELIEF_TILES],
        # Each 256 px image covers 512 px of screen: a quarter of the downloads on sharp
        # screens, and the soft shading looks the same.
        "tileSize": 512,
        "maxzoom": 18,
        "bounds": SWITZERLAND,
        "attribution": "",
    }
    sources = {**style["sources"], "relief_images": relief}
    return {**style, "name": "Hikerli summer", "sources": sources, "layers": layers}


def _chalets(layer: dict, stages: list[tuple[str | list[str], int, str, object]]) -> None:
    """Draw chalets instead of swisstopo's dots: each stage is (place classes, from zoom,
    icon, name offset beside it). Other classes, and every class before its zoom, keep
    their dot and offset. The offset is the layer's own kind: an [x, y] shift, or a distance
    all round for names that move around their point. From BUILDINGS_ZOOM on, the built-up
    areas are drawn and the name alone."""
    layout, paint = layer["layout"], layer["paint"]
    dots = layout["icon-image"]  # ["step", ["zoom"], default, stop, value, ...]
    key = "text-radial-offset" if "text-radial-offset" in layout else "text-offset"
    offset = layout.get(key, ["literal", [0, 0]])
    dot_stops = list(zip(dots[3::2], dots[4::2]))

    def dot_at(zoom: float):
        return ([dots[2]] + [value for stop, value in dot_stops if stop <= zoom])[-1]

    def at(zoom: float, pick: int, other) -> object:
        # Expressions may not nest zoom steps: each zoom gets one flat match on the class.
        active = [stage for stage in stages if stage[1] <= zoom]
        if not active:
            return other
        branches = [x for stage in active for x in (stage[0], stage[pick])]
        return ["match", ["get", "class"], *branches, other]

    stops = sorted({stop for stop, _ in dot_stops} | {stage[1] for stage in stages})
    stops = [stop for stop in stops if stop < BUILDINGS_ZOOM]
    icons, offsets = ["step", ["zoom"], dots[2]], ["step", ["zoom"], offset]
    for stop in stops:
        icons += [stop, at(stop, 2, dot_at(stop))]
        offsets += [stop, at(stop, 3, offset)]
    layout["icon-image"] = [*icons, BUILDINGS_ZOOM, ""]
    layout[key] = [*offsets, BUILDINGS_ZOOM, offset]
    if key == "text-radial-offset":
        layout.pop("text-offset", None)  # ignored next to a radial offset
    paint["icon-opacity"] = paint["text-opacity"]


def winter(summer: dict) -> dict:
    """The winter edition: a frosty palette, snow on the firs and roofs, and the snow layer
    over the relief."""
    # Every Hikerli icon has a snowy twin: "hikerli-chalet" becomes "hikerli-chalet-snow".
    style = json.loads(re.sub(r'"(hikerli-[a-z-]+)"', r'"\1-snow"', json.dumps(summer)))
    layers = []
    for layer in style["layers"]:
        for prop, color in WINTER_COLORS.get(layer["id"], {}).items():
            layer.setdefault("paint", {})[prop] = color
        layers.append(layer)
        if layer["id"] == RELIEF["id"]:
            layers.append(SNOW)
    sources = {**style["sources"], "elevation": ELEVATION}
    return {**style, "name": "Hikerli winter", "sources": sources, "layers": layers}


def main() -> None:
    style = httpx.get(SOURCE, timeout=30, follow_redirects=True).raise_for_status().json()
    summer = tune(style)
    OUT.mkdir(parents=True, exist_ok=True)
    for name, edition in (("summer", summer), ("winter", winter(summer))):
        (OUT / f"{name}.json").write_text(
            json.dumps(edition, ensure_ascii=False, separators=(",", ":"))
        )
        print(f"wrote {name}.json ({len(style['layers'])} layers in, {len(edition['layers'])} out)")


if __name__ == "__main__":
    main()
