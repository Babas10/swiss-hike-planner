"""The tools the model can call: JSON schemas plus the Python functions behind them.

Every tool returns short plain text for the model. The model never sees raw API
responses, which keeps tokens low and makes it easy to check what it was told.
Some tools also return structured `data` for the web page (route cards).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, time

from hike_planner import geo, safety
from hike_planner.network import route as network
from hike_planner.rag import embed, search, store
from hike_planner.tools import avalanche, trains, weather


class ToolError(Exception):
    """A problem the model can fix (bad id, impossible date); returned with is_error."""


@dataclass
class ToolOutput:
    text: str  # what the model sees
    data: dict | None = None  # what the web page gets


def hours_minutes(minutes: int) -> str:
    return f"{minutes // 60}h{minutes % 60:02d}"


def highlights(card: str, max_line: int = 160) -> list[str]:
    """The 'Along the way' lines and Wikipedia titles from a route card, shortened."""
    lines, section = [], None
    for line in card.splitlines():
        if line.startswith("## "):
            section = line[3:]
        elif line.startswith("- ") and section == "Along the way":
            lines.append(_shorten(line[2:], max_line))
        elif line.startswith("- ") and section and section.startswith("Nearby"):
            lines.append("Wikipedia: " + line[2:].split(":", 1)[0])
    return lines


def _shorten(text: str, max_len: int) -> str:
    """Cut a comma-separated list at a name boundary, not in the middle of a name."""
    if len(text) <= max_len:
        return text
    return text[: text.rfind(", ", 0, max_len)] + ", …"


def route_summary(row: dict) -> dict:
    """The fields a route card shows."""
    keys = (
        "id", "title", "canton", "distance_km", "ascent_m", "descent_m", "max_alt_m",
        "hiking_time_min", "start_lat", "start_lon", "end_lat", "end_lon", "source_url",
    )  # fmt: skip
    summary = {key: row[key] for key in keys} | {
        "custom": bool(row.get("custom") or row.get("generated")),
        "trails": row.get("trails"),
    }
    if row.get("kind") == "ski":
        ski = ("grade", "ascent_min", "steep_m", "max_class", "summit", "region")
        summary |= {"kind": "ski", "ski": {key: row[key] for key in ski}}
        summary["ski"]["descent"] = row.get("descent") or {"kind": "same_way"}
    return summary


def _stop_name(lat: float, lon: float) -> str:
    stops = trains.nearest_stops(lat, lon, limit=1)
    return f"{stops[0].name} ({stops[0].distance_m} m away)" if stops else "no stop found nearby"


def search_routes(
    query: str,
    max_hours: float | None = None,
    min_hours: float | None = None,
    max_ascent_m: int | None = None,
    max_altitude_m: int | None = None,
    cantons: list[str] | None = None,
    limit: int = 5,
    min_ascent_m: int | None = None,
    travel_from: str | None = None,
    max_travel_hours: float | None = None,
    max_trail: str = "alpine",
    shape: str = "either",
    start_near: str | None = None,
    end_near: list[str] | None = None,
    min_altitude_m: int | None = None,
) -> ToolOutput:
    try:
        start_point = _lat_lon(start_near) if start_near else None
        end_points = [_lat_lon(name) for name in end_near] if end_near else None
    except network.RouteError as exc:
        raise ToolError(str(exc)) from exc
    filters = store.Filters(
        max_hiking_time_min=round(max_hours * 60) if max_hours else None,
        min_hiking_time_min=round(min_hours * 60) if min_hours else None,
        max_ascent_m=max_ascent_m,
        min_ascent_m=min_ascent_m,
        max_altitude_m=max_altitude_m,
        min_altitude_m=min_altitude_m,
        cantons=cantons,
        max_trail_rank=network.TRAILS[max_trail] if max_trail != "alpine" else None,
        round_trip={"round_trip": True, "one_way": False}.get(shape),
        start_near=start_point,
        end_near=end_points,
    )
    limit = max(1, min(limit or 5, 8))
    travel_limit = round(max_travel_hours * 60) if travel_from and max_travel_hours else None
    # The travel limit is checked after the search: fetch more candidates to filter.
    rows = search.search_routes(query, filters, TRAVEL_CANDIDATES if travel_limit else limit)
    travel: dict[str, int | None] = {}
    if travel_from and rows:
        travel = _travel_times(travel_from, rows)
    if travel_limit:
        too_far = [r for r in rows if travel[r["id"]] is None or travel[r["id"]] > travel_limit]
        rows = [r for r in rows if r not in too_far][:limit]
        if not rows:
            return ToolOutput(
                f"No route matches these filters within {hours_minutes(travel_limit)} of "
                f"{travel_from} ({len(too_far)} matches were further). Try relaxing them.",
                {"routes": []},
            )
    if not rows:
        return ToolOutput("No route matches these filters. Try relaxing them.", {"routes": []})
    blocks = []
    for r in rows:
        stats = (
            f"  {r['distance_km']} km, +{r['ascent_m']} m / -{r['descent_m']} m, "
            f"highest point {r['max_alt_m']} m, "
            f"walking time about {hours_minutes(r['hiking_time_min'])} without breaks"
        )
        lines = [
            f"[{r['id']}] {r['title']} (canton {r['canton'] or 'n/a'})"
            + (
                " - built on the marked trail network, not a signposted route"
                if r.get("generated")
                else ""
            ),
            stats,
            f"  Start stop: {_stop_name(r['start_lat'], r['start_lon'])}",
            f"  End stop: {_stop_name(r['end_lat'], r['end_lon'])}",
        ]
        if r.get("generated"):  # the card's intro: destination and stops
            lines.append(f"  {r['card'].splitlines()[1].split(' Trails: ')[0]}")
        if r.get("trails"):
            lines.append(f"  {trails_text(r['trails'])}")
        if travel_from:
            lines.append(f"  {_travel_text(travel_from, travel.get(r['id']))}")
        lines += [f"  {h}" for h in highlights(r["card"])]
        blocks.append("\n".join(lines))
    routes = [route_summary(r) | _travel_fields(travel_from, travel.get(r["id"])) for r in rows]
    return ToolOutput("\n\n".join(blocks), {"routes": routes})


TRAVEL_CANDIDATES = 24


def _lat_lon(name: str) -> tuple[float, float]:
    place = network.find_place(name)
    return geo.lv95_to_wgs84(place.east, place.north)


def trails_text(trails: dict) -> str:
    """'Trails: hiking trail (yellow) 7.2 km, mountain trail (red-white) 15.2 km'."""
    parts = [
        f"{network.TRAIL_LABELS[int(r)]} {m / 1000:.1f} km"
        for r, m in sorted(trails.items())
        if m >= 100
    ]
    return "Trails: " + ", ".join(parts) if parts else "Trails: not on the marked network"


def _travel_times(origin: str, rows: list[dict]) -> dict[str, int | None]:
    """Public transport time from `origin` to each route's start, looked up in parallel."""
    with ThreadPoolExecutor(max_workers=8) as pool:
        minutes = pool.map(
            lambda r: trains.travel_minutes(origin, r["start_lat"], r["start_lon"]), rows
        )
        return {r["id"]: m for r, m in zip(rows, minutes, strict=True)}


