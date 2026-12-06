"""Short Wikipedia extracts for articles located near a route (CC BY-SA 4.0).

Uses the location search, so we never have to guess which article a place name refers to.
"""

from __future__ import annotations

from dataclasses import dataclass

from hike_planner.geo import Point
from hike_planner.http import cached_json

# Language edition with the best local coverage, by canton.
FRENCH = {"GE", "VD", "NE", "JU"}
ITALIAN = {"TI"}

# Wikipedia coordinate types, most useful for a hiker first. Anything else
# (buildings, companies, streets, ...) is ignored.
TYPE_RANK = {
    "mountain": 0,
    "pass": 0,
    "glacier": 0,
    "waterbody": 1,
    "river": 2,
    "landmark": 2,
    "forest": 2,
    "isle": 2,
    "city": 3,
}


@dataclass
class Article:
    title: str
    extract: str
    url: str


def language_for(canton: str | None) -> str:
    if canton in FRENCH:
        return "fr"
    if canton in ITALIAN:
        return "it"
    return "de"


def articles_near(
    points: list[Point], lang: str, radius_m: int = 2000, limit: int = 4
) -> list[Article]:
    """Up to `limit` articles near the given (lat, lon) points.

    Peaks, passes and lakes come before villages; ties go to the closest one.
    """
    api = f"https://{lang}.wikipedia.org/w/api.php"
    best: dict[int, tuple[int, float]] = {}  # page id -> (type rank, distance)
    for lat, lon in points:
        response = cached_json(
            "wikipedia-geosearch",
            "GET",
            api,
            params={
                "action": "query",
                "list": "geosearch",
                "gscoord": f"{lat:.5f}|{lon:.5f}",
                "gsradius": radius_m,
                "gslimit": 50,
                "gsprop": "type",
                "format": "json",
            },
            pause_s=0.1,
        )
        for hit in response.get("query", {}).get("geosearch", []):
            rank = TYPE_RANK.get(hit.get("type") or "")
            if rank is None:
                continue
            key = (rank, hit["dist"])
            if hit["pageid"] not in best or key < best[hit["pageid"]]:
                best[hit["pageid"]] = key
    if not best:
        return []

    chosen = sorted(best, key=best.get)[: limit * 2]
    response = cached_json(
        "wikipedia-extracts",
        "GET",
        api,
        params={
            "action": "query",
            "pageids": "|".join(map(str, chosen)),
            "prop": "extracts|info",
            "inprop": "url",
            "exintro": 1,
            "explaintext": 1,
            "exsentences": 3,
            "format": "json",
        },
    )
    pages = response.get("query", {}).get("pages", {})

    articles = []
    for page_id in chosen:
        page = pages.get(str(page_id), {})
        extract = (page.get("extract") or "").strip()
        if extract:
            articles.append(Article(page["title"], extract, page["fullurl"]))
        if len(articles) == limit:
            break
    return articles
