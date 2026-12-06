"""Turn the collected facts about one stage into a route record and its text card."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

from hike_planner import geo
from hike_planner.rag import geoadmin, wikidata, wikipedia

# German swissNAMES3D object types -> English labels for the card.
PLACE_LABELS = {
    "Pass": "Passes",
    "Gebaeude": "Buildings (inns, huts, restaurants)",
    "Offenes Gebaeude": "Buildings (inns, huts, restaurants)",
    "Huette": "Huts",
    "Turm": "Towers",
    "Grat": "Ridges",
    "Haupthuegel": "Hills",
    "Ort": "Villages and hamlets",
    "Wasserfall": "Waterfalls",
    "Aussichtspunkt": "Viewpoints",
    "Schloss": "Castles",
    "Ruine": "Ruins",
    "Gondelbahn": "Cable cars and lifts",
    "Sesselbahn": "Cable cars and lifts",
    "Luftseilbahn": "Cable cars and lifts",
    "Standseilbahn": "Funiculars and rack railways",
    "Zahnradbahn": "Funiculars and rack railways",
    "See": "Lakes within about 2 km",
    "Seeteil": "Lakes within about 2 km",
    "Hauptgipfel": "Peaks within about 2 km",
    "Alpiner Gipfel": "Peaks within about 2 km",
    "Gipfel": "Peaks within about 2 km",
    "Gletscher": "Glaciers within about 2 km",
}


@dataclass
class Route:
    id: str
    route_number: int
    title: str
    canton: str | None
    distance_km: float
    ascent_m: int
    descent_m: int
    min_alt_m: int
    max_alt_m: int
    hiking_time_min: int
    start_lat: float
    start_lon: float
    end_lat: float
    end_lon: float
    source_url: str
    places: dict[str, list[str]] = field(default_factory=dict)
    articles: list[wikipedia.Article] = field(default_factory=list)
    track: list[geo.Point] = field(default_factory=list, repr=False)  # (lat, lon), not stored
    card: str = ""
    intro: str = ""  # replaces the "Stage x of ..." line for generated hikes
    generated: bool = False
    profile: list[list[float]] | None = field(default=None, repr=False)

    def to_row(self) -> dict:
        row = asdict(self)
        for key in ("articles", "track", "intro"):
            row.pop(key)
        return row


def build_route(stage: geoadmin.Stage) -> Route:
    points = geoadmin.track(stage.id)
    profile = geoadmin.profile(points)
    distance_km = profile[-1][0] / 1000
    stats = geo.elevation_stats([altitude for _, altitude in profile])
    start = geo.lv95_to_wgs84(*points[0])
    end = geo.lv95_to_wgs84(*points[-1])
    canton = geoadmin.canton(points[0])

    route = Route(
        id=stage.id,
        route_number=stage.route_number,
        title=stage.title,
        canton=canton,
        distance_km=round(distance_km, 1),
        hiking_time_min=geo.hiking_time_min(profile),
        start_lat=start[0],
        start_lon=start[1],
        end_lat=end[0],
        end_lon=end[1],
        source_url=stage.source_url,
        places=geoadmin.names_along(points),
        track=[geo.lv95_to_wgs84(*p) for p in geo.sample(points, 150)],
        **stats,
    )
    route.card = render_card(route)
    return route


def attach_articles(routes: list[Route], index: wikidata.PlaceIndex) -> None:
    """Add Wikipedia intros about notable places near each route, then re-render its card.

    Titles are collected across all routes first, so intros are fetched in a few
    large batches instead of one request per route.
    """
    picks: dict[str, list[tuple[str, str]]] = {}  # route id -> [(lang, title)]
    wanted: dict[str, set[str]] = {}  # lang -> titles
    for route in routes:
        chosen = []
        for nearby in index.near(route.track):
            lang_title = nearby.place.title_for(wikipedia.language_for(route.canton))
            if lang_title:
                chosen.append(lang_title)
                wanted.setdefault(lang_title[0], set()).add(lang_title[1])
        picks[route.id] = chosen

    extracts = {lang: wikipedia.fetch_extracts(lang, titles) for lang, titles in wanted.items()}
    for route in routes:
        route.articles = [
            extracts[lang][title] for lang, title in picks[route.id] if title in extracts[lang]
        ]
        route.card = render_card(route)


def render_card(route: Route) -> str:
    hours, minutes = divmod(route.hiking_time_min, 60)
    lines = [
        f"# {route.title}",
        route.intro
        or f"Stage {route.id} of the Swiss hiking network (route {route.route_number}), canton {route.canton or 'unknown'}.",
        (
            f"Distance {route.distance_km} km, {route.ascent_m} m up, {route.descent_m} m down, "
            f"between {route.min_alt_m} m and {route.max_alt_m} m altitude. "
            f"Estimated walking time {hours} h {minutes:02d} min without breaks."
        ),
    ]

    grouped: dict[str, set[str]] = {}
    for kind, names in route.places.items():
        grouped.setdefault(PLACE_LABELS.get(kind, kind), set()).update(names)
    if grouped:
        lines.append("")
        lines.append("## Along the way")
        for label, names in grouped.items():
            lines.append(f"- {label}: {', '.join(sorted(names))}")

    if route.articles:
        lines.append("")
        lines.append("## Nearby (Wikipedia)")
        for article in route.articles:
            lines.append(f"- {article.title}: {article.extract}")

    return "\n".join(lines)