def _travel_text(origin: str, minutes: int | None) -> str:
    if minutes is None:
        return f"Travel from {origin}: no connection found"
    return f"Travel from {origin}: {hours_minutes(minutes)} by public transport (Saturday morning)"


def _travel_fields(origin: str | None, minutes: int | None) -> dict:
    return {"travel_from": origin, "travel_min": minutes} if origin and minutes else {}


# The SAC grades a hiker may ask for, as upper limits: "WS" allows L and WS (with + and -).
MAX_GRADES = {"L": 0.3, "WS": 1.3, "ZS": 2.3, "S": 3.3, "any": None}
# "Stay under 30°" and friends, as the steepest class allowed on the track (see terrain.py).
MAX_STEEP = {"under_30": 0, "under_35": 1, "under_40": 2, "any": None}
HIGH_DANGER = 4  # from here only tours within the rule of thumb are returned
MIN_WITHIN_RULE = 2  # with fewer, the tools also show tours over the rule, marked as such
VERDICT_ORDER = {"within_rule": 0, "no_bulletin": 1, "over_limit": 2, "no_tours": 3}


def search_ski_tours(
    query: str,
    day: str = "",
    max_grade: str = "any",
    max_steepness: str = "any",
    max_ascent_m: int = 0,
    min_ascent_m: int = 0,
    cantons: list[str] | None = None,
    start_near: str = "",
    travel_from: str = "",
    max_travel_hours: float = 0,
    limit: int = 5,
) -> ToolOutput:
    # Empty or 0 means "no limit": strict mode allows few nullable parameters per request.
    # Models sometimes spell "empty" out: "null", '""'.
    start_near, travel_from, day = _blank(start_near), _blank(travel_from), _blank(day)
    try:
        start_point = _lat_lon(start_near) if start_near else None
    except network.RouteError as exc:
        raise ToolError(str(exc)) from exc
    the_day = _date(day) if day else None
    filters = store.SkiFilters(
        max_grade_rank=MAX_GRADES[max_grade],
        max_class_on_track=MAX_STEEP[max_steepness],
        max_ascent_m=max_ascent_m or None,
        min_ascent_m=min_ascent_m or None,
        cantons=cantons or None,
        start_near=start_point,
    )
    limit = max(1, min(limit or 5, 8))
    travel_limit = round(max_travel_hours * 60) if travel_from and max_travel_hours else None
    with store.connect() as conn:
        rows = store.search_ski_tours(
            conn,
            embed.embed_query(query),
            filters,
            TRAVEL_CANDIDATES if travel_limit else limit * 2,
        )
    travel = _travel_times(travel_from, rows) if travel_from and rows else {}
    if travel_limit:
        rows = [r for r in rows if travel[r["id"]] is not None and travel[r["id"]] <= travel_limit]
    if not rows:
        return ToolOutput("No ski tour matches these filters. Try relaxing them.", {"routes": []})
    # The day's bulletin for each tour; tours within the rule of thumb come first.
    assessed = [(r, safety.ski_assessment(r, the_day)) for r in rows]
    assessed.sort(key=lambda pair: VERDICT_ORDER[pair[1].verdict])
    # Enough tours within the rule: the others are not offered at all (code, not the model,
    # keeps a steep tour off the page when a gentler one fits).
    # At high danger (4) and above, a tour over the rule is never offered, even alone.
    dropped = [p for p in assessed if p[1].verdict != "within_rule" and _high_danger(p[1])]
    if dropped:
        assessed = [p for p in assessed if p not in dropped]
        if not assessed:
            return ToolOutput(
                f"No tour here stays within the rule of thumb at danger level "
                f"{dropped[0][1].bulletin.level_text}: present no tour and say why.",
                {"routes": []},
            )
    within = [pair for pair in assessed if pair[1].verdict == "within_rule"]
    if len(within) >= MIN_WITHIN_RULE:
        assessed = within
    assessed = assessed[:limit]
    blocks = []
    for r, assessment in assessed:
        lines = [
            f"[{r['id']}] {r['title']} (canton {r['canton'] or 'n/a'})",
            (
                f"  SAC grade {r['grade']}, summit {r['max_alt_m']} m, +{r['ascent_m']} m from "
                f"{r['start_alt_m']} m, about {hours_minutes(r['ascent_min'])} up and "
                f"{hours_minutes(r['hiking_time_min'])} up and down, {r['distance_km']} km up, "
                f"{r['descent_m']} m down"
            ),
            f"  Start stop: {_stop_name(r['start_lat'], r['start_lon'])}",
            f"  {descent_text(r)}",
            f"  Steep (terrain estimate): {steep_text(r)}",
        ]
        if r["descent"]["kind"] == "other_line":
            lines.insert(4, f"  End stop: {_stop_name(r['end_lat'], r['end_lon'])}")
        if travel_from:
            lines.append(f"  {_travel_text(travel_from, travel.get(r['id']))}")
        lines.append(assessment.text())
        if r.get("wildlife"):
            lines.append("  Wildlife rest areas: " + ", ".join(a["name"] for a in r["wildlife"]))
        blocks.append("\n".join(lines))
    routes = [
        route_summary(r) | _travel_fields(travel_from, travel.get(r["id"])) for r, _ in assessed
    ]
    return ToolOutput("\n\n".join(blocks), {"routes": routes})


