"""The web app: a prompt page, route cards, a swisstopo map and public transport.

    hike-web            # then open http://127.0.0.1:8000

POST /api/options        streams server-sent events while the agent works:
    tool     {"name", "arguments"}                    before each tool call
    routes   {"routes": [...]}                        search results or custom routes, shown at once
    options  {"origin", "day", "options": [...]}      the model's picks, with a reason each
    done     {"answer", "left"}
    error    {"message"}
GET  /api/routes/{id}    track, elevation profile, weather (no model involved)
GET  /api/routes/{id}/gpx  the track as a GPX file
GET  /api/trip           connections there and back (no model involved)
GET  /healthz            liveness for the cluster
GET  /api/quota          questions this visitor has left today (see limits.py), and who is signed in
GET  /auth/login         to Keycloak's sign-in (?register=1: its sign-up), see auth.py
GET  /auth/callback      back from Keycloak: sets the session cookie
GET  /auth/logout        signs out here and at Keycloak
POST /api/feedback       a visitor's 👍 / 👎 on an answer, recorded as a Langfuse score
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
from datetime import date, time
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from hike_planner import agent, tracing
from hike_planner.web import auth, limits, views

STATIC = Path(__file__).parent / "static"
log = logging.getLogger(__name__)
if not log.handlers:  # uvicorn configures only its own loggers; print ours too
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s %(message)s"))
    log.addHandler(_handler)
    log.setLevel(logging.INFO)

app = FastAPI(title="Swiss hike planner")
limits.SIGN_IN = auth.ENABLED
app.mount("/static", StaticFiles(directory=STATIC), name="static")

# A second line of defence behind escaping: even if text from a route, a stop or the model
# ever reached the page as HTML, the browser would run no script from it. Scripts come only
# from this site and the two pinned CDNs; the map from swisstopo and AWS Terrain Tiles; MapLibre's workers from
# blob: URLs. Leaflet positions things with style attributes, hence 'unsafe-inline' for
# styles (never for scripts).
CSP_DIRECTIVES = (
    "default-src 'self'",
    "script-src 'self' https://cdnjs.cloudflare.com https://cdn.jsdelivr.net",
    "style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com https://cdn.jsdelivr.net",
    # Leaflet's own control icons come with its stylesheet from cdnjs.
    (
        "img-src 'self' data: blob: https://wmts.geo.admin.ch https://vectortiles.geo.admin.ch "
        "https://cdnjs.cloudflare.com/ajax/libs/leaflet/"
    ),
    # MapLibre fetches from a worker (whose blocks never reach the page console): the
    # vector tiles from vectortiles0 to 4, and the relief from AWS Terrain Tiles.
    (
        "connect-src 'self' https://vectortiles.geo.admin.ch "
        + " ".join(f"https://vectortiles{i}.geo.admin.ch" for i in range(5))
        + " https://wmts.geo.admin.ch https://s3.amazonaws.com/elevation-tiles-prod/"
    ),
    "worker-src 'self' blob:",
    "font-src 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
)
CSP = "; ".join(CSP_DIRECTIVES)
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
}


@app.middleware("http")
async def security_headers(request: Request, call_next) -> Response:
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    if _secure(request):
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


# The page offers no model choice: every question goes to this model.
MODEL = os.getenv("HIKE_MODEL", agent.DEFAULT_MODEL)
# While the agent thinks, the stream can go quiet for a long time; proxies on the way
# (the cluster's router, a load balancer) close idle connections. A comment line every
# few seconds keeps the connection open and is ignored by the page.
HEARTBEAT_S = 15.0


class OptionsRequest(BaseModel):
    # The form adds its filters, and a follow-up repeats the request: room for both.
    question: str = Field(min_length=3, max_length=2000)


class FeedbackRequest(BaseModel):
    token: str = Field(min_length=10, max_length=200)
    helpful: bool
    comment: str = Field(default="", max_length=500)


# Feedback tokens tie a rating to the visitor who got the answer, so nobody can score
# traces they never saw. A restart makes older tokens invalid, which is fine.
FEEDBACK_KEY = os.getenv("FEEDBACK_KEY", "").encode() or secrets.token_bytes(32)


def feedback_token(visitor: str, trace_id: str) -> str:
    mac = hmac.new(FEEDBACK_KEY, f"{visitor}:{trace_id}".encode(), hashlib.sha256).hexdigest()
    return f"{trace_id}.{mac[:32]}"


def trace_from_token(visitor: str, token: str) -> str | None:
    trace_id, _, _ = token.partition(".")
    return trace_id if hmac.compare_digest(token, feedback_token(visitor, trace_id)) else None


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.get("/healthz")
def healthz() -> dict:
    """For the cluster's readiness and liveness checks: cheap, no database, no model."""
    return {"ok": True}


