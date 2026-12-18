"""Generate hikes from the trail network to the places people hike to.

    hike-catalog                     # all of Switzerland
    hike-catalog --canton GR -n 50   # a sample, to try it out

Official stages cover a fraction of the marked trails. This builds the rest of the
catalogue: for every summit, pass, lake, hut, waterfall and viewpoint on a marked
trail, a hike up from the nearest useful public transport stop and down to another
one (or back to the same one), stored next to the official stages with a card and an
embedding, so one search covers both.

Sources (open data): swissNAMES3D (place names) from swisstopo, the federal list of
public transport stops (BAV), and the trail network loaded by `hike-network`.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import logging
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import httpx
from psycopg.types.json import Jsonb

from hike_planner import geo
from hike_planner.config import CACHE_DIR, ROOT, USER_AGENT
from hike_planner.network import route as network
from hike_planner.rag import cards, embed, geoadmin, store, wikidata

log = logging.getLogger(__name__)

NAMES_URL = (
    "https://data.geo.admin.ch/ch.swisstopo.swissnames3d/swissnames3d_2026/"
    "swissnames3d_2026_2056.csv.zip"
)
STOPS_URL = (
    "https://data.geo.admin.ch/ch.bav.haltestellen-oev/haltestellen-oev/"
    "haltestellen-oev_2056_de.csv.zip"
)

# Where hikes go: swissNAMES3D type -> (label, priority, max distance to a trail in m).
# Lakes are found by their label point, which can be in the middle of the lake.
DESTINATIONS = {
    "Hauptgipfel": ("summit", 0, 150),
    "Alpiner Gipfel": ("summit", 0, 150),
    "See": ("lake", 1, 400),
    "Huette": ("hut", 2, 150),
    "Pass": ("pass", 3, 100),
    "Wasserfall": ("waterfall", 4, 200),
    "Aussichtspunkt": ("viewpoint", 4, 150),
    "Gipfel": ("summit", 5, 150),
    "Haupthuegel": ("hill", 6, 150),
}
HUT_USES = {"Gasthof abgelegen", "Schutzhuette"}  # remote inns and mountain huts
NAME_KINDS = set(cards.PLACE_LABELS) | set(DESTINATIONS) | {"Seeteil", "Gletscher"}

# Canton of a stop from its municipality number (the BFS assigns them in canton blocks).
CANTON_BY_BFS = [
    ("ZH", 1, 299), ("BE", 301, 1000), ("LU", 1001, 1199), ("UR", 1201, 1299),
    ("SZ", 1301, 1399), ("OW", 1401, 1499), ("NW", 1501, 1599), ("GL", 1601, 1699),
    ("ZG", 1701, 1799), ("FR", 2001, 2399), ("SO", 2401, 2699), ("BS", 2701, 2759),
    ("BL", 2761, 2899), ("SH", 2901, 2999), ("AR", 3001, 3099), ("AI", 3101, 3199),
    ("SG", 3201, 3499), ("GR", 3501, 3999), ("AG", 4001, 4399), ("TG", 4401, 4999),
    ("TI", 5001, 5399), ("VD", 5401, 5999), ("VS", 6001, 6399), ("NE", 6401, 6599),
    ("GE", 6601, 6699), ("JU", 6701, 6899),
]  # fmt: skip

SKIP_MODES = {"Sesselbahn"}  # chairlifts: mostly for skiers, often closed in summer
STOP_SNAP_M = 300  # a stop further than this from any marked trail is not a trailhead
STOP_SEARCH_M = 10_000  # look for stops this far (straight line) from the destination
MIN_LEG_S = 20 * 60  # a stop a few minutes from the top (a cable car) is not a hike up
MIN_HIKE_S = 90 * 60
MAX_HIKE_S = 8 * 3600
MIN_STOP_GAP_M = 1500  # up and down stops closer than this: make it a loop instead
PROFILE_STEP_M = 25
WORKERS = 8
GENERATED_PREFIX = "gen-"


@dataclass
class Destination:
    name: str
    kind: str  # summit, lake, ...
    priority: int
    z: float
    node: int
    min_rank: int
    east: float
    north: float


@dataclass
class Stop:
    id: str
    name: str
    canton: str | None
    node: int
    east: float
    north: float


# --- Loading the inputs -------------------------------------------------------------


def _download(url: str, folder: str) -> Path:
    directory = CACHE_DIR / folder
    if not any(directory.glob("*.csv")):
        directory.mkdir(parents=True, exist_ok=True)
        archive = directory / "download.zip"
        log.info("downloading %s", url)
        with httpx.stream("GET", url, headers={"User-Agent": USER_AGENT}, timeout=600) as r:
            r.raise_for_status()
            with archive.open("wb") as f:
                for chunk in r.iter_bytes():
                    f.write(chunk)
        with zipfile.ZipFile(archive) as z:
            z.extractall(directory)
    return directory


def canton_for(bfs_number: str) -> str | None:
    if not bfs_number:
        return None
    n = int(bfs_number)
    return next((c for c, low, high in CANTON_BY_BFS if low <= n <= high), None)


def load_inputs(conn) -> None:
    conn.execute((ROOT / "sql" / "catalog.sql").read_text())
    names = _download(NAMES_URL, "swissnames")
    with conn.cursor().copy("COPY place_names (id, kind, usage, name, z, geom) FROM STDIN") as copy:
        count = 0
        for file in ("swissNAMES3D_PKT.csv", "swissNAMES3D_PLY.csv"):
            with (names / file).open(encoding="utf-8-sig") as f:
                for row in csv.DictReader(f, delimiter=";"):
                    kind, usage = row["OBJEKTART"], row.get("GEBAEUDENUTZUNG")
                    if usage in HUT_USES:
                        kind = "Huette"
                    if kind not in NAME_KINDS or row["NAMEN_TYP"] == "Exonym":
                        continue
                    z = float(row["Z"]) if row.get("Z") not in (None, "", "k_W") else None
                    geom = f"SRID=2056;POINT({row['E']} {row['N']})"
                    copy.write_row((count, kind, usage, row["NAME"], z, geom))
                    count += 1
    log.info("%d place names loaded", count)

    stops = _download(STOPS_URL, "stops")
    with conn.cursor().copy("COPY stops (id, name, canton, mode, geom) FROM STDIN") as copy:
        seen = set()
        with (stops / "Betriebspunkt.csv").open(encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                if row["Betriebspunkttyp_Code"] not in ("VP", "VPG") or row["Nummer"] in seen:
                    continue
                if row["Gueltigkeit_EndeGueltigkeit"]:  # closed
                    continue
                if row["Verkehrsmittel_Bezeichnung"] in SKIP_MODES:
                    continue
                canton = canton_for(row["Gemeinde_Nummer"])
                if canton is None:  # abroad or Liechtenstein
                    continue
                seen.add(row["Nummer"])
                geom = f"SRID=2056;POINT({row['E']} {row['N']})"
                copy.write_row(
                    (row["Nummer"], row["Name"], canton, row["Verkehrsmittel_Bezeichnung"], geom)
                )
    log.info("%d stops loaded, snapping them to trails", len(seen))
    conn.execute("CREATE INDEX place_names_geom ON place_names USING gist (geom)")
    conn.execute("CREATE INDEX stops_geom ON stops USING gist (geom)")
    conn.execute(
        """
        UPDATE stops s SET node = n.id, snap_m = n.d
        FROM stops s2
        CROSS JOIN LATERAL (
            SELECT id, ST_Distance(t.geom, s2.geom) AS d FROM trail_nodes t
            ORDER BY t.geom <-> s2.geom LIMIT 1
        ) n
        WHERE s.id = s2.id
        """
    )
    conn.execute(f"DELETE FROM stops WHERE node IS NULL OR snap_m > {STOP_SNAP_M}")
    conn.execute("ANALYZE place_names; ANALYZE stops")
    conn.commit()
    left = conn.execute("SELECT count(*) AS n FROM stops").fetchone()["n"]
    log.info("%d stops are within %d m of a marked trail", left, STOP_SNAP_M)


def destinations(conn, canton: str | None) -> list[Destination]:
    """Named places on (or right next to) a marked trail, with a trailhead stop nearby."""
    cases = " ".join(f"WHEN '{k}' THEN {d}" for k, (_, _, d) in DESTINATIONS.items())
    rows = conn.execute(
        f"""
        SELECT p.name, p.kind, p.z, ST_X(p.geom) AS east, ST_Y(p.geom) AS north,
               n.id AS node, n.min_rank, st.canton
        FROM place_names p
        CROSS JOIN LATERAL (
            SELECT id, min_rank, ST_Distance(t.geom, p.geom) AS d FROM trail_nodes t
            ORDER BY t.geom <-> p.geom LIMIT 1
        ) n
        CROSS JOIN LATERAL (
            SELECT canton FROM stops s ORDER BY s.geom <-> p.geom LIMIT 1
        ) st
        WHERE p.kind = ANY(%(kinds)s)
          AND n.d <= CASE p.kind {cases} END
          AND EXISTS (SELECT 1 FROM stops s WHERE ST_DWithin(s.geom, p.geom, %(reach)s))
        """,
        {"kinds": list(DESTINATIONS), "reach": STOP_SEARCH_M},
    ).fetchall()
    found: dict[int, Destination] = {}
    for r in rows:
        if canton and r["canton"] != canton:
            continue
        label, priority, _ = DESTINATIONS[r["kind"]]
        d = Destination(
            r["name"], label, priority, r["z"] or 0, r["node"], r["min_rank"], r["east"], r["north"]
        )
        # Several names on one junction (a pass and its hut): keep the most interesting.
        if d.node not in found or d.priority < found[d.node].priority:
            found[d.node] = d
    return sorted(found.values(), key=lambda d: (d.priority, -d.z))


# --- Building one hike --------------------------------------------------------------


def _nearby_stops(conn, d: Destination) -> list[Stop]:
    rows = conn.execute(
        """
        SELECT id, name, canton, node, ST_X(geom) AS east, ST_Y(geom) AS north FROM stops
        WHERE ST_DWithin(geom, ST_SetSRID(ST_MakePoint(%(e)s, %(n)s), 2056), %(reach)s)
        ORDER BY geom <-> ST_SetSRID(ST_MakePoint(%(e)s, %(n)s), 2056)
        LIMIT 40
        """,
        {"e": d.east, "n": d.north, "reach": STOP_SEARCH_M},
    ).fetchall()
    unique: dict[int, Stop] = {}
    for r in rows:  # several stops (platforms, bus and train) can share a junction
        unique.setdefault(r["node"], Stop(**r))
    return list(unique.values())


def _costs(
    conn, edges: str, sources: list[int], targets: list[int]
) -> dict[tuple[int, int], float]:
    rows = conn.execute(
        "SELECT start_vid, end_vid, agg_cost FROM pgr_dijkstraCost(%s, %s::bigint[], %s::bigint[], true)",
        (edges, sources, targets),
    ).fetchall()
    return {(r["start_vid"], r["end_vid"]): r["agg_cost"] for r in rows}


def build_hike(conn, d: Destination) -> network.Route | None:
    """Up from one stop, down to another, or back to the same one; None if no good hike."""
    stops = [s for s in _nearby_stops(conn, d) if s.node != d.node]
    if not stops:
        return None
    max_rank = d.min_rank  # the easiest trail type that reaches the destination
    here = network.Place(d.name, d.name, d.east, d.north)
    box = network._box([here], margin=STOP_SEARCH_M + 2000)
    edges = network._edges_sql(max_rank, box, set())
    nodes = [s.node for s in stops]
    up = _costs(conn, edges, nodes, [d.node])
    down = _costs(conn, edges, [d.node], nodes)

    ups = sorted(
        (up[(s.node, d.node)], s) for s in stops if up.get((s.node, d.node), 0) >= MIN_LEG_S
    )
    if not ups:
        return None
    up_s, start = ups[0]
    downs = sorted(
        (down[(d.node, s.node)], s)
        for s in stops
        if down.get((d.node, s.node), 0) >= MIN_LEG_S
        and s.name != start.name
        and (s.east - start.east) ** 2 + (s.north - start.north) ** 2 >= MIN_STOP_GAP_M**2
    )
    start_place = network.Place(start.name, start.name, start.east, start.north)
    out = network._path(conn, start.node, d.node, max_rank, box, set(), start_place, here)
    if downs and up_s + downs[0][0] <= MAX_HIKE_S:
        end = downs[0][1]
        end_place = network.Place(end.name, end.name, end.east, end.north)
        back = network._path(conn, d.node, end.node, max_rank, box, set(), here, end_place)
        title = f"{d.name}: {start.name} → {end.name}"
        places = [start_place, here, end_place]
    else:
        walked = {r["id"] for r in out}
        back = network._path(conn, d.node, start.node, max_rank, box, walked, here, start_place)
        places = [start_place, here, start_place]
        title = f"{d.name} from {start.name}"
    hike = network.Route(places, max_rank, title=title)
    network._append(hike, out)
    network._append(hike, back)
    if not MIN_HIKE_S <= hike.seconds <= MAX_HIKE_S:
        return None
    return hike


# --- Describing and storing it ------------------------------------------------------


def to_card_route(conn, d: Destination, hike: network.Route, canton: str | None) -> cards.Route:
    profile = _thin(hike.profile())
    trails = ", ".join(
        f"{network.TRAIL_LABELS[r]} {m / 1000:.1f} km"
        for r, m in sorted(hike.meters_by_rank.items())
        if m >= 50
    )
    start, end = hike.places[0], hike.places[-1]
    if start.name == end.name:
        shape = "there and back" if hike.repeated_m > 0.5 * hike.length_m else "a round trip"
        way = f"from the stop {start.name} and back ({shape})"
    else:
        way = f"from the stop {start.name} to the stop {end.name}"
    altitude = f", {d.z:.0f} m" if d.z else ""
    intro = (
        f"A hike to {d.name} ({d.kind}{altitude}) {way}, canton {canton or 'unknown'}. "
        f"Built on the marked trail network, not a signposted route. Trails: {trails}."
    )
    key = f"{d.name}|{d.node}|{start.name}|{end.name}|{hike.max_rank}".encode()
    lats_lons = [(p[2], p[3]) for p in profile]
    route = cards.Route(
        # A short stable id, not security (changing it would change every stored id).
        # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
        id=GENERATED_PREFIX + hashlib.sha1(key, usedforsecurity=False).hexdigest()[:10],
        route_number=0,
        title=hike.name,
        canton=canton,
        distance_km=round(hike.length_m / 1000, 1),
        ascent_m=round(hike.ascent_m),
        descent_m=round(hike.descent_m),
        min_alt_m=round(min(p[2] for p in hike.points)),
        max_alt_m=round(hike.max_alt_m),
        hiking_time_min=hike.hiking_time_min,
        start_lat=profile[0][2],
        start_lon=profile[0][3],
        end_lat=profile[-1][2],
        end_lon=profile[-1][3],
        source_url="",
        places=names_along(conn, hike),
        track=geo.sample(lats_lons, 150),
        intro=intro,
        generated=True,
        profile=profile,
    )
    route.card = cards.render_card(route)
    return route


def names_along(conn, hike: network.Route) -> dict[str, list[str]]:
    """Named places near the hike, grouped by type, like the official stage cards."""
    line = (
        "LINESTRING("
        + ",".join(f"{e} {n}" for e, n, _ in hike.points[::3] + hike.points[-1:])
        + ")"
    )
    near = [k for k in cards.PLACE_LABELS if "within about 2 km" not in cards.PLACE_LABELS[k]]
    rows = conn.execute(
        """
        SELECT DISTINCT kind, name FROM place_names, ST_GeomFromText(%(line)s, 2056) AS l
        WHERE (kind = ANY(%(near)s) AND ST_DWithin(geom, l, 200))
           OR (kind = ANY(%(view)s) AND ST_DWithin(geom, l, 2000))
        """,
        {
            "line": line,
            "near": near,
            "view": ["See", "Seeteil", "Hauptgipfel", "Alpiner Gipfel", "Gipfel", "Gletscher"],
        },
    ).fetchall()
    found: dict[str, list[str]] = {}
    for r in rows:
        found.setdefault(r["kind"], []).append(r["name"])
    return {kind: sorted(names)[:12] for kind, names in sorted(found.items())}


def _thin(profile: list[list[float]]) -> list[list[float]]:
    """Keep a point every PROFILE_STEP_M: plenty for the chart and the map line."""
    kept = [profile[0]]
    for p in profile[1:-1]:
        if (p[0] - kept[-1][0]) * 1000 >= PROFILE_STEP_M:
            kept.append(p)
    return [*kept, profile[-1]]


# --- The run ------------------------------------------------------------------------


def generate(canton: str | None, limit: int | None, embed_cards: bool) -> None:
    with store.connect() as conn:
        if not conn.execute("SELECT to_regclass('stops') AS t").fetchone()["t"]:
            load_inputs(conn)
        targets = destinations(conn, canton)
    if limit:
        targets = targets[:limit]
    log.info("%d destinations", len(targets))

    local = threading.local()
    started, done = time.monotonic(), [0]

    def work(d: Destination):
        if not hasattr(local, "conn"):
            local.conn = store.connect()
        try:
            hike = build_hike(local.conn, d)
            result = None
            if hike:
                stop_canton = local.conn.execute(
                    "SELECT canton FROM stops ORDER BY geom <-> ST_SetSRID(ST_MakePoint(%s, %s), 2056) LIMIT 1",
                    (hike.places[0].east, hike.places[0].north),
                ).fetchone()["canton"]
                result = to_card_route(local.conn, d, hike, stop_canton)
        except network.RouteError:
            result = None
        except Exception:
            log.exception("failed on %s", d.name)
            local.conn.rollback()
            result = None
        done[0] += 1
        if done[0] % 200 == 0:
            log.info("%d / %d (%.0f s)", done[0], len(targets), time.monotonic() - started)
        return result

    with ThreadPoolExecutor(WORKERS) as pool:
        built = [r for r in pool.map(work, targets) if r is not None]

    # Two destinations on the same way up and down (a summit and its pass): keep one.
    unique: dict[tuple, cards.Route] = {}
    for r in built:  # already in priority order
        key = (r.title.split(": ")[-1].split(" from ")[-1], round(r.distance_km))
        unique.setdefault(key, r)
    routes = list(unique.values())
    log.info("%d hikes built (%d duplicates dropped)", len(routes), len(built) - len(routes))

    cards.attach_articles(routes, wikidata.PlaceIndex(wikidata.download_places()))
    with store.connect() as conn:
        if canton:
            conn.execute("DELETE FROM routes WHERE generated AND canton = %s", (canton,))
        else:
            conn.execute("DELETE FROM routes WHERE generated")
        store.upsert_routes(conn, (r.to_row() for r in routes))
        classify_trails(conn)
        if embed_cards:
            pending = store.routes_missing_embeddings(conn)
            vectors = embed.embed_documents([row["card"] for row in pending])
            store.save_embeddings(
                conn, [(row["id"], v) for row, v in zip(pending, vectors, strict=True)]
            )
            log.info("embedded %d cards", len(pending))
    log.info("done in %.0f s", time.monotonic() - started)


# --- Trail types of every route -------------------------------------------------------

OVERLAY_STEP_M = 25
OVERLAY_MAX_GAP_M = 30  # a track point further than this from a marked trail: off-network
MIN_RANK_STRETCH_M = 100  # shorter bits of a harder trail type are junction noise


def classify_trails(conn, only_missing: bool = True) -> int:
    """Overlay every route on the trail network: metres of each trail type.

    Official stages come with their own track (geo.admin), generated hikes with their
    profile. A point every 25 m along the track takes the type of the nearest marked
    trail within 30 m.
    """
    where = "WHERE trails IS NULL" if only_missing else ""
    rows = conn.execute(f"SELECT id, generated, profile FROM routes {where}").fetchall()
    for i, row in enumerate(rows, 1):
        if row["generated"]:
            points = [geo.wgs84_to_lv95(lat, lon) for _, _, lat, lon in row["profile"]]
        else:
            points = geoadmin.track(row["id"])
        meters = trail_meters(conn, points)
        hardest = max((r for r, m in meters.items() if m >= MIN_RANK_STRETCH_M), default=0)
        conn.execute(
            "UPDATE routes SET trails = %s, max_trail_rank = %s WHERE id = %s",
            (Jsonb({str(r): m for r, m in meters.items()}), hardest, row["id"]),
        )
        if i % 500 == 0:
            conn.commit()
            log.info("trail types: %d / %d", i, len(rows))
    conn.commit()
    return len(rows)


def trail_meters(conn, points: list[tuple[float, float]]) -> dict[int, int]:
    if len(points) < 2:
        return {}
    line = "LINESTRING(" + ",".join(f"{e:.1f} {n:.1f}" for e, n in points) + ")"
    rows = conn.execute(
        """
        WITH line AS (SELECT ST_GeomFromText(%(line)s, 2056) AS g),
        samples AS (
            SELECT (ST_DumpPoints(ST_LineInterpolatePoints(
                g, LEAST(1.0, %(step)s / GREATEST(ST_Length(g), %(step)s)), true))).geom AS p
            FROM line
        )
        SELECT e.rank, count(*) AS n
        FROM samples
        CROSS JOIN LATERAL (
            SELECT rank, geom <-> p AS d FROM trail_edges ORDER BY geom <-> p LIMIT 1
        ) e
        WHERE e.d <= %(gap)s
        GROUP BY e.rank
        """,
        {"line": line, "step": OVERLAY_STEP_M, "gap": OVERLAY_MAX_GAP_M},
    ).fetchall()
    return {r["rank"]: r["n"] * OVERLAY_STEP_M for r in rows}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--canton", help="only destinations in this canton, e.g. GR")
    parser.add_argument("-n", "--limit", type=int, help="only the first N destinations")
    parser.add_argument("--reload", action="store_true", help="reload place names and stops")
    parser.add_argument("--no-embed", action="store_true")
    parser.add_argument(
        "--trails", action="store_true", help="only record trail types of all routes, then stop"
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.trails:
        with store.connect() as conn:
            log.info(
                "trail types recorded for %d routes", classify_trails(conn, only_missing=False)
            )
        return 0
    if args.reload:
        with store.connect() as conn:
            load_inputs(conn)
    generate(args.canton.upper() if args.canton else None, args.limit, not args.no_embed)
    return 0