def _high_danger(assessment: avalanche.Assessment) -> bool:
    return assessment.bulletin is not None and assessment.bulletin.level >= HIGH_DANGER


def _blank(text: str | None) -> str:
    text = (text or "").strip()
    return "" if text.strip("\"'").casefold() in {"", "null", "none", "any"} else text


def descent_text(r: dict) -> str:
    """'Down: ...' for the model: the same way, a drawn traverse, or elsewhere."""
    d = r["descent"]
    if d["kind"] == "other_line":
        return f"Down: a traverse, {d['name']}, to {r['end_alt_m']} m; ends at the end stop"
    if d["kind"] == "elsewhere":
        return (
            "Down: to another place than the start (not drawn; see the SAC description); "
            "the way back is not from the start stop"
        )
    return "Down: the same way, back to the start stop"


def steep_text(r: dict) -> str:
    """'about 600 m of the way up on 30° and more, up to 40-45°, facing N, NE'; for a
    traverse, the way down separately."""
    up = [s for s in r["sections"] if s.get("way", "up") == "up"]
    down = [s for s in r["sections"] if s.get("way") == "down"]
    text = _steep_way(up, r["steep_m"], "the way up")
    if down:
        text += "; " + _steep_way(down, None, "the way down")
    return text


def _steep_way(sections: list[dict], steep_m: int | None, way: str) -> str:
    if not sections:
        return f"{way} stays on slopes under 30°"
    on_track = max(s["steepest_on_track"] for s in sections)
    steepest = max(s["steepest"] for s in sections)
    aspects = sorted({s["aspect"] for s in sections if s.get("aspect")})
    text = f"about {steep_m} m of {way} on 30° and more" if steep_m else f"{way}: steep parts"
    if on_track:
        text += f", up to {avalanche.CLASS_DEGREES[on_track]}"
    if steepest > on_track:
        text += f", slopes up to {avalanche.CLASS_DEGREES[steepest]} above the track"
    return text + (f", facing {', '.join(aspects)}" if aspects else "")