VISITOR_COOKIE = "hikerli_visitor"


def _account(request: Request) -> auth.Account | None:
    return auth.account_from(request.cookies.get(auth.SESSION_COOKIE))


def _visitor(request: Request) -> str | None:
    """Whom the questions count for: the signed-in account, else the browser's anonymous
    id from its visitor cookie (None if it has none yet).

    Not the IP address: behind the cluster's load balancer every visitor arrives from
    the same address. Clearing cookies gives a new anonymous visitor; with sign-in on,
    all anonymous visitors share a small daily pool, and the daily budget caps the spend.
    """
    if account := _account(request):
        return limits.account_id(account.id)
    token = request.cookies.get(VISITOR_COOKIE, "")
    return limits.visitor_id(token) if 16 <= len(token) <= 64 else None


def _secure(request: Request) -> bool:
    return request.url.scheme == "https" or auth.PUBLIC_URL.startswith("https")


@app.get("/api/quota")
async def quota(request: Request) -> JSONResponse:
    visitor, token = _visitor(request), None
    if visitor is None:  # first visit: hand out an id
        token = secrets.token_urlsafe(24)
        visitor = limits.visitor_id(token)
    left = await run_in_threadpool(limits.quota, visitor)
    account = _account(request)
    response = JSONResponse(
        {
            "left": left.left,
            "per_day": limits.QUESTIONS_PER_DAY if limits.ENABLED else None,
            "sign_in": left.sign_in,  # the next question needs an account
            "accounts": auth.ENABLED,  # the page offers sign-in at all
            "account": {"name": account.name} if account else None,
        }
    )
    if token:
        response.set_cookie(
            VISITOR_COOKIE,
            token,
            max_age=400 * 24 * 3600,
            httponly=True,
            samesite="strict",
            secure=_secure(request),
        )
    return response


@app.get("/auth/login")
async def login(
    request: Request, next: str = "/", register: bool = False, lang: str = "en"
) -> Response:
    if not auth.ENABLED:
        raise HTTPException(404, "Sign-in is not set up.")
    if auth.PUBLIC_URL and str(request.base_url).rstrip("/") != auth.PUBLIC_URL:
        # From www. or another name: start on the public one, where Keycloak sends people
        # back, or the login cookie would not be there for the callback.
        return RedirectResponse(f"{auth.PUBLIC_URL}{request.url.path}?{request.url.query}", 303)
    url, cookie = await run_in_threadpool(
        auth.login_redirect, str(request.base_url), next, register=register, lang=lang
    )
    response = RedirectResponse(url, status_code=303)
    response.set_cookie(
        auth.LOGIN_COOKIE,
        cookie,
        max_age=auth.LOGIN_MINUTES * 60,
        httponly=True,
        samesite="lax",  # sent when Keycloak sends the browser back
        secure=_secure(request),
        path="/auth",
    )
    return response


@app.get("/auth/callback")
async def callback(request: Request, code: str = "", state: str = "") -> Response:
    if not auth.ENABLED:
        raise HTTPException(404, "Sign-in is not set up.")
    try:
        account, next_path, id_token = await run_in_threadpool(
            auth.finish_login,
            str(request.base_url),
            code,
            state,
            request.cookies.get(auth.LOGIN_COOKIE),
        )
    except auth.SignInFailed as exc:
        log.warning("sign-in failed: %s", exc)
        return RedirectResponse("/?signin=failed", status_code=303)
    response = RedirectResponse(next_path, status_code=303)
    response.delete_cookie(auth.LOGIN_COOKIE, path="/auth")
    if id_token and len(id_token) < 3500:  # cookies stay under the browsers' 4 KB
        response.set_cookie(
            auth.ID_TOKEN_COOKIE,
            id_token,
            max_age=auth.SESSION_DAYS * 86400,
            httponly=True,
            samesite="lax",
            secure=_secure(request),
            path="/auth",
        )
    response.set_cookie(
        auth.SESSION_COOKIE,
        auth.session_cookie(account),
        max_age=auth.SESSION_DAYS * 86400,
        httponly=True,
        samesite="lax",
        secure=_secure(request),
    )
    return response


