"""The agent loop, tested against a scripted fake client: no network, no tokens."""

from datetime import date
from types import SimpleNamespace as NS

import pytest

from hike_planner import agent
from hike_planner.tools.registry import ToolOutput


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
            return ToolOutput("No forecast for that day."), True
        if name == "present_options":
            return ToolOutput("Shown.", {"route": {"id": args["route_id"]}}), False
        return ToolOutput(f"result of {name}"), False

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
    run = agent.plan("A lake hike", today=date(2026, 12, 6), model="claude-opus-5-5", client=client)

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
    agent.plan("Hike?", today=date(2026, 12, 6), model="claude-opus-5-5", client=client)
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
    run = agent.plan("Hike?", model="claude-opus-5-5", client=FakeClient([looping] * 3))
    assert run.stop_reason == "max_turns"
    assert "Stopped after too many tool calls" in run.answer


def test_refusal_is_reported(fake_tools):
    client = FakeClient([NS(stop_reason="refusal", usage=usage(), content=[])])
    run = agent.plan("Hike?", model="claude-opus-5-5", client=client)
    assert run.stop_reason == "refusal"
    assert run.answer == "The request was declined."


def test_tool_data_is_kept_for_the_web_page(fake_tools):
    seen = []
    client = FakeClient(
        [
            NS(
                stop_reason="tool_use",
                usage=usage(),
                content=[tool_use("t1", "present_options", {"route_id": "84.07"})],
            ),
            NS(stop_reason="end_turn", usage=usage(), content=[text("Enjoy.")]),
        ]
    )
    run = agent.plan(
        "Hike?",
        mode="options",
        model="claude-opus-5-5",
        client=client,
        on_tool=lambda name, args: seen.append(name),
    )
    assert run.outputs["present_options"] == {"route": {"id": "84.07"}}
    assert run.tool_calls[0].result == "Shown."  # the model only sees the short text
    assert seen == ["present_options"]
    # Options mode only offers the search and present tools.
    assert [t["name"] for t in client.requests[0]["tools"]] == [
        "search_routes",
        "search_ski_tours",
        "plan_custom_route",
        "plan_loop",
        "present_options",
    ]


def test_claude_cost_uses_the_price_table(fake_tools):
    client = FakeClient([NS(stop_reason="end_turn", usage=usage(1000, 1000), content=[text("ok")])])
    run = agent.plan("Hike?", model="claude-opus-5-5", client=client)
    assert run.cost_usd == pytest.approx((1000 * 4 + 1000 * 20) / 1e6)


# ---------------------------------------------------------------- OpenRouter


def openrouter_reply(content=None, tool_calls=None, cost=0.0001, finish="stop"):
    return {
        "choices": [
            {
                "finish_reason": finish,
                "message": {"role": "assistant", "content": content, "tool_calls": tool_calls},
            }
        ],
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": 100,
            "cost": cost,
            "prompt_tokens_details": {"cached_tokens": 400},
        },
    }


def call(id_, name, arguments):
    return {"id": id_, "type": "function", "function": {"name": name, "arguments": arguments}}


@pytest.fixture
def openrouter(monkeypatch):
    """Replays scripted OpenRouter responses and records the payloads sent."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    sent, replies = [], []

    def fake_request(http, payload):
        sent.append({**payload, "messages": list(payload["messages"])})
        return replies.pop(0)

    monkeypatch.setattr(agent, "_openrouter_request", fake_request)
    return sent, replies


def test_openrouter_loop_runs_tools_and_reports_cost(fake_tools, openrouter):
    sent, replies = openrouter
    replies += [
        openrouter_reply(
            tool_calls=[
                call("c1", "search_routes", '{"query": "lake"}'),
                call("c2", "search_routes", "{not json"),
            ],
            finish="tool_calls",
        ),
        openrouter_reply(content="Take route 1.04."),
    ]
    run = agent.plan("A lake hike", model="deepseek/deepseek-v4.1-flash-1017")

    assert run.answer == "Take route 1.04."
    assert [c.name for c in run.tool_calls] == ["search_routes"]  # the bad JSON never runs
    assert run.cost_usd == pytest.approx(0.0002)
    assert (run.input_tokens, run.cache_read_tokens, run.output_tokens) == (1200, 800, 200)

    first = sent[0]
    assert first["messages"][0]["role"] == "system"
    assert {t["function"]["name"] for t in first["tools"]} == {
        "search_routes", "search_ski_tours",
        "plan_custom_route", "plan_loop", "get_forecast", "find_connections",
    }  # fmt: skip
    tool_messages = [m for m in sent[1]["messages"] if m["role"] == "tool"]
    assert tool_messages[0] == {
        "role": "tool",
        "tool_call_id": "c1",
        "content": "result of search_routes",
    }
    assert tool_messages[1]["content"].startswith("Error: Arguments were not valid JSON")


def test_openrouter_needs_a_key(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="OPENROUTER_API_KEY"):
        agent.plan("Hike?", model="deepseek/deepseek-v4.1-flash-1017")


def test_a_question_stops_at_its_cost_limit(fake_tools, monkeypatch):
    monkeypatch.setattr(agent, "MAX_RUN_USD", 0.0000001)
    looping = NS(
        stop_reason="tool_use",
        usage=usage(),
        content=[tool_use("t", "search_routes", {"query": "x"})],
    )
    client = FakeClient([looping] * 5)
    run = agent.plan("Hike?", model="claude-opus-5-5", client=client)
    assert run.stop_reason == "budget" and run.tool_calls == []  # no tool ran past the limit
    assert len(client.requests) == 1 and "cost limit" in run.answer


def test_the_page_search_has_fewer_turns(fake_tools):
    looping = NS(
        stop_reason="tool_use",
        usage=usage(),
        content=[tool_use("t", "search_routes", {"query": "x"})],
    )
    client = FakeClient([looping] * 20)
    run = agent.plan("Hike?", mode="options", model="claude-opus-5-5", client=client)
    assert run.stop_reason == "max_turns" and len(client.requests) == agent.OPTIONS_MAX_TURNS


def test_only_routes_a_tool_returned_can_be_presented(fake_tools, monkeypatch):
    results = {"search_routes": "1. [47.01] Zürichsee-Rundweg, 14.5 km"}
    monkeypatch.setattr(
        agent, "run_tool", lambda name, args: (ToolOutput(results.get(name, "Shown.")), False)
    )
    present = lambda *ids: {
        "origin": None,
        "day": None,
        "options": [{"route_id": i, "why": "fits"} for i in ids],
    }
    client = FakeClient(
        [
            NS(stop_reason="tool_use", usage=usage(), content=[tool_use("a", "search_routes", {})]),
            # 47.0 is a prefix of a real id and 99.99 was never returned: both refused.
            NS(
                stop_reason="tool_use",
                usage=usage(),
                content=[tool_use("b", "present_options", present("47.01", "47.0", "99.99"))],
            ),
            NS(
                stop_reason="tool_use",
                usage=usage(),
                content=[tool_use("c", "present_options", present("47.01"))],
            ),
            NS(stop_reason="end_turn", usage=usage(), content=[text("ok")]),
        ]
    )
    run = agent.plan("Hike?", mode="options", model="claude-opus-5-5", client=client)
    refused, shown = run.tool_calls[1], run.tool_calls[2]
    assert refused.is_error and "'47.0', '99.99'" in refused.result
    assert not shown.is_error
    assert "refused_tool" in run.flags
