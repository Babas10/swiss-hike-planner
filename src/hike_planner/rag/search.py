"""Semantic route search: Voyage query embedding + pgvector, with hard filters in SQL.

hike-search "lake view, easy, near Zurich" --max-hours 4
"""

from __future__ import annotations

import argparse
import sys

from hike_planner.rag import embed, store


def search_routes(query: str, filters: store.Filters | None = None, limit: int = 5) -> list[dict]:
    vector = embed.embed_query(query)
    with store.connect() as conn:
        return store.search(conn, vector, filters or store.Filters(), limit)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("query")
    parser.add_argument("--max-hours", type=float)
    parser.add_argument("--max-ascent", type=int)
    parser.add_argument("--canton", nargs="+")
    parser.add_argument("-n", "--limit", type=int, default=5)
    args = parser.parse_args(argv)

    filters = store.Filters(
        max_hiking_time_min=round(args.max_hours * 60) if args.max_hours else None,
        max_ascent_m=args.max_ascent,
        cantons=args.canton,
    )
    for row in search_routes(args.query, filters, args.limit):
        hours, minutes = divmod(row["hiking_time_min"], 60)
        print(
            f"{row['similarity']:.3f}  {row['id']:>6}  {row['title']}  "
            f"[{row['canton']}, {row['distance_km']} km, +{row['ascent_m']} m, {hours}h{minutes:02d}]"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
