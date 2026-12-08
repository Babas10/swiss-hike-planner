"""Daily limits, so a public page cannot run up the model bill.

Each visitor may ask HIKE_QUESTIONS_PER_DAY questions a day (default 5). All visitors
together may spend HIKE_DAILY_BUDGET_USD a day on models; 0 (the default) means no cap.
Days follow Swiss time. Counts live in Postgres, so restarts and replicas share them.
Visitors are stored as a keyed hash of their IP address, never the address itself.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from dataclasses import dataclass

from hike_planner.rag import store

QUESTIONS_PER_DAY = int(os.getenv("HIKE_QUESTIONS_PER_DAY", "5"))
DAILY_BUDGET_USD = float(os.getenv("HIKE_DAILY_BUDGET_USD", "0"))
ENABLED = os.getenv("HIKE_LIMITS", "on") != "off"
_KEY = os.getenv("HIKE_VISITOR_KEY", "hikerli-dev").encode()

_TODAY = "(now() AT TIME ZONE 'Europe/Zurich')::date"
_TABLE = """
CREATE TABLE IF NOT EXISTS daily_usage (
    day       DATE NOT NULL,
    visitor   TEXT NOT NULL,
    questions INTEGER NOT NULL DEFAULT 0,
    cost_usd  DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (day, visitor)
)"""
_ready = False


class LimitReached(Exception):
    """The visitor, or the site as a whole, has used up today's allowance."""


@dataclass
class Quota:
    left: int | None  # questions this visitor may still ask today; None when unlimited


def _questions(n: int) -> str:
    return "1 question" if n == 1 else f"{n} questions"


def visitor_limit_message() -> str:
    return (
        f"Thank you for using Hikerli! You have used your {_questions(QUESTIONS_PER_DAY)} "
        "for today. Come back tomorrow to keep planning your hikes."
    )


def visitor_id(ip: str) -> str:
    return hmac.new(_KEY, ip.encode(), hashlib.sha256).hexdigest()[:24]


def _connect():
    global _ready
    conn = store.connect()
    if not _ready:
        conn.execute(_TABLE)
        conn.commit()
        _ready = True
    return conn


def quota(visitor: str) -> Quota:
    if not ENABLED:
        return Quota(None)
    with _connect() as conn:
        row = conn.execute(
            f"SELECT questions FROM daily_usage WHERE day = {_TODAY} AND visitor = %s", (visitor,)
        ).fetchone()
    return Quota(max(0, QUESTIONS_PER_DAY - (row["questions"] if row else 0)))


def take(visitor: str) -> Quota:
    """Count one question, or raise LimitReached if the visitor or the budget is used up."""
    if not ENABLED:
        return Quota(None)
    with _connect() as conn, conn.transaction():
        # One question at a time, so two parallel requests cannot both take the last slot.
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('hikerli-daily-usage'))")
        row = conn.execute(
            f"SELECT coalesce(sum(cost_usd), 0) AS spent, "
            f"coalesce(sum(questions) FILTER (WHERE visitor = %s), 0) AS asked "
            f"FROM daily_usage WHERE day = {_TODAY}",
            (visitor,),
        ).fetchone()
        spent, asked = row["spent"], row["asked"]
        if asked >= QUESTIONS_PER_DAY:
            raise LimitReached(visitor_limit_message())
        if DAILY_BUDGET_USD > 0 and spent >= DAILY_BUDGET_USD:
            raise LimitReached(
                "Thank you for using Hikerli! It has reached its budget for today. "
                "Come back tomorrow to keep planning your hikes."
            )
        conn.execute(
            f"INSERT INTO daily_usage (day, visitor, questions) VALUES ({_TODAY}, %s, 1) "
            "ON CONFLICT (day, visitor) DO UPDATE SET questions = daily_usage.questions + 1",
            (visitor,),
        )
    return Quota(QUESTIONS_PER_DAY - asked - 1)


def record(visitor: str, cost_usd: float, *, refund: bool = False) -> None:
    """Add a finished run's cost; refund the question if the run failed on our side."""
    if not ENABLED:
        return
    with _connect() as conn:
        conn.execute(
            f"UPDATE daily_usage SET cost_usd = cost_usd + %s, "
            f"questions = questions - %s WHERE day = {_TODAY} AND visitor = %s",
            (cost_usd, 1 if refund else 0, visitor),
        )
