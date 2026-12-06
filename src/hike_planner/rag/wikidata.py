"""Notable Swiss places from Wikidata, downloaded once and matched to routes locally.

One SPARQL query per kind of place (passes, peaks, lakes, ...) returns every
Swiss item with coordinates and a German, French or Italian Wikipedia article.
Matching places to a route is then a distance calculation on our side, so the
Wikimedia services see a few dozen requests instead of thousands.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

import numpy as np

from hike_planner.geo import Point
from hike_planner.http import cached_json

SPARQL = "https://query.wikidata.org/sparql"
SWITZERLAND = "Q39"
LANGS = ("de", "fr", "it")


@dataclass(frozen=True)
class Kind:
    label: str
    max_distance_m: int  # how far from the track it is still worth mentioning
    rank: int  # lower = more interesting to a hiker


# Wikidata classes (instance of, P31) we care about.
KINDS: dict[str, Kind] = {
    "Q133056": Kind("mountain pass", 300, 0),
    "Q8502": Kind("mountain", 2000, 1),
    "Q207326": Kind("summit", 2000, 1),
    "Q23397": Kind("lake", 2000, 1),
    "Q35666": Kind("glacier", 2000, 1),
    "Q34038": Kind("waterfall", 300, 2),
    "Q150784": Kind("gorge", 300, 2),
    "Q23413": Kind("castle", 300, 2),
    "Q182676": Kind("mountain hut", 300, 3),
    "Q131681": Kind("reservoir", 2000, 3),
}

QUERY = """
SELECT ?item ?coord ?de ?fr ?it WHERE {{
  ?item wdt:P31 wd:{cls}; wdt:P17 wd:{country}; wdt:P625 ?coord.
  OPTIONAL {{ ?a schema:about ?item; schema:isPartOf <https://de.wikipedia.org/>; schema:name ?de. }}
  OPTIONAL {{ ?b schema:about ?item; schema:isPartOf <https://fr.wikipedia.org/>; schema:name ?fr. }}
  OPTIONAL {{ ?c schema:about ?item; schema:isPartOf <https://it.wikipedia.org/>; schema:name ?it. }}
  FILTER(BOUND(?de) || BOUND(?fr) || BOUND(?it))
}}
"""

_POINT = re.compile(r"Point\(([-\d.eE]+) ([-\d.eE]+)\)")


@dataclass(frozen=True)
class Place:
    qid: str
    kind: Kind
    lat: float
    lon: float
    titles: dict[str, str]  # Wikipedia article title by language

    def title_for(self, preferred: str) -> tuple[str, str] | None:
        """(language, title), preferring `preferred`, then German, French, Italian."""
        for lang in (preferred, *LANGS):
            if lang in self.titles:
                return lang, self.titles[lang]
        return None


@dataclass(frozen=True)
class NearbyPlace:
    place: Place
    distance_m: float


def download_places() -> list[Place]:
    """All Swiss places of the kinds above that have a Wikipedia article."""
    places: dict[str, Place] = {}
    for cls, kind in KINDS.items():
        rows = cached_json(
            "wikidata-places",
            "GET",
            SPARQL,
            params={"query": QUERY.format(cls=cls, country=SWITZERLAND), "format": "json"},
            pause_s=1.0,
        )["results"]["bindings"]
        for row in rows:
            match = _POINT.match(row["coord"]["value"])
            if not match:
                continue
            qid = row["item"]["value"].rsplit("/", 1)[-1]
            lon, lat = float(match[1]), float(match[2])
            titles = {lang: row[lang]["value"] for lang in LANGS if lang in row}
            # An item can match several classes or coordinates; keep the most interesting kind.
            if qid not in places or kind.rank < places[qid].kind.rank:
                places[qid] = Place(qid, kind, lat, lon, titles)
    return list(places.values())


class PlaceIndex:
    """Finds places near a track with vectorised distance maths (fine for ~10k places)."""

    def __init__(self, places: list[Place]):
        self.places = places
        self.lat = np.array([p.lat for p in places])
        self.lon = np.array([p.lon for p in places])
        self.max_distance = np.array([p.kind.max_distance_m for p in places])

    def near(self, track: list[Point], limit: int = 4) -> list[NearbyPlace]:
        """The most interesting places near a (lat, lon) track: passes before peaks, then by distance."""
        lat0 = math.radians(track[0][0])
        track_lat = np.array([p[0] for p in track])[:, None]
        track_lon = np.array([p[1] for p in track])[:, None]
        # Equirectangular approximation: accurate to well under 1% over a few km.
        dy = (self.lat[None, :] - track_lat) * 111_195
        dx = (self.lon[None, :] - track_lon) * 111_195 * math.cos(lat0)
        distance = np.sqrt(dx**2 + dy**2).min(axis=0)

        hits = np.nonzero(distance <= self.max_distance)[0]
        found = [NearbyPlace(self.places[i], float(distance[i])) for i in hits]
        found.sort(key=lambda n: (n.place.kind.rank, n.distance_m))
        return found[:limit]
