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
| `src/hike_planner/rag/` | Ingests trail descriptions, splits and embeds them, and retrieves candidates |
| `src/hike_planner/tools/` | Tools the agent can call: trail search, trains, weather, daylight |
| `evals/` | Test requests with constraints that are checked automatically |

## Evaluation

Each case in `evals/cases/` is a request with constraints that can be verified without a human,
for example *back by 18:00* (checked against the real timetable), *duration ≤ 4 h* and *no rain
forecast in the region*. Each run records:

- how many requests meet every constraint
- how often the agent invents a trail or a train connection
- latency and cost per request

## Roadmap

- [ ] Trail data ingestion and retrieval
- [ ] Train connection tool
- [ ] Weather and daylight tools
- [ ] Agent loop
- [ ] Evaluation suite and results table
- [ ] Optional: expose the tools as an MCP server

## Data sources

Trail data comes from Swiss open data ([opendata.swiss](https://opendata.swiss),
[geo.admin.ch](https://www.geo.admin.ch)). Train connections come from
[transport.opendata.ch](https://transport.opendata.ch). Each source's terms of use apply to its data.

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env   # add your ANTHROPIC_API_KEY
```

## License

MIT
