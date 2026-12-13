"""Public transport connections in Switzerland, via transport.opendata.ch.

The API does the routing (changes, walking between stops) and covers trains,
buses, boats and cable cars. Results are cached for an hour, and the agent only
ever sees a compact summary, which is what keeps token use low.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

import httpx

from hike_planner.http import cached_json

API = "https://transport.opendata.ch/v1"
CACHE_S = 3600


@dataclass
class Stop:
    id: str
    name: str
    distance_m: int | None


@dataclass
class Leg:
    line: str  # e.g. "IR35", "B541", or "walk"
    from_stop: str
    departure: datetime | None
    to_stop: str
    arrival: datetime | None
    path: list[tuple[float, float]] = field(default_factory=list, repr=False)  # (lat, lon)
    towards: str | None = None  # the line's terminus, as shown on the departure board
    from_platform: str | None = None
    to_platform: str | None = None
    # (stop number, lat, lon) of every stop served, to route the leg on the rail network.
    stops: list[tuple[int | None, float, float]] = field(default_factory=list, repr=False)

    def __str__(self) -> str:
        dep = self.departure.strftime("%H:%M") if self.departure else "--:--"
        arr = self.arrival.strftime("%H:%M") if self.arrival else "--:--"
        return f"{self.line} {self.from_stop} {dep} -> {self.to_stop} {arr}"


@dataclass
class Connection:
    departure: datetime
    arrival: datetime
    duration_min: int
    transfers: int
    legs: list[Leg]
    # First and last stop as (id, name): the ids let a link open the same search on sbb.ch.
    origin: tuple[str | None, str] | None = None
    destination: tuple[str | None, str] | None = None

    def summary(self) -> str:
        head = (
            f"{self.departure:%a %d.%m %H:%M} -> {self.arrival:%H:%M} "
            f"({self.duration_min} min, {self.transfers} change{'s' if self.transfers != 1 else ''})"
        )
        return head + "\n" + "\n".join(f"  {leg}" for leg in self.legs)


def nearest_stops(lat: float, lon: float, limit: int = 3) -> list[Stop]:
    """Public transport stops closest to a point, nearest first."""
    response = cached_json(
        "transport-locations",
        "GET",
        f"{API}/locations",
        params={"x": f"{lat:.5f}", "y": f"{lon:.5f}", "type": "station"},
    )
    stops = [
        Stop(s["id"], s["name"], s.get("distance"))
        for s in response.get("stations", [])
        # Entries without an icon are places, not stops with any service.
        if s.get("id") and s.get("icon")
    ]
    return stops[:limit]


def find_connections(
    origin: str,
    destination: str,
    day: date,
    at: time,
    *,
    arrive_by: bool = False,
    limit: int = 3,
) -> list[Connection]:
    """Connections leaving after `at`, or arriving before it when `arrive_by` is set."""
    response = cached_json(
        "transport-connections",
        "GET",
        f"{API}/connections",
        params={
            "from": origin,
            "to": destination,
            "date": day.isoformat(),
            "time": at.strftime("%H:%M"),
            "isArrivalTime": int(arrive_by),
            "limit": limit,
        },
        max_age_s=CACHE_S,
    )
    return [parse_connection(c) for c in response.get("connections", [])]


def parse_connection(raw: dict) -> Connection:
    return Connection(
        departure=_timestamp(raw["from"]["departure"]),
        arrival=_timestamp(raw["to"]["arrival"]),
        duration_min=_duration_min(raw["duration"]),
        transfers=raw.get("transfers", 0),
        legs=[_parse_leg(section) for section in raw["sections"]],
        origin=_station(raw["from"]),
        destination=_station(raw["to"]),
    )


def _station(checkpoint: dict) -> tuple[str | None, str] | None:
    station = checkpoint.get("station") or {}
    return (station.get("id"), station["name"]) if station.get("name") else None


def _parse_leg(section: dict) -> Leg:
    journey = section.get("journey")
    if journey:
        line = f"{journey.get('category') or ''}{journey.get('number') or ''}".strip() or "?"
    else:
        line = "walk"  # sections without a journey are transfers on foot
    stops = _stops(section)
    return Leg(
        line=line,
        from_stop=section["departure"]["station"]["name"],
        departure=_timestamp(section["departure"].get("departure")),
        to_stop=section["arrival"]["station"]["name"],
        arrival=_timestamp(section["arrival"].get("arrival")),
        path=[(lat, lon) for _, lat, lon in stops],
        stops=stops,
        towards=(journey or {}).get("to"),
        from_platform=section["departure"].get("platform") or None,
        to_platform=section["arrival"].get("platform") or None,
    )


def _stops(section: dict) -> list[tuple[int | None, float, float]]:
    """Stop number and coordinates of every stop along the leg, for drawing it on a map."""
    stops = (section.get("journey") or {}).get("passList") or [
        section["departure"],
        section["arrival"],
    ]
    points = []
    for stop in stops:
        coordinate = (stop.get("station") or {}).get("coordinate") or {}
        # The API calls latitude "x" and longitude "y".
        if coordinate.get("x") is not None and coordinate.get("y") is not None:
            uic = (stop.get("station") or {}).get("id")
            uic = int(uic) if uic and str(uic).isdigit() else None
            points.append((uic, coordinate["x"], coordinate["y"]))
    return points


def _timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z")


def _duration_min(value: str) -> int:
    """'00d01:38:00' -> 98"""
    match = re.fullmatch(r"(\d+)d(\d+):(\d+):(\d+)", value)
    if not match:
        raise ValueError(f"unexpected duration {value!r}")
    days, hours, minutes, _ = map(int, match.groups())
    return days * 1440 + hours * 60 + minutes


TRAVEL_DEPART = time(7, 0)


def reference_day(today: date | None = None) -> date:
    """The next Saturday: travel times are compared on a typical hiking day."""
    today = today or date.today()
    return today + timedelta(days=(5 - today.weekday()) % 7 or 7)


def travel_minutes(origin: str, lat: float, lon: float, day: date | None = None) -> int | None:
    """Quickest public transport time from `origin` to the stop nearest a point.

    Looks at the first connections after 07:00 on `day` (default: next Saturday).
    None if there is no stop nearby or no connection.
    """
    stops = nearest_stops(lat, lon, limit=1)
    if not stops:
        return None
    try:
        connections = find_connections(
            origin, stops[0].id, day or reference_day(), TRAVEL_DEPART, limit=4
        )
    except httpx.HTTPError:
        return None
    return min((c.duration_min for c in connections), default=None)
