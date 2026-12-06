"""The agent loop, tested against a scripted fake client: no network, no tokens."""

from datetime import date
from types import SimpleNamespace as NS

import pytest

from hike_planner import agent


def usage(inp=100, out=50, cached=0):
    return NS(
        input_tokens=inp,
        output_tokens=out,
        cache_read_input_tokens=cached,
        cache_creation_input_tokens=0,
    )


def text(t):
    return NS(type="text", text=t)


def tool_use(id_, name, args):
    return NS(type="tool_use", id=id_, name=name, input=args)


class FakeClient:
    """Returns the scripted responses in order and records every request."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.beta = NS(messages=NS(create=self._create))

    def _create(self, **kwargs):
        # Snapshot: the agent keeps appending to the same messages list afterwards.
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        return self.responses.pop(0)


@pytest.fixture
def fake_tools(monkeypatch):
    calls = []

    def run_tool(name, args):
        calls.append((name, args))
        if name == "get_forecast":
            return "No forecast for that day.", True
        return f"result of {name}", False

    monkeypatch.setattr(agent, "run_tool", run_tool)
    return calls


def test_runs_tools_until_claude_answers(fake_tools):
    client = FakeClient(
        [
            NS(
                stop_reason="tool_use",
                usage=usage(),
                content=[
                    tool_use("t1", "search_routes", {"query": "lake"}),
                    tool_use("t2", "get_forecast", {"route_id": "1.04", "day": "2027-01-01"}),
                ],
            ),
            NS(stop_reason="end_turn", usage=usage(cached=80), content=[text("Take route 1.04.")]),
        ]
    )
    run = agent.plan("A lake hike", today=date(2026, 12, 6), client=client)

    assert run.answer == "Take route 1.04."
    assert run.stop_reason == "end_turn"
    assert [c.name for c in run.tool_calls] == ["search_routes", "get_forecast"]
    assert run.tool_calls[1].is_error
    assert (run.input_tokens, run.output_tokens, run.cache_read_tokens) == (200, 100, 80)

    # Both results go back in ONE user message, errors flagged for Claude.
    results = client.requests[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["t1", "t2"]
    assert [r["is_error"] for r in results] == [False, True]


def test_date_is_in_the_user_turn_so_the_system_prompt_stays_cacheable(fake_tools):
    client = FakeClient([NS(stop_reason="end_turn", usage=usage(), content=[text("ok")])])
    agent.plan("Hike?", today=date(2026, 12, 6), client=client)
    request = client.requests[0]
    assert "2026" not in request["system"]
    assert request["messages"][0]["content"].startswith("Today is Sunday 06 December 2026.")


def test_stops_after_max_turns(fake_tools, monkeypatch):
    monkeypatch.setattr(agent, "MAX_TURNS", 3)
    looping = NS(
        stop_reason="tool_use",
        usage=usage(),
        content=[tool_use("t", "search_routes", {"query": "x"})],
    )
    run = agent.plan("Hike?", client=FakeClient([looping] * 3))
    assert run.stop_reason == "max_turns"
    assert "Stopped after too many tool calls" in run.answer


def test_refusal_is_reported(fake_tools):
    client = FakeClient([NS(stop_reason="refusal", usage=usage(), content=[])])
    run = agent.plan("Hike?", client=client)
    assert run.stop_reason == "refusal"
    assert run.answer == "The request was declined."
