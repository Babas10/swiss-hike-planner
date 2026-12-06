"""Official Swiss open data from geo.admin.ch (swisstopo / FEDRO).

- Route stages and tracks: layer `ch.astra.wanderland` (Hiking in Switzerland network)
- Elevation profile: `profile.json` service on the swissALTI3D terrain model
- Canton of a point: layer `ch.swisstopo.swissboundaries3d-kanton-flaeche.fill`
- Place names near a track: layer `ch.swisstopo.swissnames3d`

Data © swisstopo / FEDRO, open government data.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass

from hike_planner.geo import Point, sample
from hike_planner.http import cached_json

API = "https://api3.geo.admin.ch/rest/services"
MAPSERVER = f"{API}/api/MapServer"
SWITZERLAND = "2480000,1070000,2840000,1300000"  # LV95 bounding box

# swissNAMES3D object types worth mentioning in a route description.
NEAR_TRACK_TYPES = {  # within ~200 m of the track
    "Pass",
    "Gebaeude",
    "Offenes Gebaeude",
    "Turm",
    "Grat",
    "Haupthuegel",
    "Ort",
    "Wasserfall",
    "Huette",
    "Aussichtspunkt",
    "Schloss",
    "Ruine",
    "Gondelbahn",
    "Sesselbahn",
    "Luftseilbahn",
    "Standseilbahn",
    "Zahnradbahn",
}
IN_VIEW_TYPES = {  # within ~2 km: things you see rather than walk past
    "See",
    "Seeteil",
    "Hauptgipfel",
    "Alpiner Gipfel",
    "Gipfel",
    "Gletscher",
}


@dataclass
class Stage:
    id: str
    route_number: int
    title: str

    @property
    def source_url(self) -> str:
        return f"https://map.geo.admin.ch?ch.astra.wanderland={self.id}"


def list_stages() -> Iterator[Stage]:
    """All stages of the official hiking network, ~1000 of them."""
    offset = 0
    while True:
        page = cached_json(
            "geoadmin-stages",
            "GET",
            f"{MAPSERVER}/identify",
            params={
                "geometryType": "esriGeometryEnvelope",
                "geometry": SWITZERLAND,
                "layers": "all:ch.astra.wanderland",
                "tolerance": 0,
                "returnGeometry": "false",
                "sr": 2056,
                "limit": 200,
                "offset": offset,
                "lang": "en",
            },
        )["results"]
        for item in page:
            attrs = item["attributes"]
            yield Stage(str(item["id"]), int(attrs["chmobil_route_number"]), attrs["chmobil_title"])
        if len(page) < 200:
            return
        offset += 200


def track(stage_id: str) -> list[Point]:
    """The stage's track as LV95 (east, north) points, segments joined in order."""
    feature = cached_json(
        "geoadmin-tracks",
        "GET",
        f"{MAPSERVER}/ch.astra.wanderland/{stage_id}",
        params={"geometryFormat": "geojson", "sr": 2056},
    )["feature"]
    geometry = feature["geometry"]
    lines = (
        geometry["coordinates"]
        if geometry["type"] == "MultiLineString"
        else [geometry["coordinates"]]
    )
    return [(p[0], p[1]) for line in lines for p in line]


def profile(points: list[Point]) -> list[tuple[float, float]]:
    """(distance from start in m, altitude in m) sampled along the track."""
    return [(d, alt) for d, alt, _, _ in profile_points(points)]


def profile_points(points: list[Point]) -> list[tuple[float, float, float, float]]:
    """(distance m, altitude m, east, north) sampled along the track."""
    line = sample(points, 400)
    result = cached_json(
        "geoadmin-profile",
        "POST",
        f"{API}/profile.json",
        data={
            "geom": json.dumps({"type": "LineString", "coordinates": line}),
            "sr": 2056,
            "nb_points": 300,
        },
    )
    return [
        (p["dist"], p["alts"]["DTM2"], p["easting"], p["northing"])
        for p in result
        if p["alts"].get("DTM2") is not None
    ]


def canton(point: Point) -> str | None:
    results = cached_json(
        "geoadmin-canton",
        "GET",
        f"{MAPSERVER}/identify",
        params={
            "geometryType": "esriGeometryPoint",
            "geometry": f"{point[0]:.0f},{point[1]:.0f}",
            "layers": "all:ch.swisstopo.swissboundaries3d-kanton-flaeche.fill",
            "tolerance": 0,
            "returnGeometry": "false",
            "sr": 2056,
            "mapExtent": "0,0,100,100",
            "imageDisplay": "100,100,96",
        },
    )["results"]
    return results[0]["attributes"]["ak"] if results else None


def names_along(points: list[Point]) -> dict[str, list[str]]:
    """Named places near the track, grouped by swissNAMES3D object type.

    Only local names (endonyms): "Luzern", not also "Lucerne" and "Lucerna".
    """
    line = sample(points, 61)
    found: dict[str, set[str]] = {}
    # identify() returns at most 500 hits, so query the track in chunks.
    chunks = [line[i : i + 16] for i in range(0, len(line) - 1, 15)]
    # identify() tolerance is in screen pixels, so render the track at 5 m/pixel.
    for tolerance_px, wanted in ((40, NEAR_TRACK_TYPES), (400, IN_VIEW_TYPES)):
        for chunk in chunks:
            for item in _identify_names(chunk, tolerance_px):
                attrs = item["attributes"]
                if attrs["objektart"] in wanted and attrs["namen_typ"] != "Exonym":
                    found.setdefault(attrs["objektart"], set()).add(attrs["name"])
    return {kind: sorted(names) for kind, names in sorted(found.items())}


def _identify_names(line: list[Point], tolerance_px: int) -> list[dict]:
    xs = [p[0] for p in line]
    ys = [p[1] for p in line]
    pad = 3000
    extent = (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)
    width = int((extent[2] - extent[0]) / 5)
    height = int((extent[3] - extent[1]) / 5)
    return cached_json(
        "geoadmin-names",
        "GET",
        f"{MAPSERVER}/identify",
        params={
            "geometryType": "esriGeometryPolyline",
            "geometry": json.dumps({"paths": [[list(p) for p in line]]}),
            "layers": "all:ch.swisstopo.swissnames3d",
            "tolerance": tolerance_px,
            "mapExtent": ",".join(f"{v:.0f}" for v in extent),
            "imageDisplay": f"{width},{height},96",
            "returnGeometry": "false",
            "sr": 2056,
            "limit": 500,
        },
        pause_s=0.2,
    )["results"]
