"""The Swiss rail network, to draw train legs along the real tracks.

    hike-rail                       # download (once) and load, a few seconds

Source: Schienennetz from the Federal Office of Transport (BAV, open data), a
GeoPackage of about 3,500 track sections between 3,250 stations and junctions.
Its station numbers are the ones the timetable API uses, so a train leg is routed
through the stops it serves. Legs the network does not cover (buses, boats, cable
cars, some mountain railways) keep straight lines between their stops.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sqlite3
from functools import lru_cache
from itertools import pairwise
from pathlib import Path

import httpx

from hike_planner.config import CACHE_DIR, ROOT, USER_AGENT
from hike_planner.rag import store

log = logging.getLogger(__name__)

URL = "https://data.geo.admin.ch/ch.bav.schienennetz/schienennetz/schienennetz_2056_de.gpkg"
PATH = CACHE_DIR / "schienennetz" / "schienennetz_2056_de.gpkg"
# A routed section longer than this times the straight distance (plus a margin) is
# probably a wrong turn through the network: draw the straight line instead.
MAX_DETOUR = 2.5
DETOUR_MARGIN_M = 3000
SIMPLIFY_M = 5

Stop = tuple[int | None, float, float]  # (uic, lat, lon)


def download() -> Path:
    if not PATH.exists():
        PATH.parent.mkdir(parents=True, exist_ok=True)
        log.info("downloading %s", URL)
        with httpx.stream("GET", URL, headers={"User-Agent": USER_AGENT}, timeout=120) as r:
            r.raise_for_status()
            with PATH.open("wb") as f:
                for chunk in r.iter_bytes():
                    f.write(chunk)
    return PATH


def gpkg_wkb(blob: bytes) -> bytes:
    """The WKB inside a GeoPackage geometry (strip the GPKG header)."""
    envelope = (blob[3] >> 1) & 0b111
    return blob[8 + {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}[envelope] :]


def load(gpkg: Path) -> None:
    db = sqlite3.connect(f"file:{gpkg}?mode=ro", uri=True)
    oids = {}
    with store.connect() as conn:
        conn.execute((ROOT / "sql" / "rail.sql").read_text())
        nodes = db.execute(
            "SELECT interlis_oid, Betriebspunkt_Nummer, Betriebspunkt_Name, geom FROM Netzknoten"
        )
        for i, (oid, uic, name, blob) in enumerate(nodes):
            oids[oid] = i
            conn.execute(
                "INSERT INTO rail_nodes VALUES (%s, %s, %s, "
                "ST_GeometryN(ST_Force2D(ST_GeomFromWKB(%s, 2056)), 1))",
                (i, uic, name, gpkg_wkb(blob)),
            )
        segments = db.execute("SELECT rAnfangsknoten, rEndknoten, geom FROM Netzsegment")
        skipped = 0
        for i, (start, end, blob) in enumerate(segments):
            if start not in oids or end not in oids or blob is None:
                skipped += 1
                continue
            # Curves (arcs) become line segments; parts are merged into one line.
            row = conn.execute(
                "SELECT ST_LineMerge(ST_CurveToLine(ST_Force2D(ST_GeomFromWKB(%s, 2056)))) AS g",
                (gpkg_wkb(blob),),
            ).fetchone()
            conn.execute(
                "INSERT INTO rail_edges SELECT %s, %s, %s, ST_Length(g), g "
                "FROM (SELECT %s::geometry AS g) AS line WHERE GeometryType(g) = 'LINESTRING'",
                (i, oids[start], oids[end], row["g"]),
            )
        # Make every line run from its source node, so a path can be joined in order.
        conn.execute(
            """UPDATE rail_edges e SET geom = ST_Reverse(e.geom) FROM rail_nodes n
               WHERE n.id = e.source
                 AND ST_Distance(ST_StartPoint(e.geom), n.geom)
                   > ST_Distance(ST_EndPoint(e.geom), n.geom)"""
        )
        conn.execute("CREATE INDEX rail_nodes_uic ON rail_nodes (uic)")
        conn.execute("CREATE INDEX rail_nodes_geom ON rail_nodes USING gist (geom)")
        conn.execute("ANALYZE rail_edges; ANALYZE rail_nodes")
        count = conn.execute("SELECT count(*) AS n FROM rail_edges").fetchone()["n"]
        conn.commit()
    log.info("%d nodes, %d track sections loaded (%d skipped)", len(oids), count, skipped)


def leg_path(stops: list[Stop]) -> list[tuple[float, float]]:
    """(lat, lon) points of a leg through its stops, along the tracks where possible."""
    return [tuple(p) for p in _leg_path(tuple(stops))]


@lru_cache(maxsize=2048)
def _leg_path(stops: tuple[Stop, ...]) -> list[list[float]]:
    straight = [[lat, lon] for _, lat, lon in stops]
    if len(stops) < 2:
        return straight
    try:
        with store.connect() as conn:
            nodes = _nodes(conn, [uic for uic, _, _ in stops if uic is not None])
            # Stops the network does not know (a halt, a bus stop) are skipped when they
            # lie between known stations, and joined with straight lines at the ends.
            known = [i for i, (uic, _, _) in enumerate(stops) if uic in nodes]
            known = [
                i
                for n, i in enumerate(known)
                if n == 0 or nodes[stops[i][0]] != nodes[stops[known[n - 1]][0]]
            ]
            if len(known) < 2:
                return straight
            sections = _route(conn, [nodes[stops[i][0]] for i in known])
    except Exception:
        log.warning("rail routing failed", exc_info=True)
        return straight
    points = straight[: known[0] + 1]
    for n, (i, j) in enumerate(pairwise(known)):
        section = sections.get(n + 1)
        crow = _distance_m(*straight[i], *straight[j])
        if section and section[0] <= crow * MAX_DETOUR + DETOUR_MARGIN_M:
            points += section[1][1:]
        else:
            points += straight[i + 1 : j + 1]
    return points + straight[known[-1] + 1 :]


def _nodes(conn, uics: list[int]) -> dict[int, int]:
    rows = conn.execute(
        "SELECT DISTINCT ON (uic) uic, id FROM rail_nodes WHERE uic = ANY(%s) ORDER BY uic, id",
        (uics,),
    ).fetchall()
    return {r["uic"]: r["id"] for r in rows}


def _route(conn, vias: list[int]) -> dict[int, tuple[float, list[list[float]]]]:
    """Track path between consecutive nodes: {pair number from 1: (metres, points)}."""
    rows = conn.execute(
        """WITH via AS (
             SELECT * FROM pgr_dijkstraVia(
               'SELECT id, source, target, length_m AS cost, length_m AS reverse_cost
                FROM rail_edges',
               %s::bigint[], directed => false, strict => false, U_turn_on_edge => true)
           ), steps AS (
             SELECT v.path_id, v.seq, e.length_m,
                    CASE WHEN e.source = v.node THEN e.geom ELSE ST_Reverse(e.geom) END AS geom
             FROM via v JOIN rail_edges e ON e.id = v.edge
           )
           SELECT path_id, sum(length_m) AS length_m,
                  ST_AsGeoJSON(ST_Transform(
                    ST_Simplify(ST_MakeLine(geom ORDER BY seq), %s), 4326), 6) AS line
           FROM steps GROUP BY path_id""",
        (vias, SIMPLIFY_M),
    ).fetchall()
    return {
        r["path_id"]: (
            r["length_m"],
            [[lat, lon] for lon, lat in json.loads(r["line"])["coordinates"]],
        )
        for r in rows
    }


def _distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    x = math.radians(lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2))
    return 6_371_000 * math.hypot(x, math.radians(lat2 - lat1))


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    load(download())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
