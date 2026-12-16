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
    # The way down. "same_way": back along the track. "other_line": down `descent_track`
    # to another place (a traverse). "elsewhere": the SAC describes a descent to another
    # place (descent_m) but the file has no line for it.
    descent_kind: str = "same_way"
    descent_name: str = ""
    descent_m: int = 0
    descent_track: list[tuple[float, float]] | None = None
    descent_id: str = ""  # the SAC route of the descent line, for its link

    @property
    def title(self) -> str:
        if self.descent_kind == "other_line":
            return f"{self.summit} · {self.name} · {self.descent_name}"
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


DESCENT_WORDS = ("abfahrt", "descent", "descente", "discesa")
ELSEWHERE_M = 150  # the SAC's descent this much longer than the climb: it ends lower, elsewhere


def is_descent(name: str | None) -> bool:
    return any(word in (name or "").casefold() for word in DESCENT_WORDS)


def read_tours(only: list[str] | None = None) -> list[Tour]:
    """The described tours (with a grade); the rest of the file is the network without text.

    Some routes are only a descent to another village, with no climb of their own. Each is
    joined to an ascent of the same summit, the one starting nearest its bottom (the
    shortest way between the two villages), and becomes a traverse. Unpaired ones are left
    out: going up a descent line is not a described tour.
    """
    download()
    db = sqlite3.connect(GPKG)
    rows = db.execute(
        "SELECT sacid, name, name_en, target_name, target_altitude, difficulty_de, "
        "ascent_altitude, ascent_time, descent_altitude, url_sac_en, geom FROM ski_routes_2056 "
        "WHERE difficulty_de IS NOT NULL ORDER BY sacid"
    ).fetchall()
    ascents: list[Tour] = []
    descents: list[Tour] = []
    for sacid, name, name_en, summit, summit_alt, grade, ascent, minutes, down, url, blob in rows:
        track = chain(lines_from_gpkg(blob))
        if len(track) < 2:
            continue
        tour = Tour(
            id=f"{ID_PREFIX}{sacid}",
            name=name_en or name,
            summit=summit or name,
            summit_alt_m=round(summit_alt or 0),
            grade=grade,
            ascent_m=int(ascent or 0),
            ascent_min=int(minutes or 0),
            sac_url=url or "",
            track=track,
            descent_m=int(down or 0),
        )
        if ascent is None and is_descent(name_en or name):
            descents.append(tour)
            continue
        if tour.descent_m - tour.ascent_m > ELSEWHERE_M or is_descent(tour.name):
            tour.descent_kind = "elsewhere"
        else:
            tour.descent_m = 0  # the same way: the climb
        ascents.append(tour)

    by_summit: dict[str, list[Tour]] = {}
    for tour in ascents:
        by_summit.setdefault(tour.summit, []).append(tour)
    traverses = []
    for descent in descents:
        options = by_summit.get(descent.summit)
        if not options:
            log.info("no ascent to %s for the descent %s", descent.summit, descent.id)
            continue
        up = min(options, key=lambda t: valley_gap(t.track, descent.track))
        worst = max((up.grade, descent.grade), key=lambda g: grade_rank(g) or 0)
        traverses.append(
            Tour(
                id=descent.id,  # the descent makes the traverse: one tour per descent
                name=up.name,
                summit=up.summit,
                summit_alt_m=up.summit_alt_m or descent.summit_alt_m,
                grade=worst,
                ascent_m=up.ascent_m,
                ascent_min=up.ascent_min,
                sac_url=descent.sac_url or up.sac_url,
                track=up.track,
                descent_kind="other_line",
                descent_name=descent.name,
                descent_track=descent.track,
                descent_id=up.id,
            )
        )
    tours = sorted(ascents + traverses, key=lambda t: int(t.id.removeprefix(ID_PREFIX)))
    return [t for t in tours if not only or t.id in only]


def valley_ends(
    a: list[tuple[float, float]], b: list[tuple[float, float]]
) -> tuple[tuple[float, float], tuple[float, float]]:
    """Two lines to the same summit meet at the top: the closest pair of ends is the
    summit, the other two the valleys, each line's own."""
    ends = [(i, j) for i in (0, -1) for j in (0, -1)]
    i, j = min(ends, key=lambda e: math.dist(a[e[0]], b[e[1]]))
    return a[-1 - i], b[-1 - j]  # index 0 <-> -1


