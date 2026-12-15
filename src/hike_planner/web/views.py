"""Data for the web page that needs no model: route details and public transport.

Once the agent has proposed options, everything the hiker clicks is answered from
the same open-data sources directly. That is instant and costs no tokens.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
from xml.sax.saxutils import escape

from hike_planner import geo
from hike_planner.network import access, rail
from hike_planner.rag import geoadmin, store
from hike_planner.safety import season_alerts, ski_alerts, ski_assessment, trail_alerts
from hike_planner.tools import avalanche, closures, trains, weather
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


def route_detail(route_id: str, day: date | None = None, lang: str = "en") -> dict:
    """Card data plus the track with its elevation profile, and the weather if a day is given.

    `profile` is a list of [distance km, altitude m, lat, lon]: the page draws the line
    and the elevation chart from the same points, so hovering the chart can move a
    marker along the route.
    """
    route = _route(route_id)
    if route.get("kind") == "ski":
        return ski_detail(route, day)
    profile = _profile(route_id, route)
    detail = route_summary(route) | {
        "highlights": highlights(route["card"]),
        "profile": profile,
        "start_stop": stop_for(route["start_lat"], route["start_lon"], to_hike=True),
        "end_stop": stop_for(route["end_lat"], route["end_lon"], to_hike=False),
        "forecast": None,
        "forecast_note": None,
        "closures": closures.along([(p[2], p[3]) for p in profile], lang),
        "alerts": trail_alerts(route),
    }
    if day is not None:
        try:
            forecast = weather.forecast(
                route["start_lat"], route["start_lon"], day, elevation_m=route["max_alt_m"]
            )
            detail["forecast"] = asdict(forecast) | {"summary": forecast.summary()}
            detail["alerts"] += weather_alerts(forecast, route["max_alt_m"])
        except weather.ForecastUnavailable as exc:
            detail["forecast_note"] = str(exc)
            detail["alerts"] += season_alerts(route, day)
    else:
        detail["alerts"] += season_alerts(route, None)
    return detail


# Snow is what a ski tour wants: of the forecast's warnings it keeps wind, rain and fresh snow.
SKI_WEATHER_ALERTS = {"gusts", "wet", "fresh_snow"}
GEAR = {
    "level": "info",
    "kind": "ski_gear",
    "text": (
        "Carry an avalanche transceiver, a shovel and a probe, and know how to use them. "
        "This page is a planning aid: it cannot see the snow. Decide on the spot."
    ),
}


def ski_detail(route: dict, day: date | None) -> dict:
    """A ski tour's page: the track with its slope classes, the day's bulletin against its
    steep sections, the weather at the top, and when to be on the steep slopes."""
    profile = _profile(route["id"], route)
    assessment = ski_assessment(route, day)
    start = stop_for(route["start_lat"], route["start_lon"], to_hike=True)
    detail = route_summary(route) | {
        "highlights": [],
        "profile": profile,
        "start_stop": start,
        "end_stop": stop_for(route["start_lat"], route["start_lon"], to_hike=False),
        "forecast": None,
        "forecast_note": None,
        "closures": [],
        "alerts": ski_alerts(route, assessment),
        "sections": [
            m.section | {"in_core": m.in_core, "over_limit": m.over_limit}
            for m in assessment.matches
        ],
        "wildlife": route.get("wildlife") or [],
        "avalanche": assessment.bulletin.to_json() if assessment.bulletin else None,
        "avalanche_credit": avalanche.CREDIT,
        "timing": None,
    }
    if day is not None:
        try:
            forecast = weather.forecast(
                route["top_lat"], route["top_lon"], day, elevation_m=route["max_alt_m"]
            )
            detail["forecast"] = asdict(forecast) | {"summary": forecast.summary()}
            detail["alerts"] += [
                a
                for a in weather_alerts(forecast, route["max_alt_m"])
                if a["kind"] in SKI_WEATHER_ALERTS
            ]
            elevation = avalanche.timing_elevation(route["sections"], route["max_alt_m"])
            temps, sunrise = weather.temperatures(
                route["top_lat"], route["top_lon"], day, elevation_m=elevation
            )
            timing = avalanche.timing(assessment.bulletin, temps, sunrise, elevation)
            detail["timing"] = asdict(timing)
            detail["alerts"] += timing.alerts()
        except weather.ForecastUnavailable as exc:
            detail["forecast_note"] = str(exc)
    detail["alerts"].append(GEAR)
    return detail


# Thresholds for the warnings on a hike's page. The forecast is for the highest point.
DEEP_SNOW_CM = 10
STRONG_GUSTS_KMH = 60
HEAVY_RAIN_MM = 5


def weather_alerts(f: weather.DayForecast, max_alt_m: float) -> list[dict]:
    """Plain warnings from the day's forecast: snow, fresh snow, wind and heavy rain.

    Each is {"level": "warn" | "info", "kind", "text"} plus the numbers in the text, so the
    page can word it in the visitor's language. Daylight is checked on the page, which
    knows when the hiker will finish.
    """
    alerts = []
    top = f"{max_alt_m:.0f} m"
    if f.snow_depth_cm >= DEEP_SNOW_CM:
        alerts.append(
            {
                "level": "warn",
                "kind": "deep_snow",
                "cm": f.snow_depth_cm,
                "top_m": round(max_alt_m),
                "text": (
                    f"About {f.snow_depth_cm} cm of snow on the ground at the highest point ({top}). "
                    "Check that the trail is open in winter; you may need boots, poles or snowshoes."
                ),
            }
        )
    elif f.snow_depth_cm > 0:
        alerts.append(
            {
                "level": "info",
                "kind": "some_snow",
                "cm": f.snow_depth_cm,
                "top_m": round(max_alt_m),
                "text": (
                    f"A little snow at the highest point ({top}, about {f.snow_depth_cm} cm): "
                    "the trail may be icy in places."
                ),
            }
        )
    elif f.min_freezing_level_m < max_alt_m and f.total_precipitation_mm >= 1:
        alerts.append(
            {
                "level": "info",
                "kind": "fresh_snow",
                "m": f.min_freezing_level_m,
                "text": (f"Fresh snow possible above about {f.min_freezing_level_m} m."),
            }
        )
    if f.max_gusts_kmh >= STRONG_GUSTS_KMH:
        alerts.append(
            {
                "level": "warn",
                "kind": "gusts",
                "kmh": round(f.max_gusts_kmh),
                "text": (
                    f"Strong gusts up to {f.max_gusts_kmh:.0f} km/h: take care on ridges and exposed sections."
                ),
            }
        )
    if f.total_precipitation_mm >= HEAVY_RAIN_MM and f.max_rain_chance_pct >= 60:
        alerts.append(
            {
                "level": "info",
                "kind": "wet",
                "mm": round(f.total_precipitation_mm),
                "text": (
                    f"Wet day: about {f.total_precipitation_mm:.0f} mm of rain or snow expected."
                ),
            }
        )
    return alerts


def _profile(route_id: str, route: dict) -> list[list[float]]:
    """[distance km, altitude m, lat, lon] along the route."""
    if route_id.startswith((store.CUSTOM_PREFIX, store.SKI_PREFIX)) or route.get("generated"):
        with store.connect() as conn:
            return store.get_stored_profile(conn, route_id)
    points = geoadmin.profile_points(geoadmin.track(route_id))
    return [
        [round(d / 1000, 3), round(alt), *(round(c, 6) for c in geo.lv95_to_wgs84(e, n))]
        for d, alt, e, n in points
    ]


def route_gpx(route_id: str) -> tuple[str, str]:
    """The route as a GPX track, for a phone or watch app: (file name, GPX text)."""
    route = _route(route_id)
    return gpx_filename(route["title"]), to_gpx(route["title"], _profile(route_id, route))


def gpx_filename(title: str) -> str:
    ascii_title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^A-Za-z0-9]+", "-", ascii_title).strip("-").lower()[:60]
    return f"{slug or 'hike'}.gpx"


def to_gpx(title: str, profile: list[list[float]]) -> str:
    name = escape(title)
    points = "\n".join(
        f'      <trkpt lat="{lat}" lon="{lon}"><ele>{alt}</ele></trkpt>'
        for _, alt, lat, lon, *_ in profile  # a ski tour adds the slope class
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" creator="hikerli.ch" xmlns="http://www.topografix.com/GPX/1/1">\n'
        f"  <metadata><name>{name}</name></metadata>\n"
        f"  <trk>\n    <name>{name}</name>\n    <trkseg>\n{points}\n    </trkseg>\n  </trk>\n</gpx>\n"
    )


def trip(route_id: str, origin: str, day: date, depart_after: time) -> dict:
    """Connections from `origin` to the start of the route, and back from its end.

    The stops are the ones with the quickest walk to the start and from the end (see
    stop_for). The way back is searched from the earliest arrival + the walk to the
    start + walking time and breaks + the walk from the end to the stop.
    """
    route = _route(route_id)
    start = stop_for(route["start_lat"], route["start_lon"], to_hike=True)
    end = stop_for(route["end_lat"], route["end_lon"], to_hike=False)
    if start is None or end is None:
        raise NotFound("No public transport stop near this route.")

    outbound = trains.find_connections(origin, start["id"], day, depart_after, limit=4)
    walk = route["hiking_time_min"]
    hike_min = walk + round(walk / 120 * BREAK_MIN_PER_2H)
    arrive = outbound[0].arrival if outbound else datetime.combine(day, depart_after)
    finish = arrive + timedelta(minutes=(start["walk_min"] or 0) + hike_min)
    at_stop = finish + timedelta(minutes=end["walk_min"] or 0)
    back = trains.find_connections(end["id"], origin, at_stop.date(), at_stop.time(), limit=4)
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
        "from": {"id": c.origin[0], "name": c.origin[1]} if c.origin else None,
        "to": {"id": c.destination[0], "name": c.destination[1]} if c.destination else None,
        "legs": [
            {
                "line": leg.line,
                "from_stop": leg.from_stop,
                "departure": leg.departure.isoformat() if leg.departure else None,
                "to_stop": leg.to_stop,
                "towards": leg.towards,
                "from_platform": leg.from_platform,
                "to_platform": leg.to_platform,
                "arrival": leg.arrival.isoformat() if leg.arrival else None,
                # Train legs follow the tracks; other legs join their stops.
                "path": rail.leg_path(leg.stops) if leg.line != "walk" else leg.path,
            }
            for leg in c.legs
        ],
    }


# A timetable stop this close to a hike's start or end is simply the one to use.
CLOSE_STOP_M = 400


def stop_for(lat: float, lon: float, *, to_hike: bool) -> dict | None:
    """The stop to get off at for a hike starting at lat/lon (to_hike), or to take after
    one ending there: {"id", "name", "walk_min", "path"}.

    A timetable stop right there wins. Otherwise the quickest walk over the trail
    network decides, so the stop is never across a ridge. If the network has no answer
    (a hut far from any stop), the nearest stop is kept, without a walking time.
    """
    near = trains.nearest_stops(lat, lon, limit=1)
    if near and near[0].distance_m is not None and near[0].distance_m <= CLOSE_STOP_M:
        walk = round(near[0].distance_m / access.FLAT_SPEED_MS / 60)
        return {"id": near[0].id, "name": near[0].name, "walk_min": walk, "path": []}
    found = access.access_stop(lat, lon, to_hike=to_hike)
    if found:
        return found
    if near:
        return {"id": near[0].id, "name": near[0].name, "walk_min": None, "path": []}
    return None
