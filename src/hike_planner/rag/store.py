"""Postgres + pgvector storage for route records and their embeddings."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import psycopg
from pgvector.psycopg import register_vector
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from hike_planner.config import DATABASE_URL, ROOT, STATEMENT_TIMEOUT_MS

SCHEMA = ROOT / "sql" / "schema.sql"

COLUMNS = [
    "id",
    "route_number",
    "title",
    "canton",
    "distance_km",
    "ascent_m",
    "descent_m",
    "min_alt_m",
    "max_alt_m",
    "hiking_time_min",
    "start_lat",
    "start_lon",
    "end_lat",
    "end_lon",
    "places",
    "card",
    "source_url",
    "generated",
    "profile",
]


def connect() -> psycopg.Connection:
    options = (
        {"options": f"-c statement_timeout={STATEMENT_TIMEOUT_MS}"} if STATEMENT_TIMEOUT_MS else {}
    )
    conn = psycopg.connect(DATABASE_URL, row_factory=dict_row, **options)
    conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
    register_vector(conn)
    return conn


def init_schema(conn: psycopg.Connection, schema: Path = SCHEMA) -> None:
    conn.execute(schema.read_text())
    conn.commit()


def upsert_routes(conn: psycopg.Connection, rows: Iterable[dict]) -> int:
    placeholders = ", ".join(f"%({c})s" for c in COLUMNS)
    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in COLUMNS if c != "id")
    sql = (
        f"INSERT INTO routes ({', '.join(COLUMNS)}) VALUES ({placeholders}) "
        f"ON CONFLICT (id) DO UPDATE SET {updates}, "
        # The card changed, so its old embedding no longer matches it.
        "embedding = CASE WHEN routes.card = EXCLUDED.card THEN routes.embedding END"
    )
    count = 0
    with conn.cursor() as cur:
        for row in rows:
            profile = row.get("profile")
            cur.execute(
                sql,
                {
                    **row,
                    "places": Jsonb(row["places"]),
                    "generated": row.get("generated", False),
                    "profile": Jsonb(profile) if profile is not None else None,
                },
            )
            count += 1
    conn.commit()
    return count


def routes_missing_embeddings(conn: psycopg.Connection) -> list[dict]:
    return conn.execute(
        "SELECT id, card FROM routes WHERE embedding IS NULL ORDER BY id"
    ).fetchall()


def save_embeddings(conn: psycopg.Connection, items: list[tuple[str, list[float]]]) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            "UPDATE routes SET embedding = %s WHERE id = %s",
            [(np.array(vector, dtype=np.float32), route_id) for route_id, vector in items],
        )
    conn.commit()


@dataclass
class Filters:
    """Hard constraints applied in SQL before ranking by similarity."""

    max_hiking_time_min: int | None = None
    min_hiking_time_min: int | None = None
    max_ascent_m: int | None = None
    min_ascent_m: int | None = None
    max_altitude_m: int | None = None
    min_altitude_m: int | None = None  # the highest point reaches at least this
    cantons: list[str] | None = None
    official_only: bool = False
    max_trail_rank: int | None = None  # 0 yellow only, 1 up to red-white, 2 any
    round_trip: bool | None = None  # True: ends within 1 km of its start; False: one way
    start_near: tuple[float, float] | None = None  # (lat, lon): starts within near_km
    end_near: list[tuple[float, float]] | None = None  # ends within near_km of any of these
    near_km: float = 5


def search(
    conn: psycopg.Connection, query_vector: list[float], filters: Filters, limit: int = 5
) -> list[dict]:
    where = ["embedding IS NOT NULL"]
    params: dict = {"q": np.array(query_vector, dtype=np.float32), "limit": limit}
    if filters.max_hiking_time_min is not None:
        where.append("hiking_time_min <= %(max_time)s")
        params["max_time"] = filters.max_hiking_time_min
    if filters.min_hiking_time_min is not None:
        where.append("hiking_time_min >= %(min_time)s")
        params["min_time"] = filters.min_hiking_time_min
    if filters.max_ascent_m is not None:
        where.append("ascent_m <= %(max_ascent)s")
        params["max_ascent"] = filters.max_ascent_m
    if filters.official_only:
        where.append("NOT generated")
    if filters.min_ascent_m is not None:
        where.append("ascent_m >= %(min_ascent)s")
        params["min_ascent"] = filters.min_ascent_m
    if filters.max_altitude_m is not None:
        where.append("max_alt_m <= %(max_alt)s")
        params["max_alt"] = filters.max_altitude_m
    if filters.min_altitude_m is not None:
        where.append("max_alt_m >= %(min_alt)s")
        params["min_alt"] = filters.min_altitude_m
    if filters.cantons:
        where.append("canton = ANY(%(cantons)s)")
        params["cantons"] = [c.upper() for c in filters.cantons]
    if filters.max_trail_rank is not None:
        where.append("max_trail_rank <= %(max_rank)s")
        params["max_rank"] = filters.max_trail_rank
    if filters.round_trip is not None:
        loop = _within("start_lat", "start_lon", "end_lat", "end_lon", 1)
        where.append(loop if filters.round_trip else f"NOT ({loop})")
    if filters.start_near:
        lat, lon = filters.start_near
        where.append(_within("start_lat", "start_lon", lat, lon, filters.near_km))
    if filters.end_near:
        ends = [
            _within("end_lat", "end_lon", lat, lon, filters.near_km)
            for lat, lon in filters.end_near
        ]
        where.append("(" + " OR ".join(ends) + ")")

    sql = (
        "SELECT id, title, canton, distance_km, ascent_m, descent_m, max_alt_m, hiking_time_min, "
        "start_lat, start_lon, end_lat, end_lon, card, source_url, generated, trails, "
        "1 - (embedding <=> %(q)s) AS similarity "
        f"FROM routes WHERE {' AND '.join(where)} "
        "ORDER BY embedding <=> %(q)s LIMIT %(limit)s"
    )
    return conn.execute(sql, params).fetchall()


def _within(lat_a, lon_a, lat_b, lon_b, km: float) -> str:
    """SQL: two points less than `km` apart (equirectangular, fine over a few km).

    Arguments are column names or numbers, never user text.
    """
    for value in (lat_b, lon_b):
        if not isinstance(value, (str, int, float)) or (
            isinstance(value, str) and not value.isidentifier()
        ):
            raise ValueError(value)
    return (
        f"(({lat_a} - {lat_b}) * 111.2) ^ 2 "
        f"+ (({lon_a} - {lon_b}) * 111.2 * cos(radians({lat_a}))) ^ 2 <= {float(km) ** 2}"
    )


def get_route(conn: psycopg.Connection, route_id: str) -> dict | None:
    """An official stage, a custom route built on the trail network (id 'custom-...'), or
    a ski tour (id 'ski-...', in the same shape, see ski_as_route)."""
    if route_id.startswith(SKI_PREFIX):
        return get_ski_tour(conn, route_id)
    if route_id.startswith(CUSTOM_PREFIX):
        row = conn.execute("SELECT route FROM custom_routes WHERE id = %s", (route_id,)).fetchone()
        return row["route"] if row else None
    return conn.execute(
        "SELECT id, title, canton, distance_km, ascent_m, descent_m, max_alt_m, hiking_time_min, "
        "start_lat, start_lon, end_lat, end_lon, card, source_url, generated, trails "
        "FROM routes WHERE id = %s",
        (route_id,),
    ).fetchone()


CUSTOM_PREFIX = "custom-"


def save_custom_route(conn: psycopg.Connection, route: dict, profile: list) -> None:
    """Keep a computed route so the page can show it like an official stage."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS custom_routes ("
        "id TEXT PRIMARY KEY, route JSONB NOT NULL, profile JSONB NOT NULL, "
        "created_at TIMESTAMPTZ NOT NULL DEFAULT now())"
    )
    conn.execute(
        "INSERT INTO custom_routes (id, route, profile) VALUES (%s, %s, %s) "
        "ON CONFLICT (id) DO UPDATE SET route = EXCLUDED.route, profile = EXCLUDED.profile",
        (route["id"], Jsonb(route), Jsonb(profile)),
    )
    conn.commit()