def valley_gap(a: list[tuple[float, float]], b: list[tuple[float, float]]) -> float:
    """How far apart the two lines' valley ends are."""
    return math.dist(*valley_ends(a, b))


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


def _oriented(track: list[tuple[float, float]], uphill: bool):
    """The terrain samples of a line, run uphill (the way up) or downhill (the way down)."""
    samples = terrain.analyse(track, geo.lv95_to_wgs84)
    if (samples[0].alt > samples[-1].alt) == uphill:  # running the wrong way: turn it
        track = track[::-1]
        samples = terrain.analyse(track, geo.lv95_to_wgs84)
    return track, samples


def _sections(samples, way: str, offset_km: float = 0.0) -> list[dict]:
    found = []
    for section in terrain.sections(samples):
        d = section.__dict__ | {"way": way}
        d["from_km"] = round(d["from_km"] + offset_km, 2)
        d["to_km"] = round(d["to_km"] + offset_km, 2)
        found.append(d)
    return found


def build(tour: Tour) -> dict:
    track, samples = _oriented(tour.track, uphill=True)
    sections = _sections(samples, "up")
    start, top = samples[0], max(samples, key=lambda s: s.alt)
    steep_m = sum(terrain.STEP_M for s in samples if s.on_track)
    profile = [[s.km, round(s.alt), round(s.lat, 6), round(s.lon, 6), s.on_track] for s in samples]
    up_km = samples[-1].km
    wildlife_track = list(track)
    end = None
    descent: dict = {"kind": tour.descent_kind}
    descent_m = None
    if tour.descent_kind == "other_line" and tour.descent_track:
        down_track, down = _oriented(tour.descent_track, uphill=False)
        sections += _sections(down, "down", up_km)
        profile += [
            [round(up_km + s.km, 2), round(s.alt), round(s.lat, 6), round(s.lon, 6), s.on_track]
            for s in down
        ]
        end = down[-1]
        top = max([top, *down], key=lambda s: s.alt)
        descent_m = round(top.alt - end.alt)
        descent |= {
            "name": tour.descent_name,
            "from_km": round(up_km, 2),
            "km": round(down[-1].km, 1),
        }
        wildlife_track += down_track
    elif tour.descent_kind == "elsewhere":
        descent_m = tour.descent_m or None
        descent |= {"name": tour.name}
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
        "distance_km": round(up_km, 1),
        "ascent_m": ascent_m,
        "ascent_min": tour.ascent_min or uphill_minutes(up_km, ascent_m),
        "start_alt_m": round(start.alt),
        "max_alt_m": tour.summit_alt_m or round(top.alt),
        "start_lat": start.lat,
        "start_lon": start.lon,
        "top_lat": top.lat,
        "top_lon": top.lon,
        "end_lat": end.lat if end else None,
        "end_lon": end.lon if end else None,
        "end_alt_m": round(end.alt) if end else None,
        "descent_m": descent_m,
        "descent": descent,
        "steep_m": steep_m,
        # The way down counts too: it is skied over the same kind of slopes.
        "max_class": max((s["steepest"] for s in sections), default=0),
        "max_class_on_track": max((s["steepest_on_track"] for s in sections), default=0),
        "sections": sections,
        "wildlife": wildlife_areas(wildlife_track),
        "profile": profile,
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
    lines.append(descent_text(r))
    if r["wildlife"]:
        lines.append("Crosses wildlife rest areas: " + ", ".join(a["name"] for a in r["wildlife"]))
    return "\n".join(lines)


def descent_text(r: dict) -> str:
    """How the tour comes down, for the card and the model."""
    d = r.get("descent") or {"kind": "same_way"}
    if d["kind"] == "other_line":
        return (
            f"A traverse: down another way, {d['name']}, {r['descent_m']} m of descent to "
            f"{r['end_alt_m']} m, ending at another place than the start."
        )
    if d["kind"] == "elsewhere":
        return (
            f"Down to another place than the start ({r['descent_m']} m of descent); the way "
            "down is described by the SAC but not drawn here."
        )
    return "Down the same way as up, back to the start."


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
        if not args.only and not args.limit:  # a full run: drop tours no longer built
            kept = {r["id"] for r in records} | {t.id for t in tours}  # a failed build stays
            log.info("deleted %d old tours", store.delete_ski_tours_except(conn, kept))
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
