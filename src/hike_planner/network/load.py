"""Load the marked Swiss hiking network into Postgres as a routing graph.

    hike-network                    # download (once) and load everything, about 2 minutes

Source: swissTLM3D Wanderwege from swisstopo (open data), a GeoPackage of about
409,000 path segments with 3D coordinates and the trail type of each segment.
The GeoPackage is plain SQLite, so it is read with the standard library.
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
import struct
import time
import zipfile
from itertools import pairwise
from pathlib import Path

import httpx

from hike_planner import geo
from hike_planner.config import CACHE_DIR, ROOT, USER_AGENT
from hike_planner.rag import store

log = logging.getLogger(__name__)

URL = (
    "https://data.geo.admin.ch/ch.swisstopo.swisstlm3d-wanderwege/swisstlm3d-wanderwege/"
    "swisstlm3d-wanderwege_2056_5728.gpkg.zip"
)
DIR = CACHE_DIR / "wanderwege"
RANKS = {"Wanderweg": 0, "Bergwanderweg": 1, "Alpinwanderweg": 2}
SKIP = {"Faehre"}  # ferry crossings are part of some trails but cannot be walked
NODE_GRID_M = 0.1  # segment ends closer than this are the same junction

Point3 = tuple[float, float, float]


def download() -> Path:
    gpkg = next(DIR.glob("*.gpkg"), None)
    if gpkg:
        return gpkg
    DIR.mkdir(parents=True, exist_ok=True)
    archive = DIR / "wanderwege.gpkg.zip"
    log.info("downloading the hiking network (about 190 MB)")
    with httpx.stream("GET", URL, headers={"User-Agent": USER_AGENT}, timeout=600) as r:
        r.raise_for_status()
        with archive.open("wb") as f:
            for chunk in r.iter_bytes():
                f.write(chunk)
    with zipfile.ZipFile(archive) as z:
        z.extractall(DIR)
    return next(DIR.glob("*.gpkg"))


def read_segments(gpkg: Path):
    """Yield (rank, surface, points) for every walkable segment."""
    db = sqlite3.connect(f"file:{gpkg}?mode=ro", uri=True)
    rows = db.execute("SELECT wanderwege, objektart, geom FROM tlm_strassen_strasse")
    for category, surface, blob in rows:
        if category not in RANKS or surface in SKIP or blob is None:
            continue
        points = parse_gpkg_linestring(blob)
        if len(points) >= 2:
            yield RANKS[category], surface, points


def parse_gpkg_linestring(blob: bytes) -> list[Point3]:
    """Points of a GeoPackage LineString Z (GPKG header + ISO WKB)."""
    envelope = (blob[3] >> 1) & 0b111
    offset = 8 + {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}[envelope]
    order = "<" if blob[offset] == 1 else ">"
    geometry_type, count = struct.unpack_from(order + "II", blob, offset + 1)
    if geometry_type not in (1002, 0x80000002):
        raise ValueError(f"expected LineString Z, got WKB type {geometry_type}")
    flat = struct.unpack_from(order + "d" * 3 * count, blob, offset + 9)
    return [(flat[i], flat[i + 1], flat[i + 2]) for i in range(0, len(flat), 3)]


def ewkb_hex(points: list[Point3], srid: int = 2056) -> str:
    """LineString Z as hex EWKB, which PostGIS reads directly in COPY."""
    header = struct.pack("<BIII", 1, 2 | 0x80000000 | 0x20000000, srid, len(points))
    return (header + struct.pack(f"<{3 * len(points)}d", *(c for p in points for c in p))).hex()


def segment_stats(points: list[Point3]) -> dict:
    """Length, climb and walking time in both directions."""
    profile, distance = [(0.0, points[0][2])], 0.0
    for (e1, n1, _), (e2, n2, z2) in pairwise(points):
        distance += ((e2 - e1) ** 2 + (n2 - n1) ** 2) ** 0.5
        profile.append((distance, z2))
    reverse = [(distance - d, z) for d, z in reversed(profile)]
    altitudes = [z for _, z in profile]
    return {
        "length_m": distance,
        "ascent_m": sum(max(0.0, b - a) for a, b in pairwise(altitudes)),
        "descent_m": sum(max(0.0, a - b) for a, b in pairwise(altitudes)),
        "max_alt_m": max(altitudes),
        "cost_s": geo.hiking_time_h(profile) * 3600,
        "reverse_cost_s": geo.hiking_time_h(reverse) * 3600,
    }


def load(gpkg: Path) -> None:
    nodes: dict[tuple[int, int], int] = {}
    node_rank: list[int] = []
    node_xy: list[tuple[float, float]] = []

    def node(e: float, n: float, rank: int) -> int:
        key = (round(e / NODE_GRID_M), round(n / NODE_GRID_M))
        if key not in nodes:
            nodes[key] = len(node_rank)
            node_rank.append(rank)
            node_xy.append((e, n))
        node_id = nodes[key]
        node_rank[node_id] = min(node_rank[node_id], rank)
        return node_id

    with store.connect() as conn:
        conn.execute((ROOT / "sql" / "network.sql").read_text())
        started, count = time.monotonic(), 0
        columns = (
            "id, source, target, rank, surface, length_m, ascent_m, descent_m, max_alt_m, "
            "cost_s, reverse_cost_s, geom"
        )
        with conn.cursor().copy(f"COPY trail_edges ({columns}) FROM STDIN") as copy:
            for rank, surface, points in read_segments(gpkg):
                s = segment_stats(points)
                if s["length_m"] <= 0:
                    continue
                source = node(points[0][0], points[0][1], rank)
                target = node(points[-1][0], points[-1][1], rank)
                copy.write_row(
                    (
                        count,
                        source,
                        target,
                        rank,
                        surface,
                        s["length_m"],
                        s["ascent_m"],
                        s["descent_m"],
                        s["max_alt_m"],
                        s["cost_s"],
                        s["reverse_cost_s"],
                        ewkb_hex(points),
                    )
                )
                count += 1
                if count % 50_000 == 0:
                    log.info("%d segments (%.0f s)", count, time.monotonic() - started)
        with conn.cursor().copy("COPY trail_nodes (id, min_rank, geom) FROM STDIN") as copy:
            for node_id, ((e, n), rank) in enumerate(zip(node_xy, node_rank, strict=True)):
                copy.write_row((node_id, rank, f"SRID=2056;POINT({e} {n})"))
        log.info("%d segments and %d junctions loaded, indexing", count, len(node_rank))
        conn.execute("CREATE INDEX trail_edges_geom ON trail_edges USING gist (geom)")
        conn.execute("CREATE INDEX trail_nodes_geom ON trail_nodes USING gist (geom)")
        conn.execute("ANALYZE trail_edges; ANALYZE trail_nodes")
        conn.commit()
    log.info("done in %.0f s", time.monotonic() - started)


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    load(download())
    return 0