def get_stored_profile(conn: psycopg.Connection, route_id: str) -> list | None:
    """The profile of a custom or generated route or a ski tour; None for official stages."""
    table = (
        "custom_routes"
        if route_id.startswith(CUSTOM_PREFIX)
        else "ski_tours"
        if route_id.startswith(SKI_PREFIX)
        else "routes"
    )
    row = conn.execute(f"SELECT profile FROM {table} WHERE id = %s", (route_id,)).fetchone()
    return row["profile"] if row else None


# ---------------------------------------------------------------- ski tours

SKI_PREFIX = "ski-"
SKI_COLUMNS = [
    "id", "title", "summit", "grade", "grade_rank", "canton", "region", "distance_km",
    "ascent_m", "ascent_min", "start_alt_m", "max_alt_m", "start_lat", "start_lon", "top_lat",
    "top_lon", "steep_m", "max_class", "max_class_on_track", "sections", "wildlife", "profile",
    "card", "source_url", "end_lat", "end_lon", "end_alt_m", "descent_m", "descent",
]  # fmt: skip
SKI_JSON = {"sections", "wildlife", "profile", "descent"}
SKI_DESCENT_MIN_PER_1000M = 60  # skiing down: about an hour per 1000 m for a touring party


def upsert_ski_tours(conn: psycopg.Connection, rows: Iterable[dict]) -> int:
    placeholders = ", ".join(f"%({c})s" for c in SKI_COLUMNS)
    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in SKI_COLUMNS if c != "id")
    sql = (
        f"INSERT INTO ski_tours ({', '.join(SKI_COLUMNS)}) VALUES ({placeholders}) "
        f"ON CONFLICT (id) DO UPDATE SET {updates}, "
        "embedding = CASE WHEN ski_tours.card = EXCLUDED.card THEN ski_tours.embedding END"
    )
    count = 0
    with conn.cursor() as cur:
        for row in rows:
            cur.execute(sql, {k: Jsonb(v) if k in SKI_JSON else v for k, v in row.items()})
            count += 1
    conn.commit()
    return count


