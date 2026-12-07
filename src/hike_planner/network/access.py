"""The public transport stop to use for a hike: the quickest walk, not the nearest point.

In the mountains the stop closest as the crow flies can be across a ridge. Walking
times over the marked trail network (with uphill slower than downhill) pick the stop a
hiker would really use, and give the walk to the start or from the end of the hike.
"""

from __future__ import annotations

import json

from hike_planner import geo
from hike_planner.network import route

SEARCH_M = 5000  # stops considered around the start or end of a hike
CANDIDATES = 25
MAX_SNAP_M = 300  # a stop or hike end farther than this from a trail is not used
FLAT_SPEED_MS = 1.1  # for the short bits between a stop or hike end and the trail
ANY_TRAIL = 2  # walks to and from a stop may use any marked trail type


def access_stop(lat: float, lon: float, *, to_hike: bool) -> dict | None:
    """The stop with the quickest walk to (to_hike) or from a hike end at lat/lon.

    Returns {"id", "name", "mode", "walk_min", "path": [[lat, lon], ...]} with the path
    walked in travel order, or None when the trail network has no answer.
    """
    east, north = geo.wgs84_to_lv95(lat, lon)
    point = f"ST_SetSRID(ST_MakePoint({float(east)}, {float(north)}), 2056)"
    box = f"ST_Expand({point}, {SEARCH_M + 2000})"
    edges = route._edges_sql(ANY_TRAIL, box, set())
    with route._connect() as conn:
        end = conn.execute(
            f"SELECT id, ST_Distance(geom, {point}) AS d FROM trail_nodes "
            f"ORDER BY geom <-> {point} LIMIT 1"
        ).fetchone()
        if end is None or end["d"] > MAX_SNAP_M:
            return None
        stops = conn.execute(
            f"""SELECT id, name, mode, node, snap_m FROM stops
                WHERE node IS NOT NULL AND snap_m <= %s AND ST_DWithin(geom, {point}, %s)
                ORDER BY geom <-> {point} LIMIT %s""",
            (MAX_SNAP_M, SEARCH_M, CANDIDATES),
        ).fetchall()
        if not stops:
            return None
        nodes = sorted({s["node"] for s in stops})
        # Walking direction matters: stop -> hike start, or hike end -> stop.
        sources, targets = (nodes, [end["id"]]) if to_hike else ([end["id"]], nodes)
        costs = conn.execute(
            "SELECT start_vid, end_vid, agg_cost FROM pgr_dijkstraCost(%s, %s::bigint[], %s::bigint[])",
            (edges, sources, targets),
        ).fetchall()
        by_node = {(c["start_vid"] if to_hike else c["end_vid"]): c["agg_cost"] for c in costs}
        if end["id"] in nodes:
            by_node[end["id"]] = 0.0
        walks = [
            (by_node[s["node"]] + (s["snap_m"] + end["d"]) / FLAT_SPEED_MS, s)
            for s in stops
            if s["node"] in by_node
        ]
        if not walks:
            return None
        seconds, best = min(walks, key=lambda w: w[0])
        path = (
            _path(conn, edges, best["node"], end["id"])
            if to_hike
            else _path(conn, edges, end["id"], best["node"])
        )
    return {
        "id": best["id"],
        "name": best["name"],
        "mode": best["mode"],
        "walk_min": round(seconds / 60),
        "path": path,
    }


def _path(conn, edges: str, source: int, target: int) -> list[list[float]]:
    """(lat, lon) points of the quickest walk from source to target node."""
    if source == target:
        return []
    row = conn.execute(
        """SELECT ST_AsGeoJSON(ST_Transform(ST_Simplify(ST_Force2D(
                    ST_MakeLine(CASE WHEN e.source = p.node THEN e.geom ELSE ST_Reverse(e.geom) END
                                ORDER BY p.seq)), 5), 4326), 6) AS line
           FROM pgr_dijkstra(%s, %s::bigint, %s::bigint) AS p
           JOIN trail_edges e ON e.id = p.edge""",
        (edges, source, target),
    ).fetchone()
    if not row or not row["line"]:
        return []
    return [[lat, lon] for lon, lat in json.loads(row["line"])["coordinates"]]
