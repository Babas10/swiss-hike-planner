# Swiss Hike Planner

Public portfolio project: a RAG + tool-using agent on the Claude API, with an evaluation suite.
Keep the code small and readable; reviewers should understand it in a few minutes.

## Layout
- `src/hike_planner/rag/`: trail ingestion and retrieval
- `src/hike_planner/tools/`: tools the agent calls (trails, trains, weather, daylight)
- `evals/cases/`: eval cases with machine-checkable constraints; `evals/results/` is git-ignored
- `data/`: `raw/` and `index/` are git-ignored; never commit downloaded datasets

## Conventions
- Python 3.12+, standard `src/` layout, `ruff` for lint and format, `pytest` for tests
- Secrets only in `.env` (git-ignored); never hard-code an API key
- Tools return structured data; the agent writes the prose
- Every new tool or prompt change should be measured with the eval suite
