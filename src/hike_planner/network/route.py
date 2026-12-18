"""Custom hikes on the marked trail network: place names in, a walkable route out.

    hike-route Lauterbrunnen Griesalp
    hike-route Lauterbrunnen Mürren Griesalp --max-trail mountain
    hike-route --loop --hours 5 Grindelwald          # a 5-hour loop
    hike-route --loop Grindelwald Bachalpsee         # a loop through chosen places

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
import math
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import pairwise

import psycopg

from hike_planner import geo
from hike_planner.http import cached_json
from hike_planner.rag import store, wikidata

SEARCH = "https://api3.geo.admin.ch/rest/services/api/SearchServer"
FIND = "https://api3.geo.admin.ch/rest/services/api/MapServer/find"
TRAILS = {"hiking": 0, "mountain": 1, "alpine": 2}
TRAIL_LABELS = {
    0: "hiking trail (yellow)",
    1: "mountain trail (red-white)",
    2: "alpine trail (blue-white)",
}
# Named places first; a municipality's point is the middle of its area, often far from the village.
ORIGIN_ORDER = {"gazetteer": 0, "gg25": 1, "zipcode": 2, "address": 3}
MIN_NAME_MATCH = 0.75
EXACT_MATCH = 0.95
MAX_SNAP_M = 1500  # a place further than this from any allowed trail is not on the network
SEARCH_MARGIN_M = 8000
REUSE_PENALTY = 4  # on the way back, already walked segments cost this many times more
LOOP_SECTORS = 8  # turnaround candidates: one per compass direction
MIN_LOOP_HOURS, MAX_LOOP_HOURS = 1, 9
QUERY_TIMEOUT_S = 20


class RouteError(ValueError):
    """Something the caller can fix: unknown place, no trail nearby, no path."""


@dataclass
class Place:
    query: str
    name: str
    east: float
    north: float
    is_municipality: bool = False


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
    edges: list[int] = field(default_factory=list)
    title: str | None = None  # e.g. "Loop from Grindelwald"; default: the places in order
    repeated_m: float = 0.0  # length walked twice (loops)
    target_hours: float | None = None

    @property
    def name(self) -> str:
        return self.title or " → ".join(p.name for p in self.places)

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
        repeated = (
            f" {self.repeated_m / 1000:.1f} km of it is walked twice."
            if self.repeated_m >= 200
            else ""
        )
        return (
            f"{self.name}: {self.length_m / 1000:.1f} km, +{self.ascent_m:.0f} m / "
            f"-{self.descent_m:.0f} m, highest point {self.max_alt_m:.0f} m, walking time "
            f"about {self.hiking_time_min // 60}h{self.hiking_time_min % 60:02d} without breaks. "
            f"Trails: {trails}.{repeated}"
        )


def to_record(route: Route) -> tuple[dict, list[list[float]]]:
    """A custom route as a route row (same fields as an official stage) plus its profile."""
    # The path itself identifies the route: two loops with the same name never collide.
    key = json.dumps([route.name, route.max_rank, route.edges]).encode()
    profile = route.profile()
    trails = [
        f"{TRAIL_LABELS[r]} {m / 1000:.1f} km"
        for r, m in sorted(route.meters_by_rank.items())
        if m >= 50
    ]
    record = {
        # A short stable id, not security (changing it would change every stored id).
        # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
        "id": store.CUSTOM_PREFIX + hashlib.sha1(key, usedforsecurity=False).hexdigest()[:10],
        "title": route.name,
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
        "trails": {str(r): round(m) for r, m in route.meters_by_rank.items()},
        "repeated_km": round(route.repeated_m / 1000, 1),
    }
    return record, profile


def find_place(name: str) -> Place:
    """The best match for a Swiss place name; raises RouteError if nothing matches well.

    Tries, in order: an exact match in swisstopo's place search (towns, villages,
    localities), an exact name in swissNAMES3D (passes, huts, peaks), a Wikidata place
    (lakes, waterfalls, summits under their usual names, e.g. "Bachalpsee"), and finally
    a close match in the place search, so typos still work.
    """
    located = _search_locations(name)
    exact = [c for c in located if c[0] >= EXACT_MATCH]
    if exact:
        return _pick_exact([place for _, place, _ in exact])
    for lookup in (_swissnames, _wikidata):
        place = lookup(name)
        if place:
            return place
    close = [c for c in located if c[0] >= MIN_NAME_MATCH]
    if close:
        return close[0][1]
    seen = list(dict.fromkeys(c[1].name for c in located[:5]))
    hint = f" Closest names found: {', '.join(seen)}." if seen else ""
    raise RouteError(f"No Swiss place called {name!r}.{hint} Try another spelling.")


def _pick_exact(places: list[Place]) -> Place:
    """Among places with the exact name, prefer the village inside the same-named municipality.

    "Grindelwald" is a municipality in Bern and also a hamlet in Lucerne: the hiker means
    the village in the municipality. A municipality's own point is the middle of its
    area, so the nearest named place to it is used instead.
    """
    municipality = next((p for p in places if p.is_municipality), None)
    named = [p for p in places if not p.is_municipality]
    if municipality is None or not named:
        return places[0]
    return min(
        named, key=lambda p: (p.east - municipality.east) ** 2 + (p.north - municipality.north) ** 2
    )


def _search_locations(name: str) -> list[tuple[float, Place, int]]:
    """(name similarity, place, origin order) from the place search, best first.

    Named places come before municipalities (a municipality's point is the middle of its
    area); otherwise swisstopo's own relevance order is kept.
    """
    response = cached_json(
        "geoadmin-search",
        "GET",
        SEARCH,
        params={"searchText": name, "type": "locations", "sr": 2056, "limit": 10},
    )
    found = []
    for i, result in enumerate(response.get("results", [])):
        attrs = result["attrs"]
        label = place_name(attrs["label"])
        score = _similarity(name, label)
        order = ORIGIN_ORDER.get(attrs.get("origin"), 9)
        place = Place(name, label, attrs["y"], attrs["x"], attrs.get("origin") == "gg25")
        found.append((-round(score, 2), order, i, place))
    return [(-neg, place, order) for neg, order, _, place in sorted(found, key=lambda f: f[:3])]


def _swissnames(name: str) -> Place | None:
    response = cached_json(
        "geoadmin-names",
        "GET",
        FIND,
        params={
            "layer": "ch.swisstopo.swissnames3d",
            "searchField": "name",
            "searchText": name,
            "contains": "false",
            "sr": 2056,
            "returnGeometry": "true",
        },
    )
    for result in response.get("results", []):
        points = (result.get("geometry") or {}).get("points")
        if points:
            east, north = points[0][:2]
            return Place(name, result["attributes"].get("name") or name, east, north)
    return None


def _wikidata(name: str) -> Place | None:
    best = None
    for p in wikidata.download_places():
        for title in p.titles.values():
            score = _similarity(name, title.split(" (")[0])
            if score >= EXACT_MATCH and (best is None or score > best[0]):
                best = (score, title, p)
    if best is None:
        return None
    _, title, p = best
    east, north = geo.wgs84_to_lv95(p.lat, p.lon)
    return Place(name, title, east, north)


def _similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a.casefold().strip(), b.casefold().strip()).ratio()


def plan(names: list[str], max_trail: str = "mountain") -> Route:
    """The quickest walk through `names` in order, on trails up to `max_trail` difficulty."""
    if len(names) < 2:
        raise RouteError("Give at least a start and an end.")
    if max_trail not in TRAILS:
        raise RouteError(f"max_trail must be one of {', '.join(TRAILS)}.")
    max_rank = TRAILS[max_trail]
    places = [find_place(n) for n in names]
    route = Route(places, max_rank)
    with _connect() as conn:
        nodes = [_snap(conn, p, max_rank) for p in places]
        for (a, b), (pa, pb) in zip(pairwise(nodes), pairwise(places), strict=True):
            _append(route, _path(conn, a, b, max_rank, _box([pa, pb]), set(), pa, pb))
    return route


def plan_loop(
    start_name: str,
    hours: float | None = None,
    via_names: list[str] | None = None,
    max_trail: str = "mountain",
) -> Route:
    """The best loop from `plan_loops`."""
    return plan_loops(start_name, hours, via_names, max_trail, count=1)[0]


def plan_loops(
    start_name: str,
    hours: float | None = None,
    via_names: list[str] | None = None,
    max_trail: str = "mountain",
    count: int = 3,
) -> list[Route]:
    """Walks that come back to their start, avoiding walking the same path twice.

    With `via_names`: one loop through those places in order. Otherwise loops of about
    `hours`: candidate turnaround points at 35-50 % of the time, the furthest one per
    compass direction, each joined out and back; the `count` loops closest to the target
    time with the least path walked twice are returned, best first, each going a
    different way.
    """
    if max_trail not in TRAILS:
        raise RouteError(f"max_trail must be one of {', '.join(TRAILS)}.")
    if not via_names and not hours:
        raise RouteError("A loop needs a duration in hours or places to go through.")
    if hours and not MIN_LOOP_HOURS <= hours <= MAX_LOOP_HOURS:
        raise RouteError(f"Loops are planned for {MIN_LOOP_HOURS} to {MAX_LOOP_HOURS} hours.")
    max_rank = TRAILS[max_trail]
    start = find_place(start_name)
    with _connect() as conn:
        start_node = _snap(conn, start, max_rank)
        if via_names:
            vias = [find_place(n) for n in via_names]
            places = [start, *vias, start]
            nodes = [start_node, *(_snap(conn, p, max_rank) for p in vias), start_node]
            route = Route(places, max_rank, title=_loop_title(start, vias))
            box = _box(places)
            for (a, b), (pa, pb) in zip(pairwise(nodes), pairwise(places), strict=True):
                _append(route, _path(conn, a, b, max_rank, box, set(route.edges), pa, pb))
            return [route]

        target_s = hours * 3600
        # Half the loop at most 5 km/h as the crow flies: nothing outside can be reached.
        box = _box([start], margin=0.5 * hours * 5000 + 1000)
        scored = []
        for node in _turnaround_candidates(conn, start_node, max_rank, box, target_s):
            out = _path(conn, start_node, node, max_rank, box, set(), start, start)
            back = _path(
                conn, node, start_node, max_rank, box, {r["id"] for r in out}, start, start
            )
            route = Route([start, start], max_rank, title=f"Loop from {start.name}")
            route.target_hours = hours
            _append(route, out)
            _append(route, back)
            score = abs(route.seconds - target_s) / target_s + route.repeated_m / route.length_m
            scored.append((score, route))
        if not scored:
            raise RouteError(f"No loop of about {hours} h found from {start.name} on these trails.")
        scored.sort(key=lambda item: item[0])
        loops: list[Route] = []
        for _, route in scored:
            # A loop sharing most of its path with a better one is not another option.
            if all(_overlap(route, other) < 0.5 for other in loops):
                loops.append(route)
            if len(loops) == count:
                break
        for i, route in enumerate(loops[1:], start=2):
            route.title = f"Loop from {start.name} ({_direction(route)})"
        if len(loops) > 1:
            loops[0].title = f"Loop from {start.name} ({_direction(loops[0])})"
        return loops


def _overlap(a: Route, b: Route) -> float:
    shared = set(a.edges) & set(b.edges)
    return len(shared) / max(1, min(len(set(a.edges)), len(set(b.edges))))


def _direction(route: Route) -> str:
    """Where the loop goes, seen from its start: 'north', 'south-west', ..."""
    e0, n0, _ = route.points[0]
    far = max(route.points, key=lambda p: (p[0] - e0) ** 2 + (p[1] - n0) ** 2)
    angle = math.degrees(math.atan2(far[1] - n0, far[0] - e0)) % 360
    names = [
        "east",
        "north-east",
        "north",
        "north-west",
        "west",
        "south-west",
        "south",
        "south-east",
    ]
    return names[round(angle / 45) % 8]


@contextmanager
def _connect():
    """A connection whose queries give up after QUERY_TIMEOUT_S, as a RouteError."""
    with store.connect() as conn:
        conn.execute(f"SET statement_timeout = {QUERY_TIMEOUT_S * 1000}")
        try:
            yield conn
        except psycopg.errors.QueryCanceled as exc:
            raise RouteError(
                "Searching the trail network took too long. Try a shorter loop, "
                "or name a place to go through."
            ) from exc


def _loop_title(start: Place, vias: list[Place]) -> str:
    return f"Loop from {start.name} via {', '.join(p.name for p in vias)}"


def _turnaround_candidates(conn, start: int, max_rank: int, box: str, target_s: float) -> list[int]:
    """Junctions 35-50 % of the target time away, the furthest one per compass direction."""
    rows = conn.execute(
        """
        SELECT d.node, d.agg_cost, ST_X(n.geom) - ST_X(s.geom) AS dx, ST_Y(n.geom) - ST_Y(s.geom) AS dy
        FROM pgr_drivingDistance(%(edges)s, %(start)s, %(reach)s, directed => true) AS d
        JOIN trail_nodes n ON n.id = d.node
        JOIN trail_nodes s ON s.id = %(start)s
        WHERE d.agg_cost >= %(low)s
        """,
        {
            "edges": _edges_sql(max_rank, box, set()),
            "start": start,
            "reach": 0.5 * target_s,
            "low": 0.35 * target_s,
        },
    ).fetchall()
    best: dict[int, tuple[float, int]] = {}
    for r in rows:
        sector = int(
            (math.degrees(math.atan2(r["dy"], r["dx"])) + 360) % 360 // (360 / LOOP_SECTORS)
        )
        if sector not in best or r["agg_cost"] > best[sector][0]:
            best[sector] = (r["agg_cost"], r["node"])
    return [node for _, node in best.values()]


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


def _box(places: list[Place], margin: float | None = None) -> str:
    """SQL for the area around `places`: routing there only is far faster than nationwide."""
    es, ns = [p.east for p in places], [p.north for p in places]
    if margin is None:
        span = ((max(es) - min(es)) ** 2 + (max(ns) - min(ns)) ** 2) ** 0.5
        margin = max(SEARCH_MARGIN_M, 0.5 * span)
    return f"ST_Expand(ST_MakeEnvelope({min(es)}, {min(ns)}, {max(es)}, {max(ns)}, 2056), {margin})"


def _edges_sql(max_rank: int, box: str, penalized: set[int]) -> str:
    cost, reverse = "cost_s", "reverse_cost_s"
    if penalized:
        ids = "'{" + ",".join(str(int(i)) for i in sorted(penalized)) + "}'::bigint[]"
        cost = f"CASE WHEN id = ANY({ids}) THEN cost_s * {REUSE_PENALTY} ELSE cost_s END"
        reverse = f"CASE WHEN id = ANY({ids}) THEN reverse_cost_s * {REUSE_PENALTY} ELSE reverse_cost_s END"
    return (
        f"SELECT id, source, target, {cost} AS cost, {reverse} AS reverse_cost "
        f"FROM trail_edges WHERE rank <= {max_rank} AND geom && {box}"
    )


def _path(
    conn, start: int, end: int, max_rank: int, box: str, penalized: set[int], a: Place, b: Place
) -> list[dict]:
    """The segments of the quickest path, in walking order."""
    if start == end:
        return []
    rows = conn.execute(
        """
        SELECT p.seq, p.node, e.id, e.source, e.rank, e.length_m, e.max_alt_m,
               e.ascent_m, e.descent_m, e.cost_s, e.reverse_cost_s,
               ST_AsGeoJSON(e.geom) AS geom
        FROM pgr_dijkstra(%(edges)s, %(start)s, %(end)s, directed => true) AS p
        JOIN trail_edges e ON e.id = p.edge
        ORDER BY p.seq
        """,
        {"edges": _edges_sql(max_rank, box, penalized), "start": start, "end": end},
    ).fetchall()
    if not rows:
        raise RouteError(
            f"No walkable path from {a.name} to {b.name} on the allowed trails. "
            "Allowing mountain or alpine trails may help."
        )
    return rows


def _append(route: Route, rows: list[dict]) -> None:
    """Add path segments to the route, in their walking direction."""
    walked = set(route.edges)
    for r in rows:
        forward = r["node"] == r["source"]
        coords = json.loads(r["geom"])["coordinates"]
        if not forward:
            coords.reverse()
        if r["id"] in walked:
            route.repeated_m += r["length_m"]
        route.edges.append(r["id"])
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
    parser.add_argument("--loop", action="store_true", help="come back to the first place")
    parser.add_argument("--hours", type=float, help="target walking time of a loop")
    args = parser.parse_args(argv)
    try:
        if args.loop:
            route = plan_loop(args.places[0], args.hours, args.places[1:], args.max_trail)
        else:
            route = plan(args.places, args.max_trail)
    except RouteError as exc:
        print(exc)
        return 1
    print(route.summary())
    return 0
