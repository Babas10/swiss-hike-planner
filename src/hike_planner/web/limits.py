"""Daily limits, so a public page cannot run up the model bill.

Each visitor may ask HIKE_QUESTIONS_PER_DAY questions a day (default 5). With sign-in on
(see auth.py), that is for accounts: an anonymous visitor gets HIKE_FREE_QUESTIONS (default
1), and all anonymous visitors together HIKE_ANONYMOUS_PER_DAY (default 20), since clearing
cookies gives a new anonymous visitor. All visitors together may spend
HIKE_DAILY_BUDGET_USD a day on models; 0 (the default) means no cap.
A visitor whose questions are flagged HIKE_FLAGS_PER_DAY times (default 3: refused tool
calls, off-topic questions, runs stopped by a limit) is paused for the rest of the day.
Days follow Swiss time. Counts live in Postgres, so restarts and replicas share them.
Visitors and accounts are stored as keyed hashes, never a cookie, an address or a name.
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
FREE_QUESTIONS = int(os.getenv("HIKE_FREE_QUESTIONS", "1"))
ANONYMOUS_PER_DAY = int(os.getenv("HIKE_ANONYMOUS_PER_DAY", "20"))
FLAGS_PER_DAY = int(os.getenv("HIKE_FLAGS_PER_DAY", "3"))
SIGN_IN = False  # set by the app when sign-in is configured
_KEY = os.getenv("HIKE_VISITOR_KEY", "hikerli-dev").encode()
_ACCOUNT = "acct:"  # accounts' ids start with this; anonymous visitors' never do

_TODAY = "(now() AT TIME ZONE 'Europe/Zurich')::date"
_TABLE = """
CREATE TABLE IF NOT EXISTS daily_usage (
    day       DATE NOT NULL,
    visitor   TEXT NOT NULL,
    questions INTEGER NOT NULL DEFAULT 0,
    cost_usd  DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (day, visitor)
);
ALTER TABLE daily_usage ADD COLUMN IF NOT EXISTS flagged INTEGER NOT NULL DEFAULT 0"""
_ready = False


class LimitReached(Exception):
    """The visitor, or the site as a whole, has used up today's allowance."""


class SignInRequired(LimitReached):
    """An anonymous visitor has had their free question: an account gives more."""


@dataclass
class Quota:
    left: int | None  # questions this visitor may still ask today; None when unlimited
    sign_in: bool = False  # True when signing in is the way to ask more


def _questions(n: int) -> str:
    return "1 question" if n == 1 else f"{n} questions"


def visitor_limit_message() -> str:
    return (
        f"Thank you for using Hikerli! You have used your {_questions(QUESTIONS_PER_DAY)} "
        "for today. Come back tomorrow to keep planning your hikes."
    )


def sign_in_message() -> str:
    return "Sign in to keep asking: an account gets " + _questions(QUESTIONS_PER_DAY) + " a day."


def visitor_id(token: str) -> str:
    return hmac.new(_KEY, token.encode(), hashlib.sha256).hexdigest()[:24]


def account_id(subject: str) -> str:
    return (
        _ACCOUNT + hmac.new(_KEY, b"account:" + subject.encode(), hashlib.sha256).hexdigest()[:24]
    )


def _anonymous(visitor: str) -> bool:
    return SIGN_IN and not visitor.startswith(_ACCOUNT)


def _left(visitor: str, asked: int, anonymous_today: int) -> Quota:
    """What `visitor` may still ask, given what they and all anonymous visitors asked."""
    if not _anonymous(visitor):
        return Quota(max(0, QUESTIONS_PER_DAY - asked))
    left = max(0, min(FREE_QUESTIONS - asked, ANONYMOUS_PER_DAY - anonymous_today))
    return Quota(left, sign_in=left == 0)


def _connect():
    global _ready
    conn = store.connect()
    if not _ready:
        conn.execute(_TABLE)
        conn.commit()
        _ready = True
    return conn


_COUNTS = (
    "SELECT coalesce(sum(cost_usd), 0) AS spent, "
    "coalesce(sum(questions) FILTER (WHERE visitor = %s), 0) AS asked, "
    "coalesce(sum(questions) FILTER (WHERE visitor NOT LIKE 'acct:%%'), 0) AS anonymous, "
    "coalesce(sum(flagged) FILTER (WHERE visitor = %s), 0) AS flagged "
    f"FROM daily_usage WHERE day = {_TODAY}"
)


def quota(visitor: str) -> Quota:
    if not ENABLED:
        return Quota(None)
    with _connect() as conn:
        row = conn.execute(_COUNTS, (visitor, visitor)).fetchone()
    return _left(visitor, row["asked"], row["anonymous"])


def take(visitor: str) -> Quota:
    """Count one question, or raise LimitReached if the visitor or the budget is used up."""
    if not ENABLED:
        return Quota(None)
    with _connect() as conn, conn.transaction():
        # One question at a time, so two parallel requests cannot both take the last slot.
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('hikerli-daily-usage'))")
        row = conn.execute(_COUNTS, (visitor, visitor)).fetchone()
        allowed = _left(visitor, row["asked"], row["anonymous"])
        check(allowed, row["spent"], row["flagged"])
        conn.execute(
            f"INSERT INTO daily_usage (day, visitor, questions) VALUES ({_TODAY}, %s, 1) "
            "ON CONFLICT (day, visitor) DO UPDATE SET questions = daily_usage.questions + 1",
            (visitor,),
        )
    return Quota(allowed.left - 1)


def check(allowed: Quota, spent: float, flagged: int = 0) -> None:
    """Raise if a question may not be asked now (no database: easy to test)."""
    if FLAGS_PER_DAY and flagged >= FLAGS_PER_DAY:
        raise LimitReached(
            "Hikerli has paused your questions for today: several could not be answered as "
            "Swiss hikes. Come back tomorrow to keep planning your hikes."
        )
    if allowed.left == 0:
        raise (
            SignInRequired(sign_in_message())
            if allowed.sign_in
            else LimitReached(visitor_limit_message())
        )
    if DAILY_BUDGET_USD > 0 and spent >= DAILY_BUDGET_USD:
        raise LimitReached(
            "Thank you for using Hikerli! It has reached its budget for today. "
            "Come back tomorrow to keep planning your hikes."
        )


def record(visitor: str, cost_usd: float, *, refund: bool = False, flagged: bool = False) -> None:
    """Add a finished run's cost; refund the question if the run failed on our side, and
    count it against the visitor if it was flagged (see agent.AgentRun.flags)."""
    if not ENABLED:
        return
    with _connect() as conn:
        conn.execute(
            f"UPDATE daily_usage SET cost_usd = cost_usd + %s, questions = questions - %s, "
            f"flagged = flagged + %s WHERE day = {_TODAY} AND visitor = %s",
            (cost_usd, 1 if refund else 0, 1 if flagged else 0, visitor),
        )
