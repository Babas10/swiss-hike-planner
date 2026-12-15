"""The SLF avalanche bulletin, matched with a ski tour's steep slopes.

The bulletin (WSL Institute for Snow and Avalanche Research SLF, CC BY 4.0, aws.slf.ch)
gives for each of about 150 regions a danger level, and for each avalanche problem the
aspects and elevations where it is worst (the "core zone"). Published at 17:00 for the
next day, updated at 08:00.

The code, not the model, compares it with the tour: which steep sections lie in the core
zone, and which are steeper than the rule of thumb taught in Swiss avalanche courses
allows for the day's level (the reduction method):

    moderate (2)      avoid slopes over 40° in the core zone
    considerable (3)  avoid slopes over 35° in the core zone, over 40° anywhere
    high (4)          stay on slopes under 30°, and out from under steeper ones
    very high (5)     no tours

It is a planning aid. It cannot see the snow, and the page and the model say so.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from hike_planner.http import cached_json

log = logging.getLogger(__name__)

URL = "https://aws.slf.ch/api/bulletin/caaml/{lang}/geojson"
PAGE = "https://www.slf.ch/en/avalanche-bulletin-and-snow-situation/"
CREDIT = "Avalanche bulletin: WSL Institute for Snow and Avalanche Research SLF"
CACHE_S = 900
# Evaluations and tests set this to a saved bulletin, so a case reads the same snow every time.
FIXTURE_ENV = "HIKE_AVALANCHE_BULLETIN"

LEVELS = {"low": 1, "moderate": 2, "considerable": 3, "high": 4, "very_high": 5}
LEVEL_NAMES = {v: k.replace("_", " ") for k, v in LEVELS.items()}
SUBDIVISIONS = {"minus": "-", "neutral": "=", "plus": "+"}
TREELINE_M = 2000  # the bulletin sometimes says "treeline"; it is about here in the Alps
# Problems that are not about slab avalanches a skier sets off: no steepness rule for them.
NOT_SKIER_TRIGGERED = {"gliding_snow", "no_distinct_avalanche_problem", "favourable_situation"}
# Steepness class to avoid (1: 30°+, 2: 35°+, 3: 40°+) in the core zone / anywhere, by level.
CORE_LIMIT = {2: 3, 3: 2, 4: 1}
ANYWHERE_LIMIT = {3: 3, 4: 1}
LIMIT_DEGREES = {1: 30, 2: 35, 3: 40}
ZONE = ZoneInfo("Europe/Zurich")


@dataclass
class Problem:
    kind: str  # e.g. "wind_slab", "persistent_weak_layers", "wet_snow"
    level: int
    aspects: list[str]  # empty: all aspects
    lower_m: int | None
    upper_m: int | None
    period: str  # "all_day", or "earlier" / "later" on days with a daily cycle

    def covers(self, aspect: str | None, low_m: float, high_m: float) -> bool:
        if self.aspects and aspect not in self.aspects:
            return False
        if self.lower_m is not None and high_m < self.lower_m:
            return False
        return not (self.upper_m is not None and low_m > self.upper_m)

    def text(self) -> str:
        where = ", ".join(self.aspects) if self.aspects else "all aspects"
        if self.lower_m is not None:
            where += f", above {self.lower_m} m"
        if self.upper_m is not None:
            where += f", below {self.upper_m} m"
        when = "" if self.period == "all_day" else f" ({self.period} in the day)"
        return f"{self.kind.replace('_', ' ')}{when}: {where}"


@dataclass
class Bulletin:
    region_id: str
    region: str
    level: int  # the highest level of the day; 0 when there is no rating (no snow)
    subdivision: str
    valid_from: datetime
    valid_to: datetime
    problems: list[Problem] = field(default_factory=list)
    later_level: int | None = None  # with a daily cycle: the level later in the day

    @property
    def level_text(self) -> str:
        if not self.level:
            return "no rating"
        return f"{self.level}{self.subdivision} ({LEVEL_NAMES[self.level]})"

    def summary(self) -> str:
        lines = [
            (
                f"Avalanche danger {self.level_text} in {self.region}, "
                f"valid {self.valid_from:%a %d.%m %H:%M} to {self.valid_to:%a %d.%m %H:%M}."
            )
        ]
        lines += [f"  Problem: {p.text()}" for p in self.problems]
        return "\n".join(lines)

    def to_json(self) -> dict:
        return {
            "region": self.region,
            "level": self.level,
            "subdivision": self.subdivision,
            "later_level": self.later_level,
            "valid_from": self.valid_from.isoformat(),
            "valid_to": self.valid_to.isoformat(),
            "problems": [p.__dict__ for p in self.problems],
        }


def _bound(value: str | None) -> int | None:
    if value is None:
        return None
    return TREELINE_M if value == "treeline" else int(float(value))


def parse(properties: dict) -> Bulletin:
    ratings = properties.get("dangerRatings") or []
    levels = [LEVELS.get(r.get("mainValue"), 0) for r in ratings]
    top = max(range(len(levels)), key=lambda i: levels[i]) if levels else None
    later = [LEVELS.get(r["mainValue"], 0) for r in ratings if r.get("validTimePeriod") == "later"]
    problems = []
    for p in properties.get("avalancheProblems") or []:
        elevation = p.get("elevation") or {}
        problems.append(
            Problem(
                kind=p.get("problemType", "unknown"),
                level=LEVELS.get(p.get("dangerRatingValue"), 0),
                aspects=list(p.get("aspects") or []),
                lower_m=_bound(elevation.get("lowerBound")),
                upper_m=_bound(elevation.get("upperBound")),
                period=p.get("validTimePeriod") or "all_day",
            )
        )
    sub = ""
    if top is not None:
        sub = ((ratings[top].get("customData") or {}).get("CH") or {}).get("subdivision", "")
    region = properties["regions"][0]
    valid = properties["validTime"]
    return Bulletin(
        region_id=region["regionID"],
        region=region["name"],
        level=levels[top] if top is not None else 0,
        subdivision=SUBDIVISIONS.get(sub, ""),
        valid_from=datetime.fromisoformat(valid["startTime"]).astimezone(ZONE),
        valid_to=datetime.fromisoformat(valid["endTime"]).astimezone(ZONE),
        problems=problems,
        later_level=max(later) if later else None,
    )


def _features(lang: str = "en") -> list[dict]:
    fixture = os.getenv(FIXTURE_ENV)
    if fixture:
        return json.loads(Path(fixture).read_text())["features"]
    return cached_json("slf-bulletin", "GET", URL.format(lang=lang), max_age_s=CACHE_S)["features"]


def _inside(lat: float, lon: float, ring: list) -> bool:
    """Ray casting: is (lon, lat) inside the polygon ring?"""
    inside = False
    for (x0, y0), (x1, y1) in zip(ring, ring[1:] + ring[:1]):
        if (y0 > lat) != (y1 > lat) and lon < x0 + (lat - y0) * (x1 - x0) / (y1 - y0):
            inside = not inside
    return inside


def _contains(geometry: dict, lat: float, lon: float) -> bool:
    polygons = (
        [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]
    )
    for rings in polygons:
        if _inside(lat, lon, [p[:2] for p in rings[0]]) and not any(
            _inside(lat, lon, [p[:2] for p in hole]) for hole in rings[1:]
        ):
            return True
    return False


def for_point(lat: float, lon: float, day: date | None = None) -> Bulletin | None:
    """The bulletin for the region at lat/lon, if it covers `day` (noon). None otherwise."""
    noon = datetime.combine(day or date.today(), time(12), ZONE)
    for feature in _features():
        if feature.get("geometry") and _contains(feature["geometry"], lat, lon):
            properties = feature["properties"]
            if "validTime" not in properties:  # a region the SLF gives no rating today
                return None
            try:
                bulletin = parse(properties)
            except (KeyError, TypeError, ValueError):  # a format change must not stop the search
                log.warning("unreadable avalanche bulletin at %.3f, %.3f", lat, lon, exc_info=True)
                return None
            return bulletin if bulletin.valid_from <= noon < bulletin.valid_to else None
    return None


def region_name(lat: float, lon: float) -> str | None:
    """The bulletin region at a point, whatever the day (for the tour's description)."""
    try:
        features = _features()
    except Exception:  # noqa: BLE001 - no bulletin (summer, offline): the name is optional
        return None
    for feature in features:
        if feature.get("geometry") and _contains(feature["geometry"], lat, lon):
            return feature["properties"]["regions"][0]["name"]
    return None


# ------------------------------------------------------------------ matching with a tour


@dataclass
class Match:
    """A steep section of the tour, seen against the day's bulletin."""

    section: dict  # from the tour: from_km, to_km, steepest, on_track, aspect, min/max_alt_m
    in_core: bool  # its aspect and height are in a problem's core zone
    over_limit: bool  # steeper than the rule of thumb allows today


@dataclass
class Assessment:
    bulletin: Bulletin | None
    matches: list[Match]

    @property
    def over_limit(self) -> list[dict]:
        return [m.section for m in self.matches if m.over_limit]

    @property
    def in_core(self) -> list[dict]:
        return [m.section for m in self.matches if m.in_core]

    @property
    def verdict(self) -> str:
        """no_bulletin, no_tours (level 5), over_limit, or within_rule."""
        if self.bulletin is None:
            return "no_bulletin"
        if self.bulletin.level >= 5:
            return "no_tours"
        return "over_limit" if self.over_limit else "within_rule"

    def text(self) -> str:
        """What the model reads about this tour on this day."""
        if self.bulletin is None:
            return (
                "  Avalanche bulletin: none covers this day and place yet (it is published at "
                "17:00 the day before; regions with too little snow get no rating). The steep "
                "sections below cannot be judged against it."
            )
        b = self.bulletin
        lines = [f"  Avalanche danger {b.level_text} in {b.region}."]
        lines += [f"    Problem: {p.text()}" for p in b.problems]
        if self.verdict == "no_tours":
            lines.append("  Very high danger: no ski tours today.")
        elif self.over_limit:
            limit = LIMIT_DEGREES[CORE_LIMIT[b.level]] if b.level in CORE_LIMIT else None
            lines.append(
                f"  OVER THE RULE OF THUMB for level {b.level}"
                + (f" (avoid slopes over {limit}° where the bulletin warns)" if limit else "")
                + ": "
                + "; ".join(_section_text(s) for s in self.over_limit)
            )
        elif self.in_core:
            lines.append(
                "  Steep sections in the bulletin's aspects and elevations, but within the rule "
                "of thumb: " + "; ".join(_section_text(s) for s in self.in_core)
            )
        else:
            lines.append("  No steep section in the aspects and elevations the bulletin names.")
        return "\n".join(lines)


CLASS_DEGREES = {1: "30-35°", 2: "35-40°", 3: "40-45°", 4: "45-50°", 5: "over 50°"}


def _section_text(s: dict) -> str:
    where = "on the track" if s["on_track"] else "above the track"
    facing = f" facing {s['aspect']}" if s.get("aspect") else ""
    return f"{CLASS_DEGREES[s['steepest']]} {where}{facing} at {s['min_alt_m']}-{s['max_alt_m']} m"


def assess(sections: list[dict], bulletin: Bulletin | None) -> Assessment:
    """Each steep section against the bulletin: in the core zone? over the rule of thumb?"""
    if bulletin is None:
        return Assessment(None, [Match(s, False, False) for s in sections])
    slab = [p for p in bulletin.problems if p.kind not in NOT_SKIER_TRIGGERED]
    matches = []
    for s in sections:
        core = any(p.covers(s.get("aspect"), s["min_alt_m"], s["max_alt_m"]) for p in slab)
        limit_core = CORE_LIMIT.get(bulletin.level)
        limit_any = ANYWHERE_LIMIT.get(bulletin.level)
        over = bulletin.level >= 5 or bool(
            (core and limit_core and s["steepest"] >= limit_core)
            or (limit_any and s["steepest"] >= limit_any)
        )
        matches.append(Match(s, core, over))
    return Assessment(bulletin, matches)


# ------------------------------------------------------------------ when to go

SUNNY = {"E", "SE", "S", "SW", "W"}  # slopes the sun warms during the day
WET_PROBLEMS = {"wet_snow", "gliding_snow"}
FIRST_LIGHT_MIN = 30  # light enough to skin up about half an hour before sunrise


@dataclass
class Timing:
    """When to be on the steep slopes, from the bulletin and the forecast.

    Wet snow avalanches follow the day: the snow that froze overnight weakens as it warms,
    on east slopes first, then south and west. So on such days: leave at first light and
    be off the steep sunny slopes before it thaws. Dry slab avalanches do not follow the
    day: an early start does not make them safer, and the advice says so.
    """

    first_light: str  # "06:45"
    elevation_m: int  # where the temperatures are taken: the steep sunny slopes, or the top
    thaw_at: str | None  # first hour from 08:00 above 0 °C there
    no_refreeze: bool  # no frost there before dawn: the snow may be weak from the start
    wet: bool  # the bulletin names a wet snow problem, or a daily cycle
    dry_slab: bool  # the bulletin's problems are (also) dry slabs

    def alerts(self) -> list[dict]:
        alerts = []
        if self.no_refreeze:
            alerts.append(
                {
                    "level": "warn",
                    "kind": "no_refreeze",
                    "m": self.elevation_m,
                    "text": (
                        f"No frost overnight at {self.elevation_m} m: the snow may be wet and "
                        "weak from the morning on."
                    ),
                }
            )
        if self.no_refreeze:
            pass  # without frost there is no early window: the warning above says so
        elif self.thaw_at and self.wet:
            alerts.append(
                {
                    "level": "warn",
                    "kind": "thaw",
                    "start": self.first_light,
                    "thaw": self.thaw_at,
                    "m": self.elevation_m,
                    "text": (
                        f"Start at first light ({self.first_light}) and be off the steep slopes "
                        f"facing east, south and west by {self.thaw_at}: it is above 0 °C at "
                        f"{self.elevation_m} m from then."
                    ),
                }
            )
        elif self.thaw_at:
            alerts.append(
                {
                    "level": "info",
                    "kind": "thaw_later",
                    "start": self.first_light,
                    "thaw": self.thaw_at,
                    "m": self.elevation_m,
                    "text": (
                        f"Above 0 °C at {self.elevation_m} m from about {self.thaw_at}: an early "
                        f"start (first light {self.first_light}) keeps you ahead of the softening snow."
                    ),
                }
            )
        if self.dry_slab and not self.wet:
            alerts.append(
                {
                    "level": "info",
                    "kind": "dry_slab_all_day",
                    "text": (
                        "Today's problem is dry slabs: they are no safer early in the morning, "
                        "so the time of day does not help with them."
                    ),
                }
            )
        return alerts

    def text(self) -> str:
        return " ".join(a["text"] for a in self.alerts()) or (
            f"First light {self.first_light}; it stays below 0 °C at {self.elevation_m} m."
        )


def timing_elevation(sections: list[dict], top_alt_m: int) -> int:
    """Where the warming matters: the highest steep slope facing the sun, else the top."""
    sunny = [s["max_alt_m"] for s in sections if s.get("aspect") in SUNNY]
    return max(sunny) if sunny else top_alt_m


def timing(
    bulletin: Bulletin | None,
    temps: list[tuple[int, float]],
    sunrise: datetime,
    elevation_m: int,
) -> Timing:
    first_light = (sunrise - timedelta(minutes=FIRST_LIGHT_MIN)).strftime("%H:%M")
    night = [t for hour, t in temps if hour <= 6]
    thaw = next((hour for hour, t in temps if 8 <= hour <= 17 and t > 0), None)
    problems = bulletin.problems if bulletin else []
    wet = any(p.kind in WET_PROBLEMS for p in problems) or bool(
        bulletin and bulletin.later_level is not None
    )
    dry = any(p.kind not in WET_PROBLEMS | NOT_SKIER_TRIGGERED for p in problems)
    return Timing(
        first_light=first_light,
        elevation_m=elevation_m,
        thaw_at=f"{thaw:02d}:00" if thaw is not None else None,
        no_refreeze=bool(night) and min(night) > 0,
        wet=wet,
        dry_slab=dry,
    )
