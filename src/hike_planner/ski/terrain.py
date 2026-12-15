"""Steepness, aspect and height along a ski tour, from two sets of map tiles.

- Steepness: swisstopo's "slope classes over 30°" layer (ch.swisstopo.hangneigung-ueber_30),
  derived from swissALTI3D at 10 m, in the classes the SLF recommends. It is the layer the
  map shows, so the analysis and the map agree.
- Height and aspect (which way a slope faces): the Terrarium elevation tiles (Mapzen, on
  AWS), about 30 m apart. Enough to tell north from east on a slope, not to measure it.

Tiles are cached under data/raw/tiles/, so a second run downloads nothing. Only the
ingestion uses this module (it needs Pillow: pip install -e ".[data]").
"""

from __future__ import annotations

import io
import itertools
import math
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import numpy as np

from hike_planner.config import CACHE_DIR
from hike_planner.http import _client

SLOPE_URL = (
    "https://wmts.geo.admin.ch/1.0.0/ch.swisstopo.hangneigung-ueber_30/default/current/3857/"
    "{z}/{x}/{y}.png"
)
TERRAIN_URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
SLOPE_ZOOM = 14  # about 6.6 m per pixel in Switzerland, finer than the 10 m model
TERRAIN_ZOOM = 12  # about 26 m per pixel, the resolution of the terrain data here

# The layer's colours (its legend) -> class: 1 is 30-35°, 2 35-40°, 3 40-45°, 4 45-50°, 5 over 50°.
SLOPE_COLORS = {
    (242, 229, 10): 1,
    (244, 111, 36): 2,
    (222, 5, 91): 3,
    (200, 137, 187): 4,
    (75, 75, 75): 5,
}
CLASS_LABELS = {0: "under 30°", 1: "30-35°", 2: "35-40°", 3: "40-45°", 4: "45-50°", 5: "over 50°"}
ASPECTS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]

STEP_M = 20  # one sample every 20 m along the track
ABOVE_M = 60  # steep slopes this close and higher than the track can release onto it
# Slopes narrower than about 2 x OPENING + 1 pixels (~30 m) are dropped (see open_slopes).
# Checked against the SAC grades of 120 tours, which say how steep the key passages are:
# this way most WS tours (30°+) measure 30-40°, ZS (35°+) 35-40°, S (40°+) 35-50°. It errs
# on the steep side rather than the gentle one.
OPENING = 2


def _pixel(lat: float, lon: float, zoom: int) -> tuple[float, float]:
    """Web Mercator pixel coordinates of a point at `zoom` (256 px tiles)."""
    size = 256 * 2**zoom
    x = (lon + 180) / 360 * size
    y = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * size
    return x, y


def metres_per_pixel(lat: float, zoom: int) -> float:
    return 156543.03 * math.cos(math.radians(lat)) / 2**zoom


def _tile_bytes(url: str, name: str) -> bytes | None:
    path = CACHE_DIR / "tiles" / name
    if path.exists():
        return path.read_bytes() or None  # an empty file: the server had no tile there
    response = _client.get(url)
    if response.status_code in (204, 400, 404):
        data = b""
    else:
        response.raise_for_status()
        data = response.content
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return data or None


def _slope_tile(z: int, x: int, y: int) -> np.ndarray:
    from PIL import Image

    data = _tile_bytes(SLOPE_URL.format(z=z, x=x, y=y), f"slope/{z}/{x}/{y}.png")
    classes = np.zeros((256, 256), np.uint8)
    if data:
        rgba = np.asarray(Image.open(io.BytesIO(data)).convert("RGBA")).astype(int)
        painted = rgba[..., 3] > 0
        palette = np.array(list(SLOPE_COLORS))
        # Nearest legend colour, so a blended pixel at a class border still gets a class.
        distance = ((rgba[..., None, :3] - palette[None, None]) ** 2).sum(-1)
        classes[painted] = np.array(list(SLOPE_COLORS.values()))[distance.argmin(-1)][painted]
    return classes


def _terrain_tile(z: int, x: int, y: int) -> np.ndarray:
    from PIL import Image

    data = _tile_bytes(TERRAIN_URL.format(z=z, x=x, y=y), f"terrarium/{z}/{x}/{y}.png")
    if not data:
        return np.full((256, 256), np.nan, np.float32)
    rgb = np.asarray(Image.open(io.BytesIO(data)).convert("RGB")).astype(np.float32)
    return rgb[..., 0] * 256 + rgb[..., 1] + rgb[..., 2] / 256 - 32768


