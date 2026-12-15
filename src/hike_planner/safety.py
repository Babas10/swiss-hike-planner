"""Mountain safety warnings the code adds, whatever the model wrote.

The model may still recommend a route; these make sure the hiker sees the risk on the card
and on the hike's page: blue-white alpine trails, and snow likely high up in the cold
months when there is no forecast yet (the hike's page adds the forecast's own warnings).
"""

from __future__ import annotations

from datetime import date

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
    return trail_alerts(route) + season_alerts(route, day)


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