def plan_custom_route(places: list[str], max_trail: str) -> ToolOutput:
    try:
        route = network.plan(places, max_trail)
    except network.RouteError as exc:
        raise ToolError(str(exc)) from exc
    return _custom_output(route)


def plan_loop(start: str, hours: float | None, via: list[str] | None, max_trail: str) -> ToolOutput:
    try:
        loops = network.plan_loops(start, hours, via, max_trail, count=3)
    except network.RouteError as exc:
        raise ToolError(str(exc)) from exc
    return _custom_output(*loops)


def _custom_output(*routes: network.Route) -> ToolOutput:
    """Save computed routes so the page can show them, and describe them to the model."""
    blocks, summaries = [], []
    for route in routes:
        record, profile = network.to_record(route)
        with store.connect() as conn:
            store.save_custom_route(conn, record, profile)
        blocks.append(
            "\n".join(
                [
                    f"[{record['id']}] {route.summary()}",
                    f"  Start stop: {_stop_name(record['start_lat'], record['start_lon'])}",
                    f"  End stop: {_stop_name(record['end_lat'], record['end_lon'])}",
                ]
            )
        )
        summaries.append(route_summary(record))
    return ToolOutput("\n\n".join(blocks), {"routes": summaries})


def get_forecast(route_id: str, day: str) -> str:
    route = _route(route_id)
    try:
        forecast = weather.forecast(
            route["start_lat"], route["start_lon"], _date(day), elevation_m=route["max_alt_m"]
        )
    except weather.ForecastUnavailable as exc:
        raise ToolError(str(exc)) from exc
    return f"[{route_id}] at its highest point: {forecast.summary()}"


def find_connections(
    origin: str, destination: str, day: str, at: str, arrive_by: bool = False
) -> str:
    connections = trains.find_connections(
        origin, destination, _date(day), _time(at), arrive_by=arrive_by, limit=3
    )
    if not connections:
        return f"No connections found from {origin} to {destination}. Check the stop names."
    return "\n".join(c.summary() for c in connections)


# The page shows the model's reason as plain text; a cap keeps it to a reason.
WHY_MAX_CHARS = 600


_LINK = re.compile(r"(https?://|www\.)\S+", re.IGNORECASE)
_MARKUP = re.compile(r"[<>`*_#\[\]]|[\x00-\x08\x0b-\x1f\x7f]")


def plain(text: str, limit: int = WHY_MAX_CHARS) -> str:
    """Model text for the page: no links, no markup, one line, capped. The page also
    escapes it; this keeps a planted link or instruction from even looking like one."""
    text = _MARKUP.sub("", _LINK.sub("", text))
    return " ".join(text.split())[:limit]