@dataclass
class Mosaic:
    """The tiles under a bounding box, joined into one array."""

    zoom: int
    x0: int  # pixel offset of the array's corner
    y0: int
    grid: np.ndarray

    @classmethod
    def load(cls, lats: list[float], lons: list[float], zoom: int, fetch, pad_px: int = 16):
        xs, ys = zip(*(_pixel(la, lo, zoom) for la, lo in zip(lats, lons)))
        tx0, tx1 = int((min(xs) - pad_px) // 256), int((max(xs) + pad_px) // 256)
        ty0, ty1 = int((min(ys) - pad_px) // 256), int((max(ys) + pad_px) // 256)
        keys = [(x, y) for y in range(ty0, ty1 + 1) for x in range(tx0, tx1 + 1)]
        with ThreadPoolExecutor(max_workers=6) as pool:
            tiles = dict(zip(keys, pool.map(lambda k: fetch(zoom, *k), keys)))
        rows = [
            np.hstack([tiles[(x, y)] for x in range(tx0, tx1 + 1)]) for y in range(ty0, ty1 + 1)
        ]
        return cls(zoom, tx0 * 256, ty0 * 256, np.vstack(rows))

    def index(self, lat: float, lon: float) -> tuple[int, int]:
        x, y = _pixel(lat, lon, self.zoom)
        return int(y - self.y0), int(x - self.x0)


@dataclass
class Sample:
    km: float
    alt: float
    lat: float
    lon: float
    on_track: int  # slope class under the track (0: under 30°)
    above: int  # steepest class within ABOVE_M that is higher than the track
    aspect: str | None  # which way the terrain faces, where it is steep


@dataclass
class Section:
    """A stretch of the track on or right below slopes of 30° and more."""

    from_km: float
    to_km: float
    steepest: int  # class, on or above the track
    on_track: bool  # False: the steepest slope is beside and above the track, not under it
    steepest_on_track: int  # class under the track (0: the track itself stays under 30°)
    aspect: str | None
    min_alt_m: int
    max_alt_m: int

    def text(self) -> str:
        where = "on the track" if self.on_track else "above the track"
        facing = f", facing {self.aspect}" if self.aspect else ""
        return (
            f"km {self.from_km:.1f}-{self.to_km:.1f}: {CLASS_LABELS[self.steepest]} {where}"
            f"{facing}, {self.min_alt_m}-{self.max_alt_m} m"
        )


GAP_M = 150  # a longer straight segment joins two pieces of a route: not part of the way


def resample(
    points: list[tuple[float, float]], step_m: float = STEP_M
) -> list[tuple[float, float]]:
    """LV95 points every `step_m` metres along the line, the last point included.

    Gaps between pieces (segments over GAP_M) are jumped, not sampled: the next sample
    is the first point after the gap.
    """
    out = [points[0]]
    carry = 0.0
    for (x0, y0), (x1, y1) in itertools.pairwise(points):
        length = math.hypot(x1 - x0, y1 - y0)
        if length > GAP_M:
            out.append((x1, y1))
            carry = 0.0
            continue
        position = step_m - carry
        while position <= length:
            t = position / length
            out.append((x0 + (x1 - x0) * t, y0 + (y1 - y0) * t))
            position += step_m
        carry = (carry + length) % step_m
    if out[-1] != points[-1]:
        out.append(points[-1])
    return out


def _shift_all(mask: np.ndarray, combine) -> np.ndarray:
    """`mask` combined with its 8 neighbours (combine: np.logical_and to erode, _or to dilate)."""
    padded = np.pad(mask, 1, constant_values=combine is np.logical_and)
    out = mask.copy()
    rows, cols = mask.shape
    for dr in (-1, 0, 1):
        for dc in (-1, 0, 1):
            if dr or dc:
                out = combine(out, padded[1 + dr : 1 + dr + rows, 1 + dc : 1 + dc + cols])
    return out


def open_slopes(classes: np.ndarray, size: int = OPENING) -> np.ndarray:
    """Keep only slopes at least ~2 x size + 1 pixels (about 30 m) wide in each class.

    The 10 m model marks stream banks, road cuts and thin rock bands as over 50°: they are
    real, but too small to make an avalanche. An opening (erode, then dilate) removes them
    and keeps the open slopes that matter.
    """
    out = np.zeros_like(classes)
    for k in range(1, 6):
        mask = classes >= k
        if not mask.any():
            break
        for _ in range(size):
            mask = _shift_all(mask, np.logical_and)
        for _ in range(size):
            mask = _shift_all(mask, np.logical_or)
        out[mask] = k
    return out


def aspect_of(dem: np.ndarray, row: int, col: int, radius: int = 2) -> str | None:
    """The compass direction a slope faces (downhill), from the elevation around a pixel."""
    r0, c0 = row - radius, col - radius
    if r0 < 0 or c0 < 0 or row + radius >= dem.shape[0] or col + radius >= dem.shape[1]:
        return None
    dz_east = dem[row, col + radius] - dem[row, col - radius]
    dz_south = dem[row + radius, col] - dem[row - radius, col]
    if not (np.isfinite(dz_east) and np.isfinite(dz_south)) or (dz_east == 0 and dz_south == 0):
        return None
    # Downhill points against the gradient: east when the ground falls to the east.
    angle = math.degrees(math.atan2(-dz_east, dz_south)) % 360  # 0 = north, clockwise
    return ASPECTS[round(angle / 45) % 8]


def analyse(track_lv95: list[tuple[float, float]], lv95_to_wgs84) -> list[Sample]:
    """Sample the track every STEP_M metres: height, steepness under it and above it, aspect."""
    points = resample(track_lv95)
    latlon = [lv95_to_wgs84(*p) for p in points]
    lats, lons = [p[0] for p in latlon], [p[1] for p in latlon]
    mpp = metres_per_pixel(lats[0], SLOPE_ZOOM)
    pad = int(ABOVE_M / mpp) + 2
    slope = Mosaic.load(lats, lons, SLOPE_ZOOM, _slope_tile, pad_px=pad)
    slope.grid = open_slopes(slope.grid)
    dem = Mosaic.load(lats, lons, TERRAIN_ZOOM, _terrain_tile, pad_px=4)
    above_r = round(ABOVE_M / mpp)
    scale = 2 ** (SLOPE_ZOOM - TERRAIN_ZOOM)
    # The pixels within ABOVE_M, and the same places on the coarser terrain grid.
    dr, dc = np.mgrid[-above_r : above_r + 1, -above_r : above_r + 1]
    inside = dr**2 + dc**2 <= above_r**2
    dr, dc = dr[inside], dc[inside]
    dem_dr, dem_dc = np.rint(dr / scale).astype(int), np.rint(dc / scale).astype(int)

    samples, km = [], 0.0
    for i, (lat, lon) in enumerate(latlon):
        if i:
            km += (
                math.hypot(points[i][0] - points[i - 1][0], points[i][1] - points[i - 1][1]) / 1000
            )
        row, col = slope.index(lat, lon)
        drow, dcol = dem.index(lat, lon)
        alt = float(dem.grid[drow, dcol])
        on = int(slope.grid[row, col])
        # Steep ground nearby counts only where it is higher than the track: it can slide
        # onto it. Ground below the track cannot.
        near = slope.grid[row + dr, col + dc]
        steep = near > 0
        above = 0
        if steep.any():
            heights = dem.grid[drow + dem_dr[steep], dcol + dem_dc[steep]]
            higher = heights > alt + 5
            if higher.any():
                above = int(near[steep][higher].max())
        steepest = max(on, above)
        aspect = aspect_of(dem.grid, drow, dcol) if steepest else None
        samples.append(Sample(round(km, 3), alt, lat, lon, on, above, aspect))
    return samples


HOLD_M = 60  # a class counts when the track meets it for this long in a row


def held_class(classes: list[int]) -> int:
    """The steepest class met over HOLD_M in a row: one 20 m sample of 45° next to a rock
    step is not a 45° slope."""
    need = max(1, round(HOLD_M / STEP_M))
    best = 0
    for k in range(1, 6):
        run = 0
        for c in classes:
            run = run + 1 if c >= k else 0
            if run >= need:
                best = k
                break
    return best


def sections(samples: list[Sample]) -> list[Section]:
    """Join consecutive steep samples into sections, classed by what they hold for 60 m."""
    found: list[Section] = []
    run: list[Sample] = []

    def close() -> None:
        on = held_class([s.on_track for s in run])
        above = held_class([s.above for s in run])
        if max(on, above):
            aspects = [s.aspect for s in run if s.aspect]
            alts = [s.alt for s in run if np.isfinite(s.alt)]
            found.append(
                Section(
                    from_km=run[0].km,
                    to_km=run[-1].km,
                    steepest=max(on, above),
                    on_track=on >= above,
                    steepest_on_track=on,
                    aspect=max(set(aspects), key=aspects.count) if aspects else None,
                    min_alt_m=round(min(alts)) if alts else 0,
                    max_alt_m=round(max(alts)) if alts else 0,
                )
            )
        run.clear()

    for s in samples:
        if max(s.on_track, s.above):
            run.append(s)
        else:
            close()
    close()
    return found
