"""Custom hikes on the marked trail network: place names in, a walkable route out.

    hike-route Lauterbrunnen Griesalp
    hike-route Lauterbrunnen Mürren Griesalp --max-trail mountain

Places are found with swisstopo's place search, snapped to the nearest trail junction,
and joined with pgRouting's Dijkstra on walking time. Only the allowed trail types are
used: hiking trails (yellow) always, mountain trails (red-white) and alpine trails
(blue-white) only when allowed.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import html
import json
import re
from dataclasses import dataclass, field
from itertools import pairwise

from hike_planner import geo
from hike_planner.http import cached_json
from hike_planner.rag import store

SEARCH = "https://api3.geo.admin.ch/rest/services/api/SearchServer"
TRAILS = {"hiking": 0, "mountain": 1, "alpine": 2}
TRAIL_LABELS = {
    0: "hiking trail (yellow)",
    1: "mountain trail (red-white)",
    2: "alpine trail (blue-white)",
}
# Named places first; a municipality's point is the middle of its area, often far from the village.
ORIGIN_ORDER = {"gazetteer": 0, "gg25": 1, "zipcode": 2, "address": 3}
MIN_NAME_MATCH = 0.75
MAX_SNAP_M = 1500  # a place further than this from any allowed trail is not on the network
SEARCH_MARGIN_M = 8000


class RouteError(ValueError):
    """Something the caller can fix: unknown place, no trail nearby, no path."""


@dataclass
class Place:
    query: str
    name: str
    east: float
    north: float


@dataclass
class Route:
    places: list[Place]
    max_rank: int
    length_m: float = 0.0
    ascent_m: float = 0.0
    descent_m: float = 0.0
    seconds: float = 0.0
    max_alt_m: float = 0.0
    meters_by_rank: dict[int, float] = field(default_factory=dict)
    points: list[tuple[float, float, float]] = field(default_factory=list)  # LV95 + altitude

    @property
    def hiking_time_min(self) -> int:
        return round(self.seconds / 60)

    def profile(self) -> list[list[float]]:
        """[distance km, altitude m, lat, lon] along the route, for the elevation chart."""
        out, distance = [], 0.0
        for i, (e, n, z) in enumerate(self.points):
            if i:
                pe, pn, _ = self.points[i - 1]
                distance += ((e - pe) ** 2 + (n - pn) ** 2) ** 0.5
            lat, lon = geo.lv95_to_wgs84(e, n)
            out.append([round(distance / 1000, 3), round(z), round(lat, 6), round(lon, 6)])
        return out

    def summary(self) -> str:
        trails = ", ".join(
            f"{TRAIL_LABELS[r]} {m / 1000:.1f} km"
            for r, m in sorted(self.meters_by_rank.items())
            if m >= 50
        )
        via = " -> ".join(p.name for p in self.places)
        return (
            f"{via}: {self.length_m / 1000:.1f} km, +{self.ascent_m:.0f} m / "
            f"-{self.descent_m:.0f} m, highest point {self.max_alt_m:.0f} m, walking time "
            f"about {self.hiking_time_min // 60}h{self.hiking_time_min % 60:02d} without breaks. "
            f"Trails: {trails}."
        )


def to_record(route: Route) -> tuple[dict, list[list[float]]]:
    """A custom route as a route row (same fields as an official stage) plus its profile."""
    key = json.dumps([[p.name for p in route.places], route.max_rank]).encode()
    profile = route.profile()
    trails = [
        f"{TRAIL_LABELS[r]} {m / 1000:.1f} km"
        for r, m in sorted(route.meters_by_rank.items())
        if m >= 50
    ]
    record = {
        "id": store.CUSTOM_PREFIX + hashlib.sha1(key).hexdigest()[:10],
        "title": " → ".join(p.name for p in route.places),
        "canton": None,
        "distance_km": round(route.length_m / 1000, 1),
        "ascent_m": round(route.ascent_m),
        "descent_m": round(route.descent_m),
        "max_alt_m": round(route.max_alt_m),
        "hiking_time_min": route.hiking_time_min,
        "start_lat": profile[0][2],
        "start_lon": profile[0][3],
        "end_lat": profile[-1][2],
        "end_lon": profile[-1][3],
        "card": "## Along the way\n- Trails: " + ", ".join(trails),
        "source_url": None,
        "custom": True,
    }
    return record, profile


def find_place(name: str) -> Place:
    """The best match for a Swiss place name; raises RouteError if nothing matches well."""
    response = cached_json(
        "geoadmin-search",
        "GET",
        SEARCH,
        params={"searchText": name, "type": "locations", "sr": 2056, "limit": 10},
    )
    candidates = []
    for result in response.get("results", []):
        attrs = result["attrs"]
        label = place_name(attrs["label"])
        score = difflib.SequenceMatcher(None, name.casefold(), label.casefold()).ratio()
        if score >= MIN_NAME_MATCH:
            rank = ORIGIN_ORDER.get(attrs.get("origin"), 9)
            candidates.append((rank, -score, label, attrs["y"], attrs["x"]))
    if not candidates:
        seen = list(dict.fromkeys(place_name(r["attrs"]["label"]) for r in response["results"][:5]))
        hint = f" Closest names found: {', '.join(seen)}." if seen else ""
        raise RouteError(f"No Swiss place called {name!r}.{hint} Try another spelling.")
    _, _, label, east, north = min(candidates)
    return Place(name, label, east, north)


def plan(names: list[str], max_trail: str = "mountain") -> Route:
    """The quickest walk through `names` in order, on trails up to `max_trail` difficulty."""
    if len(names) < 2:
        raise RouteError("Give at least a start and an end.")
    if max_trail not in TRAILS:
        raise RouteError(f"max_trail must be one of {', '.join(TRAILS)}.")
    max_rank = TRAILS[max_trail]
    places = [find_place(n) for n in names]
    route = Route(places, max_rank)
    with store.connect() as conn:
        nodes = [_snap(conn, p, max_rank) for p in places]
        for (a, b), (pa, pb) in zip(pairwise(nodes), pairwise(places), strict=True):
            _add_leg(conn, route, a, b, pa, pb)
    return route


def _snap(conn, place: Place, max_rank: int) -> int:
    row = conn.execute(
        """
        SELECT id, ST_Distance(geom, p) AS distance_m
        FROM trail_nodes, ST_SetSRID(ST_MakePoint(%(e)s, %(n)s), 2056) AS p
        WHERE min_rank <= %(rank)s
        ORDER BY geom <-> p
        LIMIT 1
        """,
        {"e": place.east, "n": place.north, "rank": max_rank},
    ).fetchone()
    if row is None or row["distance_m"] > MAX_SNAP_M:
        raise RouteError(f"No allowed trail within {MAX_SNAP_M} m of {place.name}.")
    return row["id"]


def _add_leg(conn, route: Route, start: int, end: int, a: Place, b: Place) -> None:
    if start == end:
        return
    # Route on the trails around the two places only: far faster than the whole country.
    margin = max(SEARCH_MARGIN_M, 0.5 * ((a.east - b.east) ** 2 + (a.north - b.north) ** 2) ** 0.5)
    box = (
        f"ST_Expand(ST_MakeEnvelope({min(a.east, b.east)}, {min(a.north, b.north)}, "
        f"{max(a.east, b.east)}, {max(a.north, b.north)}, 2056), {margin})"
    )
    edges_sql = (
        "SELECT id, source, target, cost_s AS cost, reverse_cost_s AS reverse_cost "
        f"FROM trail_edges WHERE rank <= {route.max_rank} AND geom && {box}"
    )
    rows = conn.execute(
        """
        SELECT p.seq, p.node, e.source, e.rank, e.length_m, e.max_alt_m,
               e.ascent_m, e.descent_m, e.cost_s, e.reverse_cost_s,
               ST_AsGeoJSON(e.geom) AS geom
        FROM pgr_dijkstra(%(edges)s, %(start)s, %(end)s, directed => true) AS p
        JOIN trail_edges e ON e.id = p.edge
        ORDER BY p.seq
        """,
        {"edges": edges_sql, "start": start, "end": end},
    ).fetchall()
    if not rows:
        raise RouteError(
            f"No walkable path from {a.name} to {b.name} on the allowed trails. "
            "Allowing mountain or alpine trails may help."
        )
    for r in rows:
        forward = r["node"] == r["source"]
        coords = json.loads(r["geom"])["coordinates"]
        if not forward:
            coords.reverse()
        route.length_m += r["length_m"]
        route.ascent_m += r["ascent_m"] if forward else r["descent_m"]
        route.descent_m += r["descent_m"] if forward else r["ascent_m"]
        route.seconds += r["cost_s"] if forward else r["reverse_cost_s"]
        route.max_alt_m = max(route.max_alt_m, r["max_alt_m"])
        route.meters_by_rank[r["rank"]] = route.meters_by_rank.get(r["rank"], 0) + r["length_m"]
        points = [tuple(c) for c in coords]
        route.points.extend(points[1:] if route.points else points)


def place_name(label: str) -> str:
    """The place name in a search label: '<i>Grat</i> <b>Gornergrat</b> (VS) - Zermatt' -> 'Gornergrat'."""
    bold = re.search(r"<b>(.*?)</b>", label)
    name = html.unescape(re.sub(r"<[^>]+>", "", bold.group(1) if bold else label))
    return re.sub(r"\s*\([A-Z]{2}\)$", "", name.split(" - ")[0]).strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("places", nargs="+", help="start, optional stops, end")
    parser.add_argument("--max-trail", default="mountain", choices=list(TRAILS))
    args = parser.parse_args(argv)
    try:
        route = plan(args.places, args.max_trail)
    except RouteError as exc:
        print(exc)
        return 1
    print(route.summary())
    return 0
