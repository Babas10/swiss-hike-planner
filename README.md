# Swiss Hike Planner

Ask for a hike in plain language and get a concrete plan back:

> *"Saturday hike from Zürich, 3–4 hours, lake view, back by 18:00, no rain."*

The agent picks a trail, checks the train connections there and back, looks at the forecast,
and explains why it chose that route. If no trail meets every constraint, it says so.

Built on the [Claude API](https://docs.anthropic.com/) as a hands-on project in retrieval,
tool use and evaluation.

## How it works

```
question ──▶ Claude (agent loop)
               ├── search_trails     ──▶ trail index (RAG over DE/FR/IT descriptions)
               ├── get_connections   ──▶ transport.opendata.ch
               ├── get_forecast      ──▶ weather forecast
               └── check_daylight    ──▶ sunrise / sunset
             ◀── plan: trail, trains, weather, reasoning
```

| Part | What it does |
|---|---|
| `src/hike_planner/rag/` | Builds a text card per official route stage, embeds it, and searches the cards |
| `src/hike_planner/tools/` | Tools the agent can call: trail search, trains, weather, daylight |
| `evals/` | Test requests with constraints that are checked automatically |

## The route index

`hike-ingest` builds one record per stage of the official Swiss hiking network (~1000 stages):

1. **Track** of each stage from the *Hiking in Switzerland* layer on geo.admin.ch.
2. **Distance, climb and altitude** from swisstopo's terrain model along the track; walking time
   from [Tobler's hiking function](https://en.wikipedia.org/wiki/Tobler%27s_hiking_function),
   segment by segment.
3. **Places along the way** from swissNAMES3D: passes, inns and huts within ~200 m of the track,
   lakes, peaks and glaciers within ~2 km.
4. **Nearby Wikipedia articles** about notable places. All Swiss passes, peaks, lakes, glaciers,
   gorges, castles and huts with an article (~3000) come from Wikidata in about ten queries,
   are matched to each track locally by distance, and their intros are fetched in batches.
5. A **text card** combining all of the above, embedded with Voyage AI (`voyage-4`) and stored
   in Postgres with pgvector next to the numeric fields.

Search combines both: hard limits (walking time, climb, canton) are SQL filters, and the
remaining stages are ranked by similarity to the request ("lake view, not too steep").

```
# Via Alpina (Elm - Linthal)
Stage 1.04 of the Swiss hiking network (route 1), canton GL.
Distance 22.3 km, 1572 m up, 1885 m down, between 647 m and 2261 m altitude. Estimated walking time 7 h 22 min without breaks.

## Along the way
- Buildings (inns, huts, restaurants): Bergbeizli Älpli, Berghotel Bischofalp, Bergrestaurant Ämpächli, ...
- Passes: Richetlipass
- Lakes within about 2 km: Chüebodensee
...
## Nearby (Wikipedia)
- Richetlipass: Der Richetlipass (2261 m ü. M.) ist ein hoher Gebirgspass der Glarner Alpen ...
```

## Evaluation

Each case in `evals/cases/` is a request with constraints that can be verified without a human,
for example *back by 18:00* (checked against the real timetable), *duration ≤ 4 h* and *no rain
forecast in the region*. Each run records:

- how many requests meet every constraint
- how often the agent invents a trail or a train connection
- latency and cost per request

## Roadmap

- [x] Trail data ingestion
- [x] Semantic search over the index
- [x] Train connection tool
- [x] Weather and daylight tools
- [x] Agent loop
- [ ] Evaluation suite and results table
- [ ] Optional: expose the tools as an MCP server

## Data sources

- Route stages, terrain model, place names, cantons: © swisstopo / FEDRO, via
  [geo.admin.ch](https://www.geo.admin.ch) (Swiss open government data)
- Article extracts: [Wikipedia](https://www.wikipedia.org), CC BY-SA 4.0
- Train connections: [transport.opendata.ch](https://transport.opendata.ch)
- Weather, snow and daylight: [Open-Meteo](https://open-meteo.com), CC BY 4.0

Downloaded data stays local (`data/` is git-ignored) and each source's terms of use apply to it.
Route descriptions from SwitzerlandMobility are copyrighted and are not used.

## Setup

Needs Python 3.12+, Podman or Docker, and API keys for Anthropic and
[Voyage AI](https://www.voyageai.com).

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env               # add ANTHROPIC_API_KEY and VOYAGE_API_KEY
podman compose up -d               # Postgres + pgvector (or: docker compose up -d)

hike-ingest --limit 20             # a quick sample; drop --limit for all stages
hike-search "lake view, easy walk" --max-hours 4
hike-plan --trace "Saturday hike from Zürich, 3-4 hours, lake view, back by 18:00"
```

## License

MIT
