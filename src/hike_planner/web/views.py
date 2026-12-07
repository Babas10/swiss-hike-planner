"""Data for the web page that needs no model: route details and public transport.

Once the agent has proposed options, everything the hiker clicks is answered from
the same open-data sources directly. That is instant and costs no tokens.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime, time, timedelta

from hike_planner import geo
from hike_planner.network import rail
from hike_planner.rag import geoadmin, store
from hike_planner.tools import trains, weather
from hike_planner.tools.registry import highlights, route_summary

BREAK_MIN_PER_2H = 15  # the same rule the agent is told to use


class NotFound(LookupError):
    pass


def _route(route_id: str) -> dict:
    with store.connect() as conn:
        route = store.get_route(conn, route_id)
    if route is None:
        raise NotFound(f"Unknown route {route_id!r}")
    return route


def route_detail(route_id: str, day: date | None = None) -> dict:
    """Card data plus the track with its elevation profile, and the weather if a day is given.

    `profile` is a list of [distance km, altitude m, lat, lon]: the page draws the line
    and the elevation chart from the same points, so hovering the chart can move a
    marker along the route.
    """
    route = _route(route_id)
    if route_id.startswith(store.CUSTOM_PREFIX) or route.get("generated"):
        with store.connect() as conn:
            profile = store.get_stored_profile(conn, route_id)
    else:
        points = geoadmin.profile_points(geoadmin.track(route_id))
        profile = [
            [round(d / 1000, 3), round(alt), *(round(c, 6) for c in geo.lv95_to_wgs84(e, n))]
            for d, alt, e, n in points
        ]
    detail = route_summary(route) | {
        "highlights": highlights(route["card"]),
        "profile": profile,
        "start_stop": _nearest_stop(route["start_lat"], route["start_lon"]),
        "end_stop": _nearest_stop(route["end_lat"], route["end_lon"]),
        "forecast": None,
        "forecast_note": None,
    }
    if day is not None:
        try:
            forecast = weather.forecast(
                route["start_lat"], route["start_lon"], day, elevation_m=route["max_alt_m"]
            )
            detail["forecast"] = asdict(forecast) | {"summary": forecast.summary()}
        except weather.ForecastUnavailable as exc:
            detail["forecast_note"] = str(exc)
    return detail


def trip(route_id: str, origin: str, day: date, depart_after: time) -> dict:
    """Connections from `origin` to the start of the route, and back from its end.

    The way back is searched from the expected finish of the earliest arrival:
    arrival + walking time + breaks.
    """
    route = _route(route_id)
    start = _nearest_stop(route["start_lat"], route["start_lon"])
    end = _nearest_stop(route["end_lat"], route["end_lon"])
    if start is None or end is None:
        raise NotFound("No public transport stop near this route.")

    outbound = trains.find_connections(origin, start["id"], day, depart_after, limit=4)
    walk = route["hiking_time_min"]
    hike_min = walk + round(walk / 120 * BREAK_MIN_PER_2H)
    if outbound:
        finish = outbound[0].arrival + timedelta(minutes=hike_min)
    else:
        finish = datetime.combine(day, depart_after) + timedelta(minutes=hike_min)
    back = trains.find_connections(end["id"], origin, finish.date(), finish.time(), limit=4)
    return {
        "start_stop": start,
        "end_stop": end,
        "hike_min": hike_min,
        "expected_finish": finish.isoformat(),
        "outbound": [connection_json(c) for c in outbound],
        "return": [connection_json(c) for c in back],
    }


def connection_json(c: trains.Connection) -> dict:
    return {
        "departure": c.departure.isoformat(),
        "arrival": c.arrival.isoformat(),
        "duration_min": c.duration_min,
        "transfers": c.transfers,
        "legs": [
            {
                "line": leg.line,
                "from_stop": leg.from_stop,
                "departure": leg.departure.isoformat() if leg.departure else None,
                "to_stop": leg.to_stop,
                "arrival": leg.arrival.isoformat() if leg.arrival else None,
                # Train legs follow the tracks; other legs join their stops.
                "path": rail.leg_path(leg.stops) if leg.line != "walk" else leg.path,
            }
            for leg in c.legs
        ],
    }


def _nearest_stop(lat: float, lon: float) -> dict | None:
    stops = trains.nearest_stops(lat, lon, limit=1)
    return asdict(stops[0]) if stops else None