def delete_ski_tours_except(conn: psycopg.Connection, keep: set[str]) -> int:
    """Drop tours no longer built (e.g. a descent line now part of a traverse)."""
    deleted = conn.execute("DELETE FROM ski_tours WHERE NOT (id = ANY(%s))", (list(keep),)).rowcount
    conn.commit()
    return deleted


def ski_tours_missing_embeddings(conn: psycopg.Connection) -> list[dict]:
    return conn.execute(
        "SELECT id, card FROM ski_tours WHERE embedding IS NULL ORDER BY id"
    ).fetchall()


def save_ski_embeddings(conn: psycopg.Connection, items: list[tuple[str, list[float]]]) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            "UPDATE ski_tours SET embedding = %s WHERE id = %s",
            [(np.array(vector, dtype=np.float32), tour_id) for tour_id, vector in items],
        )
    conn.commit()


@dataclass
class SkiFilters:
    """Hard limits for the ski tour search."""

    max_grade_rank: float | None = None
    max_ascent_m: int | None = None
    min_ascent_m: int | None = None
    max_class_on_track: int | None = None  # 0: stay under 30° all the way up
    cantons: list[str] | None = None
    start_near: tuple[float, float] | None = None
    near_km: float = 10


_SKI_FIELDS = (
    "id, title, summit, grade, grade_rank, canton, region, distance_km, ascent_m, ascent_min, "
    "start_alt_m, max_alt_m, start_lat, start_lon, top_lat, top_lon, steep_m, max_class, "
    "max_class_on_track, sections, wildlife, card, source_url, end_lat, end_lon, end_alt_m, "
    "descent_m, descent"
)


def search_ski_tours(
    conn: psycopg.Connection, query_vector: list[float], filters: SkiFilters, limit: int = 5
) -> list[dict]:
    where = ["embedding IS NOT NULL"]
    params: dict = {"q": np.array(query_vector, dtype=np.float32), "limit": limit}
    if filters.max_grade_rank is not None:
        where.append("grade_rank <= %(max_grade)s")
        params["max_grade"] = filters.max_grade_rank
    if filters.max_ascent_m is not None:
        where.append("ascent_m <= %(max_ascent)s")
        params["max_ascent"] = filters.max_ascent_m
    if filters.min_ascent_m is not None:
        where.append("ascent_m >= %(min_ascent)s")
        params["min_ascent"] = filters.min_ascent_m
    if filters.max_class_on_track is not None:
        where.append("max_class_on_track <= %(max_class)s")
        params["max_class"] = filters.max_class_on_track
    if filters.cantons:
        where.append("canton = ANY(%(cantons)s)")
        params["cantons"] = [c.upper() for c in filters.cantons]
    if filters.start_near:
        lat, lon = filters.start_near
        where.append(_within("start_lat", "start_lon", lat, lon, filters.near_km))
    rows = conn.execute(
        f"SELECT {_SKI_FIELDS}, 1 - (embedding <=> %(q)s) AS similarity FROM ski_tours "
        f"WHERE {' AND '.join(where)} ORDER BY embedding <=> %(q)s LIMIT %(limit)s",
        params,
    ).fetchall()
    return [ski_as_route(r) for r in rows]


def get_ski_tour(conn: psycopg.Connection, tour_id: str) -> dict | None:
    row = conn.execute(f"SELECT {_SKI_FIELDS} FROM ski_tours WHERE id = %s", (tour_id,)).fetchone()
    return ski_as_route(row) if row else None


def ski_as_route(row: dict) -> dict:
    """A ski tour in the shape of a route record, so cards, pages and trips handle both.

    Most go down the way they came up and end where they start; a traverse ends at the
    bottom of its descent line. Its time is the way up plus about an hour per 1000 m down.
    """
    descent_m = row.get("descent_m") or row["ascent_m"]
    down = round(descent_m / 1000 * SKI_DESCENT_MIN_PER_1000M)
    return {
        **row,
        "kind": "ski",
        "descent": row.get("descent") or {"kind": "same_way"},
        "descent_m": descent_m,
        "hiking_time_min": row["ascent_min"] + down,
        "end_lat": row.get("end_lat") or row["start_lat"],
        "end_lon": row.get("end_lon") or row["start_lon"],
        "generated": False,
        "trails": None,
    }
