"""The web app: a prompt page, route cards, a swisstopo map and public transport.

    hike-web            # then open http://127.0.0.1:8000

POST /api/options        streams server-sent events while the agent works:
    tool     {"name", "arguments"}                    before each tool call
    routes   {"routes": [...]}                        search results or custom routes, shown at once
    options  {"origin", "day", "options": [...]}      the model's picks, with a reason each
    done     {"answer", "usage"}
    error    {"message"}
GET  /api/routes/{id}    track, elevation profile, weather (no model involved)
GET  /api/trip           connections there and back (no model involved)
GET  /api/models         models that can be used with the keys in .env
GET  /api/quota          questions this visitor has left today (see limits.py)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import threading
from datetime import date, time
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from hike_planner import agent
from hike_planner.web import limits, views

STATIC = Path(__file__).parent / "static"
log = logging.getLogger(__name__)

app = FastAPI(title="Swiss hike planner")
app.mount("/static", StaticFiles(directory=STATIC), name="static")

# Models the public page offers: HIKE_MODELS="id,id" restricts the list.
PUBLIC_MODELS = [m for m in os.getenv("HIKE_MODELS", ",".join(agent.MODELS)).split(",") if m]


class OptionsRequest(BaseModel):
    question: str = Field(min_length=3, max_length=1000)
    model: str = agent.DEFAULT_MODEL


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.get("/api/models")
def models() -> list[dict]:
    has_openrouter = bool(os.environ.get("OPENROUTER_API_KEY"))
    return [
        {"id": model_id, "name": name, "available": "/" not in model_id or has_openrouter}
        for model_id, name in agent.MODELS.items()
        if model_id in PUBLIC_MODELS
    ]


VISITOR_COOKIE = "hikerli_visitor"


def _visitor(request: Request) -> str | None:
    """A browser's anonymous id, from its visitor cookie (None if it has none yet).

    Not the IP address: behind the cluster's load balancer every visitor arrives from
    the same address. Clearing cookies resets a visitor's questions; the daily budget
    still caps the spend.
    """
    token = request.cookies.get(VISITOR_COOKIE, "")
    return limits.visitor_id(token) if 16 <= len(token) <= 64 else None


@app.get("/api/quota")
async def quota(request: Request) -> JSONResponse:
    visitor, token = _visitor(request), None
    if visitor is None:  # first visit: hand out an id
        token = secrets.token_urlsafe(24)
        visitor = limits.visitor_id(token)
    left = await run_in_threadpool(limits.quota, visitor)
    response = JSONResponse(
        {"left": left.left, "per_day": limits.QUESTIONS_PER_DAY if limits.ENABLED else None}
    )
    if token:
        response.set_cookie(
            VISITOR_COOKIE,
            token,
            max_age=400 * 24 * 3600,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
        )
    return response


@app.post("/api/options")
async def options(request: OptionsRequest, http: Request) -> StreamingResponse:
    if request.model not in agent.MODELS or request.model not in PUBLIC_MODELS:
        raise HTTPException(400, f"Unknown model {request.model!r}")
    visitor = _visitor(http)
    if visitor is None:
        raise HTTPException(400, "Please reload the page and ask again.")
    try:
        left = await run_in_threadpool(limits.take, visitor)
    except limits.LimitReached as exc:
        raise HTTPException(429, str(exc)) from exc
    loop = asyncio.get_running_loop()
    events: asyncio.Queue[tuple[str, dict] | None] = asyncio.Queue()

    def emit(event: str, data: dict) -> None:
        loop.call_soon_threadsafe(events.put_nowait, (event, data))

    def on_result(name: str, output, is_error: bool) -> None:
        if not is_error and output.data is not None:
            emit("options" if name == "present_options" else "routes", output.data)

    def work() -> None:
        # The agent and its tools are synchronous, so they run in a thread and
        # report progress back to the event loop through the queue.
        try:
            run = agent.plan(
                request.question,
                mode="options",
                model=request.model,
                on_tool=lambda name, args: emit("tool", {"name": name, "arguments": args}),
                on_result=on_result,
            )
            limits.record(visitor, run.cost_usd)
            emit(
                "done",
                {
                    "answer": run.answer,
                    "stop_reason": run.stop_reason,
                    "usage": _usage(run),
                    "left": left.left,
                },
            )
        except Exception:
            # Details go to the log only: error text can reveal internals to the page.
            log.exception("agent failed")
            limits.record(visitor, 0, refund=True)
            emit("error", {"message": "The planner failed on our side. Please try again."})
        finally:
            loop.call_soon_threadsafe(events.put_nowait, None)

    threading.Thread(target=work, daemon=True).start()

    async def stream():
        while (item := await events.get()) is not None:
            event, data = item
            yield f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream")


@app.get("/api/routes/{route_id}")
async def route(route_id: str, day: date | None = None) -> dict:
    try:
        return await run_in_threadpool(views.route_detail, route_id, day)
    except views.NotFound as exc:
        raise HTTPException(404, str(exc)) from exc


@app.get("/api/trip")
async def trip(
    route_id: str,
    origin: Annotated[str, Query(min_length=2, max_length=100)],
    day: date,
    depart_after: time = time(8, 0),
) -> dict:
    try:
        return await run_in_threadpool(views.trip, route_id, origin, day, depart_after)
    except views.NotFound as exc:
        raise HTTPException(404, str(exc)) from exc


def _usage(run: agent.AgentRun) -> dict:
    return {
        "model": run.model,
        "tool_calls": len(run.tool_calls),
        "seconds": round(run.seconds, 1),
        "input_tokens": run.input_tokens + run.cache_read_tokens + run.cache_write_tokens,
        "cached_tokens": run.cache_read_tokens,
        "output_tokens": run.output_tokens,
        "cost_usd": round(run.cost_usd, 5),
    }


def main() -> None:
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="Run the hike planner web app.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--limits", action="store_true", help="apply the daily limits (always on in the container)"
    )
    args = parser.parse_args()
    limits.ENABLED = args.limits
    uvicorn.run(app, host=args.host, port=args.port)