@app.get("/auth/logout")
async def logout(request: Request) -> Response:
    id_token = request.cookies.get(auth.ID_TOKEN_COOKIE)
    url = (
        await run_in_threadpool(auth.logout_url, str(request.base_url), id_token)
        if auth.ENABLED
        else "/"
    )
    response = RedirectResponse(url, status_code=303)
    response.delete_cookie(auth.SESSION_COOKIE)
    response.delete_cookie(auth.ID_TOKEN_COOKIE, path="/auth")
    return response


@app.post("/api/options")
async def options(request: OptionsRequest, http: Request) -> StreamingResponse:
    visitor = _visitor(http)
    if visitor is None:
        raise HTTPException(400, "Please reload the page and ask again.")
    try:
        left = await run_in_threadpool(limits.take, visitor)
    except limits.SignInRequired as exc:
        raise HTTPException(401, str(exc)) from exc
    except limits.LimitReached as exc:
        raise HTTPException(429, str(exc)) from exc
    loop = asyncio.get_running_loop()
    events: asyncio.Queue[tuple[str, dict] | None] = asyncio.Queue()

    def emit(event: str, data: dict) -> None:
        loop.call_soon_threadsafe(events.put_nowait, (event, data))

    def on_result(name: str, output, is_error: bool) -> None:
        if is_error:  # the error text only, never the question
            log.warning("tool failed %s", json.dumps({"tool": name, "error": output.text[:300]}))
        elif output.data is not None:
            emit("options" if name == "present_options" else "routes", output.data)

    def work() -> None:
        # The agent and its tools are synchronous, so they run in a thread and
        # report progress back to the event loop through the queue.
        try:
            # The visitor id is a keyed hash of the cookie or the account, never a name.
            with tracing.attributes(user_id=visitor[:12], tags=["web"]):
                run = agent.plan(
                    request.question,
                    mode="options",
                    model=MODEL,
                    on_tool=lambda name, args: emit("tool", {"name": name, "arguments": args}),
                    on_result=on_result,
                )
            limits.record(visitor, run.cost_usd, flagged=bool(run.flags))
            if run.flags:
                log.warning("flagged %s", json.dumps({"visitor": visitor[:12], "flags": run.flags}))
            # Model, tokens and cost stay on the server: the page does not show them.
            log.info("answered %s", json.dumps(_usage(run)))
            emit(
                "done",
                {
                    "answer": run.answer,
                    "stop_reason": run.stop_reason,
                    "left": left.left,
                    "feedback": feedback_token(visitor, run.trace_id) if run.trace_id else None,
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
        while True:
            try:
                item = await asyncio.wait_for(events.get(), HEARTBEAT_S)
            except TimeoutError:
                yield ": keep-alive\n\n"
                continue
            if item is None:
                break
            event, data = item
            yield f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream")


@app.post("/api/feedback", status_code=204)
async def feedback(request: FeedbackRequest, http: Request) -> None:
    visitor = _visitor(http)
    trace_id = trace_from_token(visitor, request.token) if visitor else None
    if trace_id is None:
        raise HTTPException(403, "This answer can no longer be rated.")
    await run_in_threadpool(
        tracing.score,
        trace_id,
        "user-feedback",
        1 if request.helpful else 0,
        request.comment.strip() or None,
    )


@app.get("/api/routes/{route_id}")
async def route(
    route_id: str, day: date | None = None, lang: Literal["en", "de", "fr", "it"] = "en"
) -> dict:
    try:
        return await run_in_threadpool(views.route_detail, route_id, day, lang)
    except views.NotFound as exc:
        raise HTTPException(404, str(exc)) from exc


@app.get("/api/routes/{route_id}/gpx")
async def route_gpx(route_id: str) -> Response:
    try:
        name, gpx = await run_in_threadpool(views.route_gpx, route_id)
    except views.NotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    return Response(
        gpx,
        media_type="application/gpx+xml",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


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
