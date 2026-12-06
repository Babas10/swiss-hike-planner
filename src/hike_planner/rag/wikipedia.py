"""Short Wikipedia intros for the places picked from Wikidata (CC BY-SA 4.0).

Fetched in batches of 20 titles per request, so the whole country needs only
a few hundred requests in total.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from hike_planner.http import cached_json

BATCH = 20  # the extracts API returns intros for at most 20 pages per request

# Language edition with the best local coverage, by canton.
FRENCH = {"GE", "VD", "NE", "JU"}
ITALIAN = {"TI"}


@dataclass
class Article:
    title: str
    extract: str
    url: str


def language_for(canton: str | None) -> str:
    if canton in FRENCH:
        return "fr"
    if canton in ITALIAN:
        return "it"
    return "de"


def fetch_extracts(lang: str, titles: Iterable[str]) -> dict[str, Article]:
    """Intro (first 3 sentences) of each article, keyed by the title we asked for."""
    wanted = sorted(set(titles))
    articles: dict[str, Article] = {}
    for start in range(0, len(wanted), BATCH):
        batch = wanted[start : start + BATCH]
        query = cached_json(
            f"wikipedia-extracts-{lang}",
            "GET",
            f"https://{lang}.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "titles": "|".join(batch),
                "prop": "extracts|info",
                "inprop": "url",
                "exintro": 1,
                "explaintext": 1,
                "exsentences": 3,
                "exlimit": "max",
                "redirects": 1,
                "format": "json",
            },
            pause_s=0.5,
        ).get("query", {})
        # Map the titles we asked for to the final page titles after normalisation/redirects.
        renamed = {r["from"]: r["to"] for r in query.get("normalized", [])}
        renamed |= {r["from"]: r["to"] for r in query.get("redirects", [])}
        by_title = {page.get("title"): page for page in query.get("pages", {}).values()}
        for title in batch:
            final = renamed.get(renamed.get(title, title), renamed.get(title, title))
            page = by_title.get(final, {})
            extract = (page.get("extract") or "").strip()
            if extract:
                articles[title] = Article(page["title"], extract, page["fullurl"])
    return articles
