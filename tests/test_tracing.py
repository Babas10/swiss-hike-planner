"""The agent's Langfuse trace: one root per question, a generation per turn, a span per tool."""

from types import SimpleNamespace as NS

from hike_planner import agent, tracing
from hike_planner.tools.registry import ToolOutput


class FakeObs:
    def __init__(self, log, name, as_type, **fields):
        self.log, self.name, self.as_type, self.fields = log, name, as_type, fields
        self.ended = False
        log.append(self)

    def start_observation(self, *, name, as_type, **fields):
        return FakeObs(self.log, name, as_type, **fields)

    def update(self, **fields):
        self.fields.update(fields)

    def end(self):
        self.ended = True


def usage():
    return NS(
        input_tokens=100, output_tokens=50, cache_read_input_tokens=0, cache_creation_input_tokens=0
    )


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.beta = NS(messages=NS(create=lambda **kw: self.responses.pop(0)))


def test_a_question_becomes_one_trace(monkeypatch):
    log = []
    monkeypatch.setattr(
        tracing,
        "start",
        lambda question, **meta: tracing.Observation(FakeObs(log, "plan", "agent", input=question)),
    )
    monkeypatch.setattr(agent, "run_tool", lambda name, args: (ToolOutput("3 routes"), False))
    client = FakeClient(
        [
            NS(
                stop_reason="tool_use",
                usage=usage(),
                content=[
                    NS(type="tool_use", id="t1", name="search_routes", input={"query": "lake"})
                ],
            ),
            NS(
                stop_reason="end_turn", usage=usage(), content=[NS(type="text", text="Take 84.07.")]
            ),
        ]
    )
    run = agent.plan("A lake hike", model="claude-opus-5-5", client=client)

    assert run.answer == "Take 84.07."
    assert [(o.name, o.as_type) for o in log] == [
        ("plan", "agent"),
        ("model", "generation"),
        ("search_routes", "tool"),
        ("model", "generation"),
    ]
    assert all(o.ended for o in log)
    root, first, tool, last = log
    assert root.fields["output"] == "Take 84.07."
    assert first.fields["input"][0]["role"] == "system"
    assert first.fields["usage_details"]["input"] == 100
    assert tool.fields["input"] == {"query": "lake"} and tool.fields["output"] == "3 routes"
    assert last.fields["input"][0]["type"] == "tool_result"  # only this turn's new input


def test_tracing_is_off_without_keys(monkeypatch):
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    tracing._client.cache_clear()
    assert tracing.start("q") is tracing.NOOP
    tracing.NOOP.child("x", "tool").end(output="ignored")  # no error


def test_feedback_tokens_belong_to_one_visitor():
    from hike_planner.web import app

    token = app.feedback_token("visitor-a", "abc123")
    assert app.trace_from_token("visitor-a", token) == "abc123"
    assert app.trace_from_token("visitor-b", token) is None
    assert app.trace_from_token("visitor-a", "abc123.forged") is None
    assert app.trace_from_token("visitor-a", token.replace("abc123", "other1")) is None


def test_scores_are_skipped_without_keys(monkeypatch):
    from hike_planner import tracing

    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    tracing._client.cache_clear()
    assert tracing.score("abc", "user-feedback", 1) is False
    assert tracing.NOOP.trace_id is None


def test_flags_become_trace_tags():
    class Span:
        def set_attribute(self, key, value):
            self.attribute = (key, value)

    span = Span()
    tracing.Observation(type("Obs", (), {"_otel_span": span})()).tag(["flag:no_options"])
    assert span.attribute == ("langfuse.trace.tags", ["flag:no_options"])