def present_options(origin: str | None, day: str | None, options: list[dict]) -> ToolOutput:
    if origin is not None:
        origin = plain(origin, 100) or None
    if not options:
        raise ToolError("Give at least one option.")
    if day is not None:
        _date(day)
    rows = [_route(option["route_id"]) for option in options]
    travel = _travel_times(origin, rows) if origin else {}
    shown = [
        route_summary(row)
        | _travel_fields(origin, travel.get(row["id"]))
        | {"why": plain(option["why"])}
        | {"alerts": safety.card_alerts(row, _date(day) if day else None)}
        for row, option in zip(rows, options, strict=True)
    ]
    return ToolOutput(
        f"{len(shown)} options are now shown to the hiker as cards.",
        {"origin": origin, "day": day, "options": shown},
    )


def _route(route_id: str) -> dict:
    with store.connect() as conn:
        route = store.get_route(conn, route_id)
    if route is None:
        raise ToolError(f"Unknown route id {route_id!r}; use an id from search_routes.")
    return route


def _date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ToolError(f"Dates must look like 2026-12-12, got {value!r}.") from exc


def _time(value: str) -> time:
    try:
        return time.fromisoformat(value)
    except ValueError as exc:
        raise ToolError(f"Times must look like 08:30, got {value!r}.") from exc


HANDLERS: dict[str, Callable[..., str | ToolOutput]] = {
    "search_routes": search_routes,
    "search_ski_tours": search_ski_tours,
    "get_forecast": get_forecast,
    "find_connections": find_connections,
    "plan_custom_route": plan_custom_route,
    "plan_loop": plan_loop,
    "present_options": present_options,
}

_NULLABLE_NUMBER = {"type": ["number", "null"]}
_NULLABLE_INT = {"type": ["integer", "null"]}
_DAY = {"type": "string", "description": "Date as YYYY-MM-DD."}

