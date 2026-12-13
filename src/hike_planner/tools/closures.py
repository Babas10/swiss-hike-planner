"""Closed and diverted hiking trails, from the federal roads office's layer on geo.admin.ch
(ch.astra.wanderland-sperrungen_umleitungen, kept up to date by the cantons).

The layer is queried along a hike's track: a closure within about 50 m of it is reported.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence

from hike_planner import geo
from hike_planner.http import cached_json

log = logging.getLogger(__name__)

LAYER = "ch.astra.wanderland-sperrungen_umleitungen"
IDENTIFY = "https://api3.geo.admin.ch/rest/services/api/MapServer/identify"
NEAR_M = 50
M_PER_PX = 5  # identify's tolerance is in pixels: draw the track at 5 m per pixel
MAX_AGE_S = 3600  # closures change during the day; an hour old is recent enough
MAX_PATH_POINTS = 300


LANGS = ("en", "de", "fr", "it")


def along(points_wgs84: Sequence[tuple[float, float]], lang: str = "en") -> list[dict]:
    """Closures and diversions near a track given as (lat, lon) points, without duplicates,
    with their texts in `lang` (en, de, fr or it).

    Each is {"kind": "closure" | "diversion", "title", "reason", "duration", "details", "url",
    "paths"}: a closure's paths are the closed sections, a diversion's the way around, as
    [lat, lon] lines for the map. Returns [] if the service fails: a missing warning must
    not break the page.
    """
    if len(points_wgs84) < 2:
        return []
    line = geo.sample([geo.wgs84_to_lv95(lat, lon) for lat, lon in points_wgs84], 120)
    try:
        results = _identify(line)
    except Exception:
        log.warning("trail closures unavailable", exc_info=True)
        return []
    found: dict[str, dict] = {}
    for item in results:
        a = item.get("properties") or item.get("attributes") or {}
        # One entry per place: the same closure is often recorded for each trail through it.
        key = (a.get("title_de") or "").strip().lower() or str(item.get("featureId"))
        entry = found.setdefault(key, closure_json(a, lang) | {"paths": []})
        path = _path(item.get("geometry"))
        if path:
            entry["paths"].append(path)
    return list(found.values())


def _path(geometry: dict | None) -> list[list[float]]:
    """A GeoJSON LineString in LV95 as [lat, lon] points (the layer has only lines)."""
    if not geometry or geometry.get("type") != "LineString":
        return []
    # A few hundred points draw the line well; some closures come with thousands.
    points = geo.sample([(x, y) for x, y, *_ in geometry["coordinates"]], MAX_PATH_POINTS)
    return [[round(c, 5) for c in geo.lv95_to_wgs84(x, y)] for x, y in points]


def closure_json(a: dict, lang: str = "en") -> dict:
    lang = lang if lang in LANGS else "en"

    def text(field: str) -> str | None:
        # The cantons fill German first; English is the fallback for the other languages.
        return a.get(f"{field}_{lang}") or a.get(f"{field}_en") or a.get(f"{field}_de")

    return {
        "kind": "closure" if a.get("sperrungen_type") == "closed_way" else "diversion",
        "title": text("title") or "",
        "reason": text("reason") or "",
        "duration": text("duration") or "",
        "details": text("abstract") or "",
        "url": text("url1_link"),
    }


def _identify(line: list[tuple[float, float]]) -> list[dict]:
    xs = [p[0] for p in line]
    ys = [p[1] for p in line]
    pad = 1000
    extent = (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)
    return cached_json(
        "geoadmin-closures",
        "GET",
        IDENTIFY,
        params={
            "geometryType": "esriGeometryPolyline",
            "geometry": json.dumps({"paths": [[[round(x), round(y)] for x, y in line]]}),
            "layers": f"all:{LAYER}",
            "tolerance": NEAR_M // M_PER_PX,
            "mapExtent": ",".join(f"{v:.0f}" for v in extent),
            "imageDisplay": f"{int((extent[2] - extent[0]) / M_PER_PX)},{int((extent[3] - extent[1]) / M_PER_PX)},96",
            "returnGeometry": "true",
            "geometryFormat": "geojson",
            "sr": 2056,
            "lang": "en",
        },
        retries=2,
        max_age_s=MAX_AGE_S,
    )["results"]
