"""Small geometry helpers: Swiss coordinates, track simplification, hiking time."""

from __future__ import annotations

import math
from collections.abc import Sequence
from itertools import pairwise

Point = tuple[float, float]


def lv95_to_wgs84(east: float, north: float) -> Point:
    """Convert Swiss LV95 (EPSG:2056) to WGS84 (lat, lon).

    swisstopo's approximate formulas; accurate to about 1 m, plenty for hiking.
    """
    y = (east - 2_600_000) / 1_000_000
    x = (north - 1_200_000) / 1_000_000
    lon = 2.6779094 + 4.728982 * y + 0.791484 * y * x + 0.1306 * y * x**2 - 0.0436 * y**3
    lat = (
        16.9023892
        + 3.238272 * x
        - 0.270978 * y**2
        - 0.002528 * x**2
        - 0.0447 * y**2 * x
        - 0.0140 * x**3
    )
    return lat * 100 / 36, lon * 100 / 36


def sample(points: Sequence[Point], max_points: int) -> list[Point]:
    """Keep at most `max_points` evenly spaced points, always including the last one."""
    if len(points) <= max_points:
        return list(points)
    step = len(points) / (max_points - 1)
    picked = [points[int(i * step)] for i in range(max_points - 1)]
    picked.append(points[-1])
    return picked


def elevation_stats(altitudes: Sequence[float]) -> dict[str, int]:
    """Total ascent/descent and min/max altitude from a sampled profile."""
    ascent = sum(max(0.0, b - a) for a, b in pairwise(altitudes))
    descent = sum(max(0.0, a - b) for a, b in pairwise(altitudes))
    return {
        "ascent_m": round(ascent),
        "descent_m": round(descent),
        "min_alt_m": round(min(altitudes)),
        "max_alt_m": round(max(altitudes)),
    }


def hiking_time_min(profile: Sequence[tuple[float, float]]) -> int:
    """Estimated walking time in minutes, without breaks, from (distance m, altitude m) points.

    Tobler's hiking function, applied segment by segment along the elevation
    profile: speed = 6 * exp(-3.5 * |slope + 0.05|) km/h, which peaks at about
    6 km/h on a gentle downhill and drops on steep climbs and descents.
    """
    hours = 0.0
    for (d0, a0), (d1, a1) in pairwise(profile):
        run_m = d1 - d0
        if run_m <= 0:
            continue
        slope = (a1 - a0) / run_m
        speed_kmh = 6 * math.exp(-3.5 * abs(slope + 0.05))
        hours += (run_m / 1000) / speed_kmh
    return round(hours * 60)
