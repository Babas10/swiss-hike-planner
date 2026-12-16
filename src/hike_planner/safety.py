"""Mountain safety warnings the code adds, whatever the model wrote.

The model may still recommend a route; these make sure the hiker sees the risk on the card
and on the hike's page: blue-white alpine trails, and snow likely high up in the cold
months when there is no forecast yet (the hike's page adds the forecast's own warnings).
"""

from __future__ import annotations

from datetime import date

from hike_planner.tools import avalanche

ALPINE_RANK = 2  # blue-white
ALPINE_MIN_M = 100
SNOW_LIKELY_M = 1800  # above this, snow is likely from November to May
SNOW_MONTHS = {11, 12, 1, 2, 3, 4, 5}


def trail_alerts(route: dict) -> list[dict]:
    """Blue-white alpine trails on the route."""
    alpine_m = (route.get("trails") or {}).get(str(ALPINE_RANK), 0)
    alerts = []
    if alpine_m >= ALPINE_MIN_M:
        alerts.append(
            {
                "level": "warn",
                "kind": "alpine",
                "km": round(alpine_m / 1000, 1),
                "text": (
                    f"About {alpine_m / 1000:.1f} km of blue-white alpine trail: for experienced "
                    "hikers only, with scrambling, exposed passages or glaciers possible."
                ),
            }
        )
    return alerts


def card_alerts(route: dict, day: date | None) -> list[dict]:
    """What an option's card shows before any forecast is fetched."""
    if route.get("kind") == "ski":
        return ski_alerts(route, ski_assessment(route, day))
    return trail_alerts(route) + season_alerts(route, day)


def ski_assessment(route: dict, day: date | None) -> avalanche.Assessment:
    """The tour's steep sections against the bulletin of the region of its top."""
    bulletin = avalanche.for_point(route["top_lat"], route["top_lon"], day)
    return avalanche.assess(route["sections"], bulletin)


def ski_alerts(route: dict, assessment: avalanche.Assessment) -> list[dict]:
    """The avalanche danger and what it means for this tour, and binding wildlife areas."""
    b = assessment.bulletin
    alerts = []
    if b is None:
        alerts.append(
            {
                "level": "warn",
                "kind": "avalanche_none",
                "text": (
                    "No avalanche bulletin covers this day yet (it comes out at 17:00 the day "
                    "before). Read it on slf.ch before you go."
                ),
            }
        )
    else:
        alerts.append(
            {
                "level": "warn" if b.level >= 3 else "info",
                "kind": "avalanche_level",
                "danger": b.level,
                "sub": b.subdivision,
                "region": b.region,
                "text": f"Avalanche danger {b.level_text} in {b.region}.",
            }
        )
        if assessment.verdict == "no_tours":
            alerts.append(
                {
                    "level": "warn",
                    "kind": "avalanche_no_tours",
                    "text": "Very high avalanche danger: no ski tours.",
                }
            )
        elif assessment.over_limit:
            over = assessment.over_limit
            alerts.append(
                {
                    "level": "warn",
                    "kind": "avalanche_over",
                    "danger": b.level,
                    "n": len(over),
                    "steepest": avalanche.CLASS_DEGREES[max(s["steepest"] for s in over)],
                    "text": (
                        f"{len(over)} steep section(s), up to "
                        f"{avalanche.CLASS_DEGREES[max(s['steepest'] for s in over)]}, are steeper "
                        f"than the usual rule of thumb for danger level {b.level} allows."
                    ),
                }
            )
        elif assessment.in_core:
            alerts.append(
                {
                    "level": "info",
                    "kind": "avalanche_core",
                    "n": len(assessment.in_core),
                    "text": (
                        f"{len(assessment.in_core)} steep section(s) face the aspects and lie at "
                        "the heights the bulletin warns about: within the rule of thumb, but "
                        "judge them on the spot."
                    ),
                }
            )
    for area in route.get("wildlife") or []:
        if area["binding"]:
            alerts.append(
                {
                    "level": "info",
                    "kind": "wildlife",
                    "name": area["name"],
                    "period": area["period"],
                    "text": (
                        f"Crosses the wildlife rest area {area['name']} ({area['period']}): "
                        "stay on the marked route."
                    ),
                }
            )
    descent = route.get("descent") or {}
    if descent.get("kind") == "elsewhere":
        alerts.append(
            {
                "level": "warn",
                "kind": "ski_down_elsewhere",
                "descent": route.get("descent_m"),
                "text": (
                    f"The descent ({route.get('descent_m')} m) ends at another place than the "
                    "start and is not drawn here: read the SAC description and plan the way "
                    "home from there."
                ),
            }
        )
    return alerts


def season_alerts(route: dict, day: date | None) -> list[dict]:
    """Without a forecast: snow is likely high up in the cold months."""
    month = (day or date.today()).month
    if month not in SNOW_MONTHS or route["max_alt_m"] < SNOW_LIKELY_M:
        return []
    return [
        {
            "level": "warn",
            "kind": "season_snow",
            "top_m": round(route["max_alt_m"]),
            "text": (
                f"This route reaches {route['max_alt_m']:.0f} m, where snow is likely at this time "
                "of year. Check that the trail is open before you go."
            ),
        }
    ]
