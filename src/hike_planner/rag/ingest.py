"""Build the route index: open data -> route cards (+ Wikidata/Wikipedia) -> Postgres -> Voyage.

hike-ingest --limit 10      # a quick sample
hike-ingest                 # all ~1000 stages (cached, so re-runs are fast)
hike-ingest --no-embed      # stop before calling Voyage
"""

from __future__ import annotations

import argparse
import json
import logging
import sys

import httpx

from hike_planner.config import DATA_DIR
from hike_planner.rag import cards, embed, geoadmin, store, wikidata

log = logging.getLogger("hike_planner.ingest")


def build_cards(limit: int | None, only: list[str] | None) -> list[cards.Route]:
    stages = list(geoadmin.list_stages())
    if only:
        stages = [s for s in stages if s.id in only]
    if limit:
        stages = stages[:limit]

    routes: list[cards.Route] = []
    failed: list[geoadmin.Stage] = []
    for attempt in ("first pass", "retry"):
        todo, failed = (stages, []) if attempt == "first pass" else (failed, [])
        if not todo:
            break
        if attempt == "retry":
            log.info("retrying %d skipped stages", len(todo))
        for i, stage in enumerate(todo, 1):
            try:
                routes.append(cards.build_route(stage))
                log.info("[%d/%d] %s %s", i, len(todo), stage.id, stage.title)
            except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
                failed.append(stage)
                log.warning("[%d/%d] skipped %s: %s", i, len(todo), stage.id, exc)
    if failed:
        log.warning("gave up on %d stages: %s", len(failed), " ".join(s.id for s in failed))
    return routes


def write_jsonl(routes: list[cards.Route]) -> None:
    """Keep a plain-text copy of the cards for inspection."""
    path = DATA_DIR / "index" / "routes.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for route in routes:
            f.write(json.dumps(route.to_row(), ensure_ascii=False) + "\n")
    log.info("wrote %s", path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--limit", type=int, help="only process the first N stages")
    parser.add_argument("--only", nargs="+", metavar="ID", help="only these stage ids, e.g. 1.04")
    parser.add_argument("--no-db", action="store_true", help="build cards only, skip Postgres")
    parser.add_argument("--no-embed", action="store_true", help="skip the Voyage embedding step")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per request is too noisy

    routes = build_cards(args.limit, args.only)
    places = wikidata.download_places()
    log.info("loaded %d notable places from Wikidata", len(places))
    cards.attach_articles(routes, wikidata.PlaceIndex(places))
    write_jsonl(routes)
    if args.no_db:
        return 0

    with store.connect() as conn:
        store.init_schema(conn)
        log.info("upserted %d routes", store.upsert_routes(conn, (r.to_row() for r in routes)))
        if args.no_embed:
            return 0
        pending = store.routes_missing_embeddings(conn)
        if pending:
            vectors = embed.embed_documents([row["card"] for row in pending])
            store.save_embeddings(conn, [(row["id"], v) for row, v in zip(pending, vectors)])
        log.info("embedded %d routes", len(pending))
    return 0


if __name__ == "__main__":
    sys.exit(main())