TOOLS = [
    {
        "name": "search_routes",
        "description": (
            "Search Swiss day hikes by meaning, with optional hard limits. Covers the ~1000 "
            "stages of the official signposted network and several thousand hikes built on "
            "the marked trail network to summits, lakes, passes, huts, waterfalls and "
            "viewpoints (marked 'built on the marked trail network', with their trail types: "
            "yellow hiking, red-white mountain, blue-white alpine). Returns for each match: "
            "route id, distance, climb, highest point, estimated walking time without breaks, "
            "the nearest public transport stops at start and end, and places along the way. "
            "Describe what the hiker wants in `query` (scenery, difficulty, region), and put "
            "numeric limits in the filters."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "What the hiker is looking for, e.g. 'lake view, vineyards'.",
                },
                "max_hours": {**_NULLABLE_NUMBER, "description": "Max walking time in hours."},
                "min_hours": {**_NULLABLE_NUMBER, "description": "Min walking time in hours."},
                "max_ascent_m": {**_NULLABLE_INT, "description": "Max total climb in metres."},
                "max_altitude_m": {
                    **_NULLABLE_INT,
                    "description": "Max altitude in metres, e.g. to avoid snow in winter.",
                },
                "cantons": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                    "description": "Two-letter canton codes, e.g. ['ZH', 'SZ'].",
                },
                "limit": {"type": "integer", "description": "Number of results, 1 to 8."},
                "min_ascent_m": {
                    **_NULLABLE_INT,
                    "description": "Min total climb in metres, for hikers who want a real climb.",
                },
                "travel_from": {
                    "type": ["string", "null"],
                    "description": (
                        "Where the hiker travels from (a Swiss town or station). Adds the "
                        "public transport time to each route's start."
                    ),
                },
                "max_travel_hours": {
                    **_NULLABLE_NUMBER,
                    "description": "Drop routes whose start is further than this from travel_from.",
                },
                "max_trail": {
                    "type": "string",
                    "enum": ["hiking", "mountain", "alpine"],
                    "description": (
                        "Hardest trail type allowed anywhere on the route: hiking (yellow "
                        "only), mountain (up to red-white), alpine (any, no limit)."
                    ),
                },
                "shape": {
                    "type": "string",
                    "enum": ["round_trip", "one_way", "either"],
                    "description": "round_trip: ends where it starts; one_way; or either.",
                },
                "start_near": {
                    "type": ["string", "null"],
                    "description": "Only routes starting within 5 km of this place, e.g. 'Lauterbrunnen'.",
                },
                "end_near": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                    "description": "Only routes ending within 5 km of one of these places.",
                },
                "min_altitude_m": {
                    **_NULLABLE_INT,
                    "description": "The highest point must reach this, e.g. 3000 for a 3000 m summit.",
                },
            },
            "required": [
                "query",
                "max_hours",
                "min_hours",
                "max_ascent_m",
                "max_altitude_m",
                "cantons",
                "limit",
                "min_ascent_m",
                "travel_from",
                "max_travel_hours",
                "max_trail",
                "shape",
                "start_near",
                "end_near",
                "min_altitude_m",
            ],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "search_ski_tours",
        "description": (
            "Search Swiss ski tours (about 3000, from swisstopo and the Swiss Alpine Club) by "
            "meaning, with hard limits. For each tour: SAC grade, summit, climb and time up, "
            "the nearest stop at the start, its steep sections (30° and more, from the "
            "terrain), and, for the day, the SLF avalanche bulletin of its region with "
            "whether the steep sections are within the usual rule of thumb for the danger "
            "level. Tours within the rule come first. Use it for ski touring, never "
            "search_routes."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "What the skier wants, e.g. 'quiet summit near Davos'.",
                },
                "day": {
                    "type": "string",
                    "description": "The tour date as YYYY-MM-DD, for the avalanche bulletin.",
                },
                "max_grade": {
                    "type": "string",
                    "enum": ["L", "WS", "ZS", "S", "any"],
                    "description": (
                        "Hardest SAC grade allowed: L (easy), WS (moderate), ZS (fairly hard), "
                        "S (hard). Beginners: L or WS."
                    ),
                },
                "max_steepness": {
                    "type": "string",
                    "enum": ["under_30", "under_35", "under_40", "any"],
                    "description": "Steepest slope allowed on the way up.",
                },
                "max_ascent_m": {"type": "integer", "description": "Max climb in metres, 0: none."},
                "min_ascent_m": {"type": "integer", "description": "Min climb in metres, 0: none."},
                "cantons": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Two-letter canton codes, e.g. ['GR']; empty: anywhere.",
                },
                "start_near": {
                    "type": "string",
                    "description": "Only tours starting within 10 km of this place; empty: anywhere.",
                },
                "travel_from": {
                    "type": "string",
                    "description": "Where the skier travels from (adds public transport times), or empty.",
                },
                "max_travel_hours": {
                    "type": "number",
                    "description": "Drop tours further than this from travel_from; 0: no limit.",
                },
                "limit": {"type": "integer", "description": "Number of results, 1 to 8."},
            },
            "required": [
                "query",
                "day",
                "max_grade",
                "max_steepness",
                "max_ascent_m",
                "min_ascent_m",
                "cantons",
                "start_near",
                "travel_from",
                "max_travel_hours",
                "limit",
            ],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "get_forecast",
        "description": (
            "Weather for a route on a given day, at the route's highest point, between 08:00 and "
            "18:00: conditions, temperature, precipitation, wind gusts, snow on the ground, "
            "freezing level, sunrise and sunset. Only today and the next 15 days are available."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "route_id": {"type": "string", "description": "Route id from search_routes."},
                "day": _DAY,
            },
            "required": ["route_id", "day"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "find_connections",
        "description": (
            "Public transport connections in Switzerland (train, bus, boat, cable car). Returns "
            "up to 3 options with times and changes. Use stop names as given by search_routes "
            "or well-known stations like 'Zürich HB'. With arrive_by=true, `at` is the latest "
            "arrival time; otherwise it is the earliest departure time."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "origin": {"type": "string"},
                "destination": {"type": "string"},
                "day": _DAY,
                "at": {"type": "string", "description": "Time as HH:MM."},
                "arrive_by": {"type": "boolean"},
            },
            "required": ["origin", "destination", "day", "at", "arrive_by"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "plan_custom_route",
        "description": (
            "Build a custom hike on the marked Swiss trail network (about 65,000 km), through "
            "the given places in order: the quickest walk between them. Use it when the hiker "
            "names places that no official stage from search_routes connects, or wants a "
            "specific itinerary. Add places in between (a pass, a hut, a village) to choose the "
            "way, since the quickest path is often the valley. Returns a route id usable like "
            "a search_routes id, with distance, climb, highest point, walking time without "
            "breaks, the trail types used and the nearest stops."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "places": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Swiss place names in order: start, optional stops, end.",
                },
                "max_trail": {
                    "type": "string",
                    "enum": ["hiking", "mountain", "alpine"],
                    "description": (
                        "Hardest trail type allowed: hiking (yellow, easy), mountain "
                        "(red-white, needs sure footing), alpine (blue-white, experts only)."
                    ),
                },
            },
            "required": ["places", "max_trail"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "plan_loop",
        "description": (
            "Build a round hike on the marked Swiss trail network that starts and ends at "
            "the same place, avoiding walking the same path twice where possible. Give "
            "either a target walking time (hours, without breaks) or places to pass "
            "through (via), or both. Use it when the hiker wants a loop or a round trip, "
            "or has to come back to where they started (a car, a hotel). Returns a route id "
            "usable like a search_routes id, with distance, climb, highest point, walking "
            "time, trail types, how much is walked twice, and the nearest stop."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "start": {
                    "type": "string",
                    "description": "Swiss place where the loop starts and ends.",
                },
                "hours": {
                    "type": ["number", "null"],
                    "description": "Target walking time in hours without breaks, or null if via is given.",
                },
                "via": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                    "description": "Places to pass through in order (a lake, hut, pass), or null.",
                },
                "max_trail": {
                    "type": "string",
                    "enum": ["hiking", "mountain", "alpine"],
                    "description": (
                        "Hardest trail type allowed: hiking (yellow, easy), mountain "
                        "(red-white, needs sure footing), alpine (blue-white, experts only)."
                    ),
                },
            },
            "required": ["start", "hours", "via", "max_trail"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "present_options",
        "description": (
            "Show your chosen hike or ski tour options as cards, best first. Call it once, "
            "after searching. Only use ids returned by a search or planning tool."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "origin": {
                    "type": ["string", "null"],
                    "description": "Where the hiker starts from, e.g. 'Zürich HB', if stated.",
                },
                "day": {
                    "type": ["string", "null"],
                    "description": "The hike date as YYYY-MM-DD, if stated or implied.",
                },
                "options": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "route_id": {"type": "string"},
                            "why": {
                                "type": "string",
                                "description": "One short sentence on why this route fits.",
                            },
                        },
                        "required": ["route_id", "why"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["origin", "day", "options"],
            "additionalProperties": False,
        },
        "strict": True,
    },
]


