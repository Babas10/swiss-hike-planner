"""Ski tours: swisstopo's ski touring routes (made with the Swiss Alpine Club, SAC).

    hike-ski --limit 20      # a sample
    hike-ski                 # all ~3000 described tours (tiles are cached, re-runs are fast)
    hike-ski --no-embed      # stop before calling Voyage

Each tour gets its steep sections from the terrain (see terrain.py), the canton, the SLF
bulletin region, any wildlife rest area it crosses, and a short card for the search.

Data © swisstopo (ski routes, with the SAC; slope classes), open government data;
terrain tiles: Mapzen / AWS Terrain Tiles.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sqlite3
import struct
import sys
import zipfile
from dataclasses import dataclass

import httpx

from hike_planner import geo
from hike_planner.config import CACHE_DIR
from hike_planner.http import _client, cached_json
from hike_planner.rag import embed, geoadmin, store
from hike_planner.ski import terrain
from hike_planner.tools import avalanche

log = logging.getLogger("hike_planner.ski")

DOWNLOAD = (
    "https://data.geo.admin.ch/ch.swisstopo-karto.skitouren/skitouren/skitouren_2056.gpkg.zip"
)
FOLDER = CACHE_DIR / "skitouren"
GPKG = FOLDER / "ski_routes_2056.gpkg"
WILDLIFE = "ch.bafu.wrz-wildruhezonen_portal"
ID_PREFIX = "ski-"

# The SAC ski scale, easiest first: L easy, WS moderate, ZS fairly hard, S hard, SS very hard,
# AS extremely hard, EX exceptional. Each has a - and + step.
GRADES = ["L", "WS", "ZS", "S", "SS", "AS", "EX"]
GRADE_NAMES = {
    "L": "easy",
    "WS": "moderate",
    "ZS": "fairly hard",
    "S": "hard",
    "SS": "very hard",
    "AS": "extremely hard",
    "EX": "exceptional",
}
# What each grade means on the slope, from the SAC scale.
GRADE_SLOPES = {"L": "up to 30°", "WS": "30° and more", "ZS": "35° and more", "S": "40° and more"}


def grade_rank(grade: str | None) -> float | None:
    """'WS+' -> 1.3: comparable numbers for the scale (L = 0)."""
    if not grade:
        return None
    base = grade.rstrip("+-")
    if base not in GRADES:
        return None
    return GRADES.index(base) + {"+": 0.3, "-": -0.3}.get(grade[-1], 0.0)


@dataclass
class Tour:
    id: str
    name: str  # the way up, e.g. "From Tschingel"
    summit: str
    summit_alt_m: int
    grade: str
    ascent_m: int
    ascent_min: int
    sac_url: str
    track: list[tuple[float, float]]  # LV95

    @property
    def title(self) -> str:
        return f"{self.summit} · {self.name}"


# ------------------------------------------------------------------ reading the GeoPackage


def download() -> None:
    if GPKG.exists():
        return
    FOLDER.mkdir(parents=True, exist_ok=True)
    archive = FOLDER / "skitouren_2056.gpkg.zip"
    log.info("downloading %s", DOWNLOAD)
    with _client.stream("GET", DOWNLOAD) as response, archive.open("wb") as f:
        response.raise_for_status()
        for chunk in response.iter_bytes():
            f.write(chunk)
    with zipfile.ZipFile(archive) as z:
        z.extract(GPKG.name, FOLDER)


def lines_from_gpkg(blob: bytes) -> list[list[tuple[float, float]]]:
    """The (east, north) lines of a GeoPackage geometry (WKB after a small header)."""
    envelope = (blob[3] >> 1) & 7
    wkb = memoryview(blob)[8 + {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}[envelope] :]
    lines: list[list[tuple[float, float]]] = []

    def read(offset: int) -> int:
        order = "<" if wkb[offset] == 1 else ">"
        (kind,) = struct.unpack_from(order + "I", wkb, offset + 1)
        offset += 5
        dims = {0: 2, 1: 3, 2: 3, 3: 4}[kind // 1000]  # XY, Z, M, ZM
        count = struct.unpack_from(order + "I", wkb, offset)[0]
        offset += 4
        if kind % 1000 == 2:  # LineString
            values = struct.unpack_from(order + "d" * count * dims, wkb, offset)
            lines.append([(values[i], values[i + 1]) for i in range(0, len(values), dims)])
            return offset + 8 * count * dims
        for _ in range(count):  # MultiLineString, GeometryCollection
            offset = read(offset)
        return offset

    read(0)
    return lines


def chain(lines: list[list[tuple[float, float]]]) -> list[tuple[float, float]]:
    """One track from a route's pieces: each next piece is the one whose end is nearest,
    turned round if needed. Taking them in file order would draw straight lines between
    pieces, sometimes across a steep ridge the route goes round."""
    lines = [line for line in lines if len(line) >= 2]
    if not lines:
        return []
    track, rest = list(lines[0]), lines[1:]
    while rest:
        end = track[-1]
        nearest = min(
            rest, key=lambda line, e=end: min(math.dist(e, line[0]), math.dist(e, line[-1]))
        )
        rest.remove(nearest)
        if math.dist(end, nearest[-1]) < math.dist(end, nearest[0]):
            nearest = nearest[::-1]
        track += nearest
    return track


def read_tours(only: list[str] | None = None) -> list[Tour]:
    """The described tours (with a grade); the rest of the file is the network without text."""
    download()
    db = sqlite3.connect(GPKG)
    rows = db.execute(
        "SELECT sacid, name, name_en, target_name, target_altitude, difficulty_de, "
        "ascent_altitude, ascent_time, url_sac_en, geom FROM ski_routes_2056 "
        "WHERE difficulty_de IS NOT NULL ORDER BY sacid"
    ).fetchall()
    tours = []
    for sacid, name, name_en, summit, summit_alt, grade, ascent, minutes, url, blob in rows:
        tour_id = f"{ID_PREFIX}{sacid}"
        if only and tour_id not in only:
            continue
        track = chain(lines_from_gpkg(blob))
        if len(track) < 2:
            continue
        tours.append(
            Tour(
                id=tour_id,
                name=name_en or name,
                summit=summit or name,
                summit_alt_m=round(summit_alt or 0),
                grade=grade,
                ascent_m=int(ascent or 0),
                ascent_min=int(minutes or 0),
                sac_url=url or "",
                track=track,
            )
        )
    return tours


# ------------------------------------------------------------------ building a record


def wildlife_areas(track: list[tuple[float, float]]) -> list[dict]:
    """Wildlife rest areas the track crosses, with their rule and season."""
    line = geo.sample(track, 80)
    xs, ys = [p[0] for p in line], [p[1] for p in line]
    pad = 500
    extent = (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)
    width, height = int((extent[2] - extent[0]) / 5), int((extent[3] - extent[1]) / 5)
    results = cached_json(
        "geoadmin-wildlife",
        "GET",
        f"{geoadmin.MAPSERVER}/identify",
        params={
            "geometryType": "esriGeometryPolyline",
            "geometry": json.dumps({"paths": [[list(p) for p in line]]}),
            "layers": f"all:{WILDLIFE}",
            "tolerance": 2,  # pixels of 5 m
            "mapExtent": ",".join(f"{v:.0f}" for v in extent),
            "imageDisplay": f"{width},{height},96",
            "returnGeometry": "false",
            "sr": 2056,
            "lang": "en",
        },
        pause_s=0.1,
    )["results"]
    areas = {}
    for item in results:
        a = item["attributes"]
        name = a.get("wrz_name") or a.get("name")  # rest areas, or the federal game reserves
        if not name:
            continue
        areas[name] = {
            "name": name,
            "binding": a.get("schutzs_de") == "rechtsverbindlich",
            "rule": {lang: (a.get(f"best_{lang}") or "").strip() for lang in ("de", "fr", "it")},
            "period": (a.get("schutzzeit") or "").strip(),
        }
    return sorted(areas.values(), key=lambda a: a["name"])


def uphill_minutes(km: float, ascent_m: int) -> int:
    """The SAC's estimate when a route gives no time (often a descent variant): 4 effort
    kilometres an hour on the way up, where 100 m of climb counts as one kilometre."""
    return round((km + ascent_m / 100) / 4 * 60 / 5) * 5


def build(tour: Tour) -> dict:
    samples = terrain.analyse(tour.track, geo.lv95_to_wgs84)
    track = tour.track
    if samples[0].alt > samples[-1].alt:  # the line runs down from the summit: turn it
        track = track[::-1]
        samples = terrain.analyse(track, geo.lv95_to_wgs84)
    sections = [s.__dict__ for s in terrain.sections(samples)]
    start, top = samples[0], max(samples, key=lambda s: s.alt)
    steep_m = sum(terrain.STEP_M for s in samples if s.on_track)
    region = avalanche.region_name(top.lat, top.lon)
    ascent_m = tour.ascent_m or round(top.alt - start.alt)
    record = {
        "id": tour.id,
        "title": tour.title,
        "summit": tour.summit,
        "grade": tour.grade,
        "grade_rank": grade_rank(tour.grade),
        "canton": geoadmin.canton(track[0]),
        "region": region,
        "distance_km": round(samples[-1].km, 1),
        "ascent_m": ascent_m,
        "ascent_min": tour.ascent_min or uphill_minutes(samples[-1].km, ascent_m),
        "start_alt_m": round(start.alt),
        "max_alt_m": tour.summit_alt_m or round(top.alt),
        "start_lat": start.lat,
        "start_lon": start.lon,
        "top_lat": top.lat,
        "top_lon": top.lon,
        "steep_m": steep_m,
        "max_class": max((s["steepest"] for s in sections), default=0),
        "max_class_on_track": max((s["steepest_on_track"] for s in sections), default=0),
        "sections": sections,
        "wildlife": wildlife_areas(track),
        "profile": [
            [s.km, round(s.alt), round(s.lat, 6), round(s.lon, 6), s.on_track] for s in samples
        ],
        "source_url": tour.sac_url,
    }
    record["card"] = card(record, tour)
    return record


def card(r: dict, tour: Tour) -> str:
    grade = tour.grade.rstrip("+-")
    hours, minutes = divmod(r["ascent_min"], 60)
    steep = [s for s in r["sections"] if s["steepest_on_track"]]
    aspects = sorted({s["aspect"] for s in steep if s["aspect"]})
    lines = [
        f"# {r['title']}",
        f"Ski tour to {r['summit']} ({r['max_alt_m']} m), canton {r['canton'] or 'unknown'}"
        + (f", avalanche region {r['region']}" if r["region"] else "")
        + ".",
        f"SAC grade {tour.grade} ({GRADE_NAMES.get(grade, grade)}"
        + (f", slopes {GRADE_SLOPES[grade]}" if grade in GRADE_SLOPES else "")
        + f"). {r['ascent_m']} m of climbing from {r['start_alt_m']} m, "
        f"about {hours} h {minutes:02d} min up, {r['distance_km']} km.",
        (
            f"About {r['steep_m']} m of the way up on slopes of 30° or more, facing "
            f"{', '.join(aspects) or 'various aspects'}."
            if r["steep_m"]
            else "The way up stays on slopes under 30°."
        ),
    ]
    if r["wildlife"]:
        lines.append("Crosses wildlife rest areas: " + ", ".join(a["name"] for a in r["wildlife"]))
    return "\n".join(lines)


# ------------------------------------------------------------------ storage and CLI


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--limit", type=int, help="only the first N tours")
    parser.add_argument("--only", nargs="+", metavar="ID", help="only these tour ids, e.g. ski-874")
    parser.add_argument("--no-embed", action="store_true", help="skip the Voyage embedding step")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    tours = read_tours(args.only)[: args.limit]
    records = []
    for i, tour in enumerate(tours, 1):
        try:
            records.append(build(tour))
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
            log.warning("[%d/%d] skipped %s: %s", i, len(tours), tour.id, exc)
            continue
        if i % 50 == 0 or i == len(tours):
            log.info("[%d/%d] %s", i, len(tours), tour.title)
    with store.connect() as conn:
        store.init_schema(conn)
        log.info("upserted %d tours", store.upsert_ski_tours(conn, records))
        if args.no_embed:
            return 0
        pending = store.ski_tours_missing_embeddings(conn)
        if pending:
            vectors = embed.embed_documents([row["card"] for row in pending])
            store.save_ski_embeddings(conn, [(row["id"], v) for row, v in zip(pending, vectors)])
        log.info("embedded %d tours", len(pending))
    return 0


if __name__ == "__main__":
    sys.exit(main())
