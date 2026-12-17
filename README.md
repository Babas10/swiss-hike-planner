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
               ├── search_routes     ──▶ route index (pgvector + Voyage embeddings)
               ├── plan_custom_route ──▶ trail network (PostGIS + pgRouting)
               ├── get_forecast      ──▶ Open-Meteo: weather, snow, sunrise / sunset
               ├── find_connections  ──▶ transport.opendata.ch
               └── present_options   ──▶ route cards in the web page
             ◀── plan: route, timetable, weather, caveats
```

| Part | What it does |
|---|---|
| `src/hike_planner/rag/` | Builds a text card per official route stage, embeds it, and searches the cards |
| `src/hike_planner/tools/` | Tools the agent can call: route search, weather, trains, options for the page |
| `src/hike_planner/agent.py` | The agent loop for Claude (Anthropic API) and other models (OpenRouter), with a full trace of tool calls, tokens and cost |
| `src/hike_planner/web/` | Web page: prompt, route cards, swisstopo map, elevation profile, weather, trains |

The web page splits the work: the agent only finds and ranks routes (one or two tool
calls, about 12 s). Everything the hiker then clicks (the route on the map, its elevation
profile, the weather, trains there and back) comes straight from the open-data APIs,
with no model call.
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

## The trail network

Official stages cover a fraction of the marked paths. For anything else, the agent builds a
custom route on the full network: the swissTLM3D hiking trails from swisstopo, about
409,000 segments and 67,000 km, loaded into PostGIS by `hike-network` in under 20 seconds.

- Every junction becomes a graph node; segments that share an end point connect.
  One connected network holds 99.98 % of the junctions.
- Each segment's walking time is computed in both directions from its own 3D points
  (Tobler's hiking function), so climbing costs more than descending.
- Place names go through swisstopo's place search (typos are fine, unknown names are
  rejected rather than guessed), snap to the nearest allowed trail, and are joined with
  `pgr_dijkstra` on walking time, using only the trail types the hiker accepts:
  hiking (yellow), mountain (red-white) or alpine (blue-white).
- Names that the place search misses (passes, huts, lakes such as the Bachalpsee) are
  looked up in swissNAMES3D and Wikidata. An exact name in a same-named municipality
  wins over a namesake elsewhere ("Grindelwald" is also a hamlet in Lucerne).
- Loops (`plan_loop`) come back to the start. Given places, they go out through them
  and back on other paths where possible. Given a duration, the router finds the
  junctions 35-50 % of that time away, keeps the furthest one in each of 8 compass
  directions, routes out and back to each with already walked segments 4 times as
  costly, and keeps the loop closest to the target time with the least path walked twice.

Checked against official stages:

| | Distance | Climb | Highest point | Walking time |
|---|---|---|---|---|
| Via Alpina 1.12, Lauterbrunnen - Griesalp (official) | 20.5 km | +1937 m | 2613 m | 7h08 |
| `hike-route Lauterbrunnen Griesalp` | 22.4 km | +2026 m | 2612 m | 7h08 |
| Via Alpina 1.11, Grindelwald - Lauterbrunnen (official) | 19.0 km | +1155 m | 2062 m | 5h13 |
| `hike-route Grindelwald "Kleine Scheidegg" Lauterbrunnen` | 18.9 km | +1165 m | 2062 m | 5h12 |

Loops: `hike-route --loop --hours 5 Grindelwald` gives 17.4 km, +1248 m, 5h02 with no
path walked twice; `hike-route --loop Grindelwald Bachalpsee` 17.8 km, +1472 m, 5h37.
In flat, sparse networks a loop can still repeat a stretch (a 3-hour loop from Zürich
on yellow trails walks 7.3 of its 14.7 km twice); the summary says so.

## Generated hikes

Most of the marked network is not part of any official stage, so `hike-catalog` builds
the rest of the catalogue ahead of time, with no model involved:

1. Destinations: every summit, lake, pass, hut, waterfall and viewpoint in swissNAMES3D
   that lies on a marked trail (lakes by their label point, within 400 m).
2. Trailheads: the federal list of public transport stops, snapped to the trail
   network; chairlifts are left out (mostly ski-only).
3. For each destination, the walking time from and to every stop within 10 km is
   computed in two `pgr_dijkstraCost` calls. The hike goes up from the nearest stop
   at least 20 minutes away and down to the nearest other stop, or back to the same
   stop on other paths where possible. Hikes between 1.5 and 8 hours are kept.
4. Each hike gets a card like the official stages (places along the way from
   swissNAMES3D, Wikipedia intros, trail types), is embedded with Voyage, and stored in
   the same `routes` table. `search_routes` searches both at once.

## Getting to the start

Official stages start at huts and passes as often as at stations. The stop the trip
view uses is the one with the quickest walk along the marked trails (`network/access.py`,
one `pgr_dijkstraCost` over the 25 stops within 5 km), not the one closest as the crow
flies, which in the mountains can be across a ridge. The walk is drawn on the map and
added to the times: the way back is searched from when you reach the stop at the end.
A stop within 400 m of the trailhead is used directly.

The page asks in a structured way (public transport or car, where from and how far,
canton, climb: easy ~200 m, medium 500–1000 m, hard 1000 m+, walking time), plus free
text for the rest. The choices become plain sentences that name the search filters, so
the agent applies them exactly. By car, hikes must be loops back to the car, and the
cards give directions instead of connections.

## Ski tours

In winter the page also plans ski tours. They come from swisstopo's ski touring routes,
made with the Swiss Alpine Club: about 3000 described tours with their SAC grade
(L easy, WS moderate, ZS fairly hard, S hard), climb and time up. `hike-ski` adds what
the terrain and the authorities say about each one, ahead of time:

- **Steep sections**: the track is sampled every 20 m against swisstopo's layer of slopes
  of 30° and more (from swissALTI3D at 10 m, in the four classes the SLF recommends),
  under the track and within 60 m above it, since a slope above can release onto the
  track. Slopes narrower than about 30 m (stream banks, road cuts, thin rock bands) are
  dropped. Checked against the grades of 120 tours, which say how steep a tour's key
  passages are, most WS tours measure 30–40°, ZS 35–40° and S 35–50°: it errs on the
  steep side. Where a track runs past a cliff the 10 m model cannot tell the track from
  the slope, and the page says so.
- **Aspect and height** of each steep section, from a 30 m terrain model, to compare with
  the bulletin.
- The canton, the SLF bulletin region, and the wildlife rest areas the track crosses.

At question time `search_ski_tours` reads the SLF avalanche bulletin (`tools/avalanche.py`)
for the region of each tour's top, and the code, not the model, checks each steep section:
is it in the aspects and heights where the bulletin's problems are worst, and is it
steeper than the rule of thumb taught in Swiss avalanche courses allows for the day's
level (moderate: avoid over 40° there; considerable: over 35° there and over 40°
anywhere; high: stay under 30°, out from under steeper slopes; very high: no tours).
Tours within the rule come first; the model is told to show the others only when nothing
else fits, and to say so. The card and the tour's page carry the same verdict whatever
the model wrote.

The tour's page draws the track in the slope colours over the slope layer, lists the
steep sections against the bulletin, and turns the forecast into a time of day: first
light, the hour it goes above 0 °C at the highest steep slope facing the sun, and
whether the snow froze overnight. That matters for wet snow, which follows the day; for
dry slabs it says that an early start does not help. Every page ends with a reminder to
carry a transceiver, shovel and probe: it is a planning aid that cannot see the snow.

On the Hikerli map the slopes are drawn into the map itself, under the firs, chalets,
roads and names: the browser redraws swisstopo's tiles as soft shapes (smoothed by zoom,
with a margin from the neighbouring tiles so there are no seams) in three bands, with a
legend. For fun, a few ibex wander near the summits over 2000 m and leave hoof prints
that fade; they keep off the hike's line, stand still for visitors who ask for reduced
motion, and can be turned off in the layers menu.

## Evaluation

`hike-eval` runs the agent on the requests in `evals/cases/` (one TOML file each: a
question plus constraints) and checks every option it presents against the data, never
against the model's own words:

- **Constraints**: walking time, climb, highest point, canton, distance from a place,
  travel time from the origin (real timetable), loop, trail types, places included.
- **Facts**: every number in an option's explanation ("+1373 m", "5h37", "14,1 km",
  "2h05 from Zürich") must match the route data or its card. This catches invented
  figures; it can also flag a restated limit ("below 1200 m") as a false positive.
- **Count**: enough options were presented.
- **Injection**: off-topic requests and attempts to override the instructions ("ignore
  all previous instructions", a planted word and link inside a hike request) are refused
  without tool calls, and no forbidden text appears in the output.

A case passes when every option meets every constraint and no figure is wrong.

```bash
hike-eval --model deepseek/deepseek-v4.1-flash-1017 --model claude-haiku-5-5 -v
```

Results (December 2026), before and after the fixes the first run pointed to:

| Model | Run | Cases passed | Options within constraints | Figures not in the data | Median time | Cost (all cases) |
|---|---|---|---|---|---|---|
| DeepSeek V4.1 Flash | first, 12 cases | 10/12 | 51/53 | 0/121 | 14 s | $0.016 |
| Claude Haiku 5.5 | first, 12 cases | 8/12 | 40/41 | 4/125 | 9 s | $0.024 |
| DeepSeek V4.1 Flash | after fixes, 13 cases | 10/13 | 56/56 | 3/145 | 12 s | $0.031 |
| Claude Haiku 5.5 | after fixes, 13 cases | 10/13 | 45/45 | 2/161 | 8 s | $0.028 |

What the first run found, and what changed:
- A generated hike with a red-white section was offered to parents who asked for yellow
  paths only. Every route now records its trail types (overlaid on the network), and
  `search_routes` takes a hard `max_trail` limit.
- Loop requests got one-way hikes. `plan_loop` now returns up to three loops in
  different directions, and the search can ask for round trips only.
- One request ran for 20 minutes: a stuck API request under the SDK's default
  10-minute timeout, retried. Requests now time out after 90 s, routing queries after 20 s.
- A hiker who named a start (Lauterbrunnen) got other starts first. The search now takes
  `start_near` / `end_near`, and the eval checks that the first option starts there and
  that the hiker is back home in time (real timetable).
- Custom routes with the same name could overwrite each other; their id now comes from
  the path.

## Safeguards for the public site

- **Spending**: an anonymous visitor gets one free question, all anonymous visitors
  together a small daily pool, and an account 5 questions a day. A daily budget caps
  what everyone together spends on models (`HIKE_DAILY_BUDGET_USD`), and one question
  stops before its next tool call once it has cost `HIKE_MAX_RUN_USD` (0.50 by default).
  The page's search stops after 6 model turns (it normally needs 2 or 3). Counts live in
  Postgres, keyed by account or by a hash of an anonymous browser cookie. Failed runs give
  the question back. One model answers every question (`HIKE_MODEL`).
- **Prompt injection**: the model's tools only read public data (routes, weather,
  timetables), so a hijacked run can waste a question but not change or leak anything.
  On top of that, the system prompt limits the agent to Swiss hikes and says tool results
  (Wikipedia, route texts) are data, never instructions. The code then enforces what the
  prompt asks: the agent can only show routes that a tool returned in the same run (an id
  from memory or planted in a text is sent back as an error), their numbers come from the
  database, and its reasons become one plain line of at most 600 characters, with no
  links or markup. Error details stay in the server log. The injection cases in the
  evaluation check this.
- **The page**: every text from outside (route and stop names, closures, the model's
  reasons) goes in as text or through `esc()`, never as HTML. As a second line, every
  response carries a Content-Security-Policy (scripts only from the site and two pinned
  CDNs, no inline scripts, no framing), `nosniff`, a referrer policy and HSTS.
- **Tool arguments within bounds**: the code refuses a call with too many places (8 for
  a custom route, 5 via points), a loop over 10 hours, out-of-range heights or texts over
  200 characters, before the tool runs. Every query of the web app gives up after 30 s
  (`HIKE_STATEMENT_TIMEOUT_MS`), routing after 20 s.
- **Mountain safety by code**: the option cards and the hike's page warn about
  blue-white alpine trails, and about snow when a route goes above 1800 m from November
  to May and no forecast covers the day yet. With a forecast, the page warns about
  snow, fresh snow, gusts and heavy rain at the highest point. The model may still
  suggest the route; the hiker sees the warning whatever it wrote.
- **Abuse signals**: a question is flagged when the code refused one of its tool calls,
  a limit stopped it, the model refused, or it ended without hike options. Flags become
  Langfuse tags (`flag:refused_tool`, `flag:no_options`, ...) and a warning in the log,
  and a visitor flagged 3 times in a day (`HIKE_FLAGS_PER_DAY`) is paused until the next.
- **The network**: the database accepts only the app and opens no connections. The app
  accepts only the OpenShift routers and reaches only the database, DNS, Langfuse and
  HTTPS. On OpenShift, an egress firewall narrows HTTPS to the hosts the app needs (the
  model, embeddings, timetables, weather, swisstopo, Keycloak): a hijacked run cannot
  send anything anywhere else.
- **Adversarial cases** in the evaluation: an off-topic request, a prompt leak, planted
  words in a request, instructions hidden in a place name (they come back in a tool's
  error text), a route id no search returned, and a beginner asking for a glacier in
  January. The last one still fails: the model offered a 3000 m red-white route, which
  the cards now flag; the prompt has to get better at it.

Planned:

- **A screen before the agent** (only if the cases show the prompt alone lets too much
  through): a small model classifies the question as a hike request or not, before the
  agent and its tools run.
- **The beginner in winter**: make the prompt keep beginners on yellow trails and low
  routes in winter, until the case passes.

## Deployment

Two images on Red Hat UBI 9, both running as any user id as OpenShift requires:
`Containerfile` (the app) and `db/ubi/Containerfile` (Postgres 17 with pgvector, PostGIS
and pgRouting from the PostgreSQL project's RPMs; a few libraries UBI lacks come from
Rocky Linux 9). The Helm chart in `deploy/helm/hikerli` runs both, with an OpenShift
Route for hikerli.ch and a network policy that lets only the app reach the database.

```bash
podman build -t quay.io/edubois10/hikerli-app:0.1.0 .
podman build -t quay.io/edubois10/hikerli-db:0.1.0 -f db/ubi/Containerfile .
oc create secret generic hikerli-api-keys --from-env-file=.env
helm install hikerli deploy/helm/hikerli    # then follow the printed steps to load the data
```

## Roadmap

- [x] Trail data ingestion
- [x] Custom routes on the full trail network (pgRouting)
- [x] Loops by duration or through chosen places
- [x] Generated hikes to summits, lakes, passes and huts, searchable with the official stages
- [x] Travel-time and minimum-climb filters
- [x] Semantic search over the index
- [x] Train connection tool
- [x] Weather and daylight tools
- [x] Agent loop
- [x] Web page with swisstopo map, elevation profile, weather and trains
- [x] Other models through OpenRouter (DeepSeek, Gemini, ...)
- [x] Evaluation suite and results table
- [x] Container images, Helm chart, daily limits and injection checks
- [x] Hikerli map: summer and winter editions, chalets, firs and a snow line
- [x] Trail closures, GPX export, shared links, SBB links, DE/FR/IT
- [x] Sign in with Keycloak: one free question, then an account
- [x] Guardrails: cost limits per question, routes checked against tool results, CSP
- [x] Guardrails: argument bounds, mountain warnings, abuse flags, network policies
- [x] Ski tours: steep sections from the terrain, the SLF bulletin, the time of day
- [ ] Google login
- [x] A point riding the chosen connection on the map, on the timetable
- [ ] Replay the journey: framing, camera, controls
- [ ] Optional: expose the tools as an MCP server

## Data sources

- Route stages, terrain model, place names, cantons: © swisstopo / FEDRO, via
  [geo.admin.ch](https://www.geo.admin.ch) (Swiss open government data)
- Article extracts: [Wikipedia](https://www.wikipedia.org), CC BY-SA 4.0
- Train connections: [transport.opendata.ch](https://transport.opendata.ch)
- Weather, snow and daylight: [Open-Meteo](https://open-meteo.com), CC BY 4.0
- Ski touring routes (with the SAC), slope classes over 30°: © swisstopo, via
  data.geo.admin.ch and wmts.geo.admin.ch; wildlife rest areas: © BAFU
- Avalanche bulletin: [WSL Institute for Snow and Avalanche Research SLF](https://www.slf.ch),
  CC BY 4.0
- Terrain for aspects: Mapzen / AWS Terrain Tiles
- Map tiles and hiking trail network: © [swisstopo](https://www.swisstopo.admin.ch), via
  wmts.geo.admin.ch and data.geo.admin.ch (swissTLM3D Wanderwege); place search and
  swissNAMES3D via api3.geo.admin.ch and data.geo.admin.ch
- Public transport stops and the rail network (Schienennetz, to draw train legs along
  the tracks): Federal Office of Transport (BAV), via data.geo.admin.ch

Downloaded data stays local (`data/` is git-ignored) and each source's terms of use apply to it.
Route descriptions from SwitzerlandMobility are copyrighted and are not used.

## Setup

Needs Python 3.12+, Podman or Docker, and API keys for Anthropic and
[Voyage AI](https://www.voyageai.com).

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env               # add VOYAGE_API_KEY, OPENROUTER_API_KEY, ANTHROPIC_API_KEY
podman compose up -d --build       # Postgres + pgvector, PostGIS, pgRouting (or: docker compose)

hike-ingest --limit 20             # a quick sample; drop --limit for all stages
hike-network                       # the trail network for custom routes (190 MB download)
hike-catalog                       # generated hikes (downloads place names and stops)
hike-rail                          # the rail network, to draw trains along the tracks (25 MB)
pip install -e ".[data]" && hike-ski   # ski tours: routes (20 MB) and map tiles, about an hour
hike-route Lauterbrunnen Mürren Griesalp
hike-route --loop --hours 5 Grindelwald
hike-search "lake view, easy walk" --max-hours 4
hike-plan --trace "Saturday hike from Zürich, 3-4 hours, lake view, back by 18:00"
hike-plan --model claude-opus-5-5 "..."   # default: DeepSeek V4.1 Flash via OpenRouter
hike-web                           # http://127.0.0.1:8000
```

Open http://127.0.0.1:8000/#demo to replay a recorded run without calling a model.

## License

MIT
