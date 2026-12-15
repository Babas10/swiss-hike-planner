"""Langfuse traces of the agent: one trace per question, with a generation for each model
turn and a span for each tool call (arguments, result, tokens, cost, timing).

Off unless LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are set; LANGFUSE_BASE_URL points at
the server. Tracing never breaks an answer: a failure inside it is logged and ignored.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import os
from typing import Any

log = logging.getLogger(__name__)


@functools.cache
def _client():
    if not (os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY")):
        return None
    try:
        from langfuse import Langfuse

        return Langfuse()  # reads the LANGFUSE_* variables
    except Exception:
        log.warning("Langfuse is configured but could not start; tracing is off", exc_info=True)
        return None


class Observation:
    """An open Langfuse observation, or nothing when tracing is off."""

    def __init__(self, obs: Any = None) -> None:
        self._obs = obs

    @property
    def trace_id(self) -> str | None:
        return getattr(self._obs, "trace_id", None)

    def child(self, name: str, as_type: str, **fields: Any) -> Observation:
        if self._obs is None:
            return NOOP
        try:
            return Observation(self._obs.start_observation(name=name, as_type=as_type, **fields))
        except Exception:
            log.warning("tracing failed", exc_info=True)
            return NOOP

    def tag(self, tags: list[str]) -> None:
        """Add tags to the whole trace, so flagged questions can be filtered and counted."""
        if self._obs is None or not tags:
            return
        try:
            # Langfuse 5 has no update_trace; trace tags are this span attribute, merged
            # with the ones propagate_attributes set (["web"]).
            self._obs._otel_span.set_attribute("langfuse.trace.tags", tags)
        except Exception:
            log.warning("tracing failed", exc_info=True)

    def end(self, **fields: Any) -> None:
        if self._obs is None:
            return
        try:
            fields = {k: v for k, v in fields.items() if v is not None}
            if fields:
                self._obs.update(**fields)
            self._obs.end()
        except Exception:
            log.warning("tracing failed", exc_info=True)


NOOP = Observation()


def start(question: str, **metadata: Any) -> Observation:
    """Open the root of a trace for one question."""
    client = _client()
    if client is None:
        return NOOP
    try:
        return Observation(
            client.start_observation(
                name="plan", as_type="agent", input=question, metadata=metadata
            )
        )
    except Exception:
        log.warning("tracing failed", exc_info=True)
        return NOOP


def attributes(**attrs: Any) -> contextlib.AbstractContextManager:
    """Trace-level attributes (user_id, tags…) for every observation opened inside."""
    if _client() is None:
        return contextlib.nullcontext()
    try:
        from langfuse import propagate_attributes

        return propagate_attributes(**attrs)
    except Exception:
        log.warning("tracing failed", exc_info=True)
        return contextlib.nullcontext()


def score(trace_id: str, name: str, value: float, comment: str | None = None) -> bool:
    """Attach a score to a trace (a visitor's rating, say). False if tracing is off or fails."""
    client = _client()
    if client is None:
        return False
    try:
        client.create_score(
            name=name, value=value, trace_id=trace_id, data_type="BOOLEAN", comment=comment or None
        )
        return True
    except Exception:
        log.warning("tracing failed", exc_info=True)
        return False
