"""The hike planner agent: Claude with three tools, in a small hand-written loop.

    hike-plan "Saturday hike from Zürich, 3-4 hours, lake view, back by 18:00"
    hike-plan --trace "..."      # also print every tool call and the token usage

The loop is written out (rather than using the SDK's tool runner) so every tool
call, result and token count is recorded in an `AgentRun`, which the evaluation
suite reads.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, field
from datetime import date

import anthropic

from hike_planner.tools.registry import TOOLS, run_tool

MODEL = "claude-opus-5-5"
MAX_TURNS = 15

SYSTEM_PROMPT = """\
You plan day hikes in Switzerland using public transport. You have three tools:
search_routes (official hiking route stages), get_forecast (weather, snow and daylight
on a route) and find_connections (Swiss public transport timetable).

How to work:
- Every route, walking time, train time and forecast you mention must come from a
  tool result in this conversation. Never fill gaps from memory: if a tool cannot
  tell you something, say so.
- Search for several candidates, then check the most promising ones: the forecast on
  the day, the connection to the start stop, and the connection back from the end
  stop. Drop candidates that break a constraint and check the next one.
- Walking times are estimates without breaks. Add about 15 minutes per 2 hours of
  walking for breaks when you check whether a plan fits a deadline or daylight.
- Take the season seriously. If there is snow on the ground or the freezing level is
  below the route's highest point, prefer lower routes, or say clearly that the route
  is a winter hike that needs suitable equipment.
- If nothing fits all constraints, say which constraint cannot be met and offer the
  closest alternative.

Answer format (plain text, concise):
1. The route: name, route id, distance, climb, walking time, and why it fits.
2. Timeline: train out (departure and arrival), start walking, expected finish with
   breaks, train back (departure and arrival).
3. Weather and conditions on the day.
4. Caveats, if any.
"""


@dataclass
class ToolCall:
    name: str
    arguments: dict
    result: str
    is_error: bool
    seconds: float


@dataclass
class AgentRun:
    question: str
    answer: str = ""
    stop_reason: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    seconds: float = 0.0


def plan(
    question: str,
    *,
    today: date | None = None,
    effort: str = "medium",
    client: anthropic.Anthropic | None = None,
) -> AgentRun:
    """Run the agent on one request and return the answer with a full trace."""
    client = client or anthropic.Anthropic()
    today = today or date.today()
    run = AgentRun(question)
    started = time.monotonic()

    # Today's date goes in the user turn, not the system prompt, so the system prompt
    # and tool definitions stay byte-identical across requests and can be cached.
    messages: list[dict] = [
        {"role": "user", "content": f"Today is {today:%A %d %B %Y}.\n\n{question}"}
    ]

    for _ in range(MAX_TURNS):
        response = client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            system=SYSTEM_PROMPT,
            tools=TOOLS,
            messages=messages,
            output_config={"effort": effort},
            cache_control={"type": "ephemeral"},
            # If a safety classifier declines, the API retries on a fallback model.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        _add_usage(run, response.usage)
        run.stop_reason = response.stop_reason or ""
        # Append the full content, thinking blocks included, never an edited copy.
        messages.append({"role": "assistant", "content": response.content})

        if response.stop_reason == "pause_turn":
            continue
        if response.stop_reason != "tool_use":
            break

        results = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            t0 = time.monotonic()
            text, is_error = run_tool(block.name, block.input)
            run.tool_calls.append(
                ToolCall(block.name, block.input, text, is_error, time.monotonic() - t0)
            )
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": text,
                    "is_error": is_error,
                }
            )
        # All results of one turn go back in a single message.
        messages.append({"role": "user", "content": results})
    else:
        run.stop_reason = "max_turns"

    run.answer = "\n".join(b.text for b in response.content if b.type == "text").strip()
    if run.stop_reason == "refusal":
        run.answer = run.answer or "The request was declined."
    elif run.stop_reason == "max_tokens":
        run.answer += "\n\n[Answer cut off: the response hit the token limit.]"
    elif run.stop_reason == "max_turns":
        run.answer += "\n\n[Stopped after too many tool calls without a final answer.]"
    run.seconds = time.monotonic() - started
    return run


def _add_usage(run: AgentRun, usage) -> None:
    run.input_tokens += usage.input_tokens or 0
    run.output_tokens += usage.output_tokens or 0
    run.cache_read_tokens += getattr(usage, "cache_read_input_tokens", 0) or 0
    run.cache_write_tokens += getattr(usage, "cache_creation_input_tokens", 0) or 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("question")
    parser.add_argument("--trace", action="store_true", help="print tool calls and token usage")
    parser.add_argument("--effort", default="medium", choices=["low", "medium", "high", "xhigh"])
    args = parser.parse_args(argv)

    run = plan(args.question, effort=args.effort)
    if args.trace:
        for i, call in enumerate(run.tool_calls, 1):
            flag = " (error)" if call.is_error else ""
            print(
                f"--- tool {i}: {call.name}{flag} {json.dumps(call.arguments, ensure_ascii=False)}"
            )
            print(call.result, "\n")
        print(
            f"--- {len(run.tool_calls)} tool calls, {run.seconds:.0f} s, "
            f"tokens: {run.input_tokens} in (+{run.cache_read_tokens} cached, "
            f"{run.cache_write_tokens} written to cache), {run.output_tokens} out, "
            f"stop: {run.stop_reason}\n"
        )
    print(run.answer)
    return 0


if __name__ == "__main__":
    sys.exit(main())