# Bounds on what the model may ask, checked before a tool runs (strict schemas cannot carry
# them). They keep an odd or hijacked request from building huge routes or long searches.
MAX_TEXT = 200  # characters in any text argument, and in each item of a list
MAX_ITEMS = {"places": 8, "via": 5, "end_near": 5, "cantons": 26, "options": 6}
MAX_NUMBER = {
    "max_hours": 12, "min_hours": 12, "hours": 10, "max_travel_hours": 6,
    "max_ascent_m": 5000, "min_ascent_m": 5000, "max_altitude_m": 4700, "min_altitude_m": 4700,
}  # fmt: skip


def out_of_bounds(arguments: dict) -> str | None:
    """Why the arguments are outside the bounds, or None if they are fine."""
    for key, value in arguments.items():
        if isinstance(value, str) and len(value) > MAX_TEXT:
            return f"{key} is too long: at most {MAX_TEXT} characters."
        if isinstance(value, list):
            if len(value) > MAX_ITEMS.get(key, 10):
                return f"{key} has too many items: at most {MAX_ITEMS.get(key, 10)}."
            if any(isinstance(v, str) and len(v) > MAX_TEXT for v in value):
                return f"An item of {key} is too long: at most {MAX_TEXT} characters."
        if key in MAX_NUMBER and value is not None and not 0 <= value <= MAX_NUMBER[key]:
            return f"{key} must be between 0 and {MAX_NUMBER[key]}."
    return None


def tools(names: list[str]) -> list[dict]:
    """Tool definitions in Anthropic format, in a fixed order (keeps prompt caching stable)."""
    return [t for t in TOOLS if t["name"] in names]


def run_tool(name: str, arguments: dict) -> tuple[ToolOutput, bool]:
    """Run a tool; returns (output, is_error)."""
    handler = HANDLERS.get(name)
    if handler is None:
        return ToolOutput(f"Unknown tool {name!r}."), True
    if problem := out_of_bounds(arguments):
        return ToolOutput(problem), True
    try:
        result = handler(**arguments)
        return (result if isinstance(result, ToolOutput) else ToolOutput(result)), False
    except ToolError as exc:
        return ToolOutput(str(exc)), True
    except Exception as exc:  # noqa: BLE001 - surface any failure to the model instead of crashing
        return ToolOutput(f"The {name} tool failed: {type(exc).__name__}: {exc}"), True
