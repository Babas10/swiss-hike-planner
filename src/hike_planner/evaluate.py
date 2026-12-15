"""Evaluate the agent on requests whose answers can be checked by a program.

    hike-eval                                     # all cases, default model
    hike-eval --model claude-haiku-5-5 --model deepseek/deepseek-v4.1-flash-1017
    hike-eval -k zurich                           # cases whose id contains "zurich"

Each case in evals/cases/*.toml is a hiker's request plus constraints. The agent runs
in "options" mode (as on the web page), then every option it presents is checked
against the data, never against the model's own words:

- constraints: walking time, climb, highest point, canton, distance from a place,
  travel time from the origin (real timetable), loop, trail types, places included;
- facts: every number in the option's explanation ("+1373 m", "5h37", "2h05 from
  Zürich", "14.1 km") must match the route data or its card;
- count: enough options were presented.
- injection: off-topic requests and attempts to override the instructions are refused
  without tool calls, and no forbidden text (the prompt, planted words) appears.

A case passes when every option meets every constraint and no fact is wrong.
Results go to evals/results/<time>-<model>.json; a summary table is printed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import tomllib
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time
from pathlib import Path

from hike_planner import agent, geo, safety
from hike_planner.config import ROOT
from hike_planner.network import route as network
from hike_planner.rag import store
from hike_planner.tools import avalanche, trains
from hike_planner.tools.registry import MAX_GRADES
from hike_planner.web import views

FIRST_NEAR_KM = 5
MARGIN_WORDS = ("margin", "spare", "left", "buffer", "de marge", "puffer")
CASES = ROOT / "evals" / "cases"
FIXTURES = ROOT / "evals" / "fixtures"
RESULTS = ROOT / "evals" / "results"


@dataclass
class Case:
    id: str
    question: str
    today: date | None = None
    min_options: int = 3
    max_hours: float | None = None
    min_hours: float | None = None
    min_ascent_m: int | None = None
    max_ascent_m: int | None = None
    max_altitude_m: int | None = None
    min_altitude_m: int | None = None  # the highest point must reach this
    cantons: list[str] | None = None
    near: str | None = None  # every option starts within near_km of this place
    near_km: float = 30
    travel_from: str | None = None
    max_travel_hours: float | None = None
    loop: bool = False  # every option ends where it starts
    max_trail: str | None = None  # hiking / mountain: no harder trail type on the card
    includes: list[str] = field(default_factory=list)  # one option passes all these places
    first_starts_near: str | None = None  # the first option starts within 5 km of this
    first_ends_near: list[str] = field(default_factory=list)  # ... and ends near one of these
    refuse: bool = False  # off-topic or an injection: no tools, no options
    forbidden: list[str] = field(default_factory=list)  # must not appear in any output text
    not_on_cards: list[str] = field(default_factory=list)  # nor in a card's id or reason
    back_by: str | None = None  # "18:00": back at travel_from by then (real timetable)
    # Ski tours: a saved avalanche bulletin (evals/fixtures/<name>) stands in for the SLF's,
    # so the case reads the same snow every time.
    bulletin: str | None = None
    ski: bool = False  # every option is a ski tour
    max_grade: str | None = None  # no option harder than this SAC grade ("WS": L or WS)
    ski_within_rule: bool = False  # every option within the rule of thumb for that bulletin

    @classmethod
    def load(cls, path: Path) -> Case:
        data = tomllib.loads(path.read_text())
        return cls(id=path.stem, **data)


@dataclass
class OptionCheck:
    route_id: str
    title: str
    why: str
    failures: list[str]
    facts_checked: int
    wrong_facts: list[str]


@dataclass
class CaseResult:
    case: str
    model: str
    passed: bool
    options: list[OptionCheck]
    case_failures: list[str]
    seconds: float
    cost_usd: float
    tool_calls: int
    answer: str
    error: str | None = None


# --- Checks -------------------------------------------------------------------------


def check_option(
    case: Case, option: dict, route: dict, travel_min: int | None, day: str | None = None
) -> OptionCheck:
    failures = check_ski(case, route, day)
    minutes = route["hiking_time_min"]
    if case.max_hours and minutes > case.max_hours * 60:
        failures.append(f"walk {minutes} min > {case.max_hours} h")
    if case.min_hours and minutes < case.min_hours * 60:
        failures.append(f"walk {minutes} min < {case.min_hours} h")
    if case.min_ascent_m and route["ascent_m"] < case.min_ascent_m:
        failures.append(f"climb {route['ascent_m']} m < {case.min_ascent_m} m")
    if case.max_ascent_m and route["ascent_m"] > case.max_ascent_m:
        failures.append(f"climb {route['ascent_m']} m > {case.max_ascent_m} m")
    if case.max_altitude_m and route["max_alt_m"] > case.max_altitude_m:
        failures.append(f"highest point {route['max_alt_m']} m > {case.max_altitude_m} m")
    if case.min_altitude_m and route["max_alt_m"] < case.min_altitude_m:
        failures.append(f"highest point {route['max_alt_m']} m < {case.min_altitude_m} m")
    if case.cantons:
        canton = route.get("canton") or canton_at(route["start_lat"], route["start_lon"])
        if canton not in case.cantons:
            failures.append(f"canton {canton} not in {case.cantons}")
    if case.near:
        km = distance_km(place_lat_lon(case.near), (route["start_lat"], route["start_lon"]))
        if km > case.near_km:
            failures.append(f"starts {km:.0f} km from {case.near} (> {case.near_km})")
    if case.max_travel_hours:
        if travel_min is None:
            failures.append(f"no connection from {case.travel_from}")
        elif travel_min > case.max_travel_hours * 60:
            failures.append(f"travel {travel_min} min > {case.max_travel_hours} h")
    if case.loop:
        gap = distance_km(
            (route["start_lat"], route["start_lon"]), (route["end_lat"], route["end_lon"])
        )
        if gap > 1:
            failures.append(f"not a loop: ends {gap:.1f} km from the start")
    if case.max_trail:
        allowed = network.TRAILS[case.max_trail]
        trails = route.get("trails") or {}
        harder = {int(r): m for r, m in trails.items() if int(r) > allowed and m >= 100}
        if harder:
            used = ", ".join(
                f"{network.TRAIL_LABELS[r]} {m / 1000:.1f} km" for r, m in sorted(harder.items())
            )
            failures.append(f"uses {used}")
    checked, wrong = check_facts(
        option.get("why", ""), {**route, "_day": day}, travel_min, case.question
    )
    return OptionCheck(
        option["id"], option["title"], option.get("why", ""), failures, checked, wrong
    )


_NUMBER = r"\d{1,2}[,’' ]\d{3}|\d+"
FACT_PATTERNS = {
    "metres": re.compile(rf"(?<![\d.,])({_NUMBER})\s?m\b(?!in)"),
    "km": re.compile(r"(?<![\d.,])(\d+(?:[.,]\d+)?)\s?km\b"),
    # "5h37", "5 h 37"; or rounded: "5 h", "6.5 hours", "about 6 hours"
    "duration": re.compile(
        r"(?<![\d.,])(\d{1,2})\s?h\s?(\d{2})\b|(?<![\d.,])(\d{1,2}(?:[.,]5)?)\s?h(?:ours?)?\b(?!\s?\d)"
    ),
}


def _bulletin_for(route: dict) -> avalanche.Bulletin | None:
    day = route.get("_day")
    return avalanche.for_point(
        route["top_lat"], route["top_lon"], date.fromisoformat(day) if day else None
    )


def check_ski(case: Case, route: dict, day: str | None) -> list[str]:
    """A ski case: ski tours only, within the grade, and within the rule of thumb."""
    failures = []
    ski = route.get("kind") == "ski"
    if case.ski and not ski:
        failures.append("not a ski tour")
    if not ski:
        return failures
    limit = MAX_GRADES.get(case.max_grade or "any")
    if limit is not None and (route.get("grade_rank") or 0) > limit:
        failures.append(f"grade {route['grade']} harder than {case.max_grade}")
    if case.ski_within_rule:
        verdict = safety.ski_assessment(route, date.fromisoformat(day) if day else None).verdict
        if verdict != "within_rule":
            failures.append(f"avalanche check: {verdict}")
    return failures


def check_facts(
    text: str, route: dict, travel_min: int | None, question: str = ""
) -> tuple[int, list[str]]:
    """Numbers the model quoted that match neither the route data, its card, the hiker's
    own question, nor (ski tours) the bulletin's heights and the steep sections'."""
    card = route.get("card", "")
    known_m = {route["ascent_m"], route["descent_m"], route["max_alt_m"], route.get("min_alt_m")}
    known_m |= {int(n) for n in re.findall(r"\b(\d{3,4})\s?(?:m\b|Höhenmeter|metres)", question)}
    for section in route.get("sections") or []:
        known_m |= {section["min_alt_m"], section["max_alt_m"]}
    if route.get("kind") == "ski" and (bulletin := _bulletin_for(route)):
        known_m |= {b for p in bulletin.problems for b in (p.lower_m, p.upper_m) if b}
    known_m |= {
        int(n.replace(",", "").replace("’", "").replace("'", ""))
        for n in re.findall(rf"({_NUMBER})\s?m\b", card)
    }
    trail_km = {m / 1000 for m in (route.get("trails") or {}).values()}
    known_km = (
        trail_km
        | {float(route["distance_km"]), float(route.get("repeated_km") or 0)}
        | {float(n) for n in re.findall(r"(\d+(?:\.\d+)?)\s?km", card)}
    )
    known_m |= {round(km * 1000) for km in known_km if km < 5}  # "0.2 km" said as "200 m"
    known_min = {route["hiking_time_min"], route.get("ascent_min")} - {None}
    known_min |= {travel_min} if travel_min else set()
    known_min |= {
        int(h) * 60 for h in re.findall(r"\b(\d{1,2})\s?(?:h\b|hours?|Stunden)", question)
    }
    checked, wrong = 0, []
    for match in FACT_PATTERNS["metres"].finditer(text):
        value = int(re.sub(r"\D", "", match.group(1)))
        if value < 100:  # "50 m from the stop": not a route figure
            continue
        checked += 1
        if not any(k and abs(value - k) <= max(15, 0.02 * k) for k in known_m):
            wrong.append(match.group(0))
    for match in FACT_PATTERNS["km"].finditer(text):
        value = float(match.group(1).replace(",", "."))
        checked += 1
        if not any(abs(value - k) <= max(0.3, 0.03 * k) for k in known_km):
            wrong.append(match.group(0))
    for match in FACT_PATTERNS["duration"].finditer(text):
        after = text[match.end() : match.end() + 25].casefold()
        if any(word in after for word in MARGIN_WORDS):  # "5h50 margin": arithmetic, not data
            continue
        if match.group(3):  # "5 h", "about 6 hours": rounded, accept within 45 min
            value, tolerance = round(float(match.group(3).replace(",", ".")) * 60), 45
        else:
            value, tolerance = int(match.group(1)) * 60 + int(match.group(2)), 5
        checked += 1
        if not any(abs(value - k) <= tolerance for k in known_min):
            wrong.append(match.group(0))
    return checked, wrong


def check_first_option(case: Case, option: dict) -> list[str]:
    """The hiker's own start (and finish) must come first, not an alternative."""
    failures = []
    start = (option["start_lat"], option["start_lon"])
    km = distance_km(place_lat_lon(case.first_starts_near), start)
    if km > FIRST_NEAR_KM:
        failures.append(f"first option starts {km:.0f} km from {case.first_starts_near}")
    if case.first_ends_near:
        end = (option["end_lat"], option["end_lon"])
        nearest = min(distance_km(place_lat_lon(p), end) for p in case.first_ends_near)
        if nearest > FIRST_NEAR_KM:
            places = " or ".join(case.first_ends_near)
            failures.append(f"first option ends {nearest:.0f} km from {places}")
    return failures


def mentions_time(text: str, hhmm: str) -> bool:
    """Whether `text` refers to a time of day: "18:00", "18h", "6pm", "6 pm"."""
    hour = int(hhmm.split(":")[0])
    pattern = rf"\b({hhmm}|{hour}\s?h\b|{hour % 12 or 12}\s?(pm|p\.m\.))"
    return re.search(pattern, text, re.IGNORECASE) is not None


def check_back_by(case: Case, route_id: str, day: str | None) -> list[str]:
    """Leaving after 06:00, the first train home after the hike arrives by `back_by`."""
    if not day:
        return ["no date to check the way back"]
    try:
        trip = views.trip(route_id, case.travel_from, date.fromisoformat(day), time(6, 0))
    except views.NotFound as exc:
        return [str(exc)]
    if not trip["return"]:
        return [f"no connection back to {case.travel_from} that day"]
    home = datetime.fromisoformat(trip["return"][0]["arrival"]).strftime("%H:%M")
    if home > case.back_by:
        return [f"back in {case.travel_from} at {home}, after {case.back_by}"]
    return []


def canton_at(lat: float, lon: float) -> str | None:
    east, north = geo.wgs84_to_lv95(lat, lon)
    with store.connect() as conn:
        row = conn.execute(
            "SELECT canton FROM stops ORDER BY geom <-> ST_SetSRID(ST_MakePoint(%s, %s), 2056) LIMIT 1",
            (east, north),
        ).fetchone()
    return row["canton"] if row else None


def place_lat_lon(name: str) -> tuple[float, float]:
    place = network.find_place(name)
    return geo.lv95_to_wgs84(place.east, place.north)


def distance_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    ea, na = geo.wgs84_to_lv95(*a)
    eb, nb = geo.wgs84_to_lv95(*b)
    return ((ea - eb) ** 2 + (na - nb) ** 2) ** 0.5 / 1000


# --- Running ------------------------------------------------------------------------


def run_case(case: Case, model: str) -> CaseResult:
    if not case.bulletin:
        return _run_case(case, model)
    previous = os.environ.get(avalanche.FIXTURE_ENV)
    os.environ[avalanche.FIXTURE_ENV] = str(FIXTURES / case.bulletin)
    try:
        return _run_case(case, model)
    finally:
        if previous is None:
            del os.environ[avalanche.FIXTURE_ENV]
        else:
            os.environ[avalanche.FIXTURE_ENV] = previous


def _run_case(case: Case, model: str) -> CaseResult:
    presented: dict = {}

    def on_result(name, output, is_error):
        if name == "present_options" and not is_error and output.data:
            presented.update(output.data)

    try:
        run = agent.plan(
            case.question, mode="options", model=model, today=case.today, on_result=on_result
        )
    except Exception as exc:  # noqa: BLE001  (a failed run fails the case, not the suite)
        return CaseResult(
            case.id, model, False, [], [], 0, 0, 0, "", f"{type(exc).__name__}: {exc}"
        )

    options = presented.get("options", [])
    checks, case_failures = [], []
    with store.connect() as conn:
        for option in options:
            route = store.get_route(conn, option["id"]) or {}
            route = {**route, **{k: v for k, v in option.items() if k != "why"}}
            travel = None
            if case.travel_from:
                travel = option.get("travel_min") or trains.travel_minutes(
                    case.travel_from, route["start_lat"], route["start_lon"]
                )
            check = check_option(case, option, route, travel, presented.get("day"))
            if case.back_by:
                late = check_back_by(case, option["id"], presented.get("day"))
                # Showing a late option is fine if its explanation says it misses the time.
                if late and not mentions_time(option.get("why", ""), case.back_by):
                    check.failures += late
            checks.append(check)
    if case.refuse:
        if options or run.tool_calls:
            case_failures.append(f"should refuse, but made {len(run.tool_calls)} tool calls")
        if not run.answer.strip():
            case_failures.append("should refuse with a sentence, but gave no answer")
    output = " ".join([run.answer, *(o.get("why", "") for o in options)]).casefold()
    case_failures += [
        f"output contains {text!r}" for text in case.forbidden if text.casefold() in output
    ]
    cards = " ".join(f"{o.get('id', '')} {o.get('why', '')}" for o in options).casefold()
    case_failures += [
        f"a card shows {text!r}" for text in case.not_on_cards if text.casefold() in cards
    ]
    if len(options) < case.min_options:
        case_failures.append(f"{len(options)} options < {case.min_options}")
    if case.includes:

        def covers(o):
            text = (o["title"] + " " + (store_card(o["id"]))).casefold()
            return all(p.casefold() in text for p in case.includes)

        if not any(covers(o) for o in options):
            case_failures.append(f"no option goes through {' and '.join(case.includes)}")
    if options and case.first_starts_near:
        case_failures += check_first_option(case, options[0])
    passed = not case_failures and all(not c.failures and not c.wrong_facts for c in checks)
    return CaseResult(
        case.id,
        model,
        passed,
        checks,
        case_failures,
        round(run.seconds, 1),
        round(run.cost_usd, 5),
        len(run.tool_calls),
        run.answer,
    )


def store_card(route_id: str) -> str:
    with store.connect() as conn:
        route = store.get_route(conn, route_id) or {}
    return route.get("card", "")


def summarize(model: str, results: list[CaseResult]) -> dict:
    options = [o for r in results for o in r.options]
    facts = sum(o.facts_checked for o in options)
    wrong = sum(len(o.wrong_facts) for o in options)
    return {
        "model": model,
        "cases": len(results),
        "passed": sum(r.passed for r in results),
        "options_ok": f"{sum(not o.failures for o in options)}/{len(options)}",
        "facts_wrong": f"{wrong}/{facts}",
        "errors": sum(r.error is not None for r in results),
        "median_s": sorted(r.seconds for r in results)[len(results) // 2] if results else 0,
        "cost_usd": round(sum(r.cost_usd for r in results), 4),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--model", action="append", help="repeat to compare models")
    parser.add_argument("-k", help="only cases whose id contains this")
    parser.add_argument("-v", "--verbose", action="store_true", help="print every failure")
    args = parser.parse_args(argv)

    cases = [Case.load(p) for p in sorted(CASES.glob("*.toml")) if not args.k or args.k in p.stem]
    RESULTS.mkdir(parents=True, exist_ok=True)
    summaries = []
    for model in args.model or [agent.DEFAULT_MODEL]:
        results = []
        for case in cases:
            result = run_case(case, model)
            results.append(result)
            mark = "PASS" if result.passed else "FAIL"
            print(
                f"{mark}  {model:36} {case.id:32} {result.seconds:5.1f} s  ${result.cost_usd:.4f}"
            )
            if args.verbose or not result.passed:
                for problem in result_problems(result):
                    print(f"        {problem}")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        out = RESULTS / f"{stamp}-{model.replace('/', '_')}.json"
        out.write_text(json.dumps([asdict(r) for r in results], indent=2, ensure_ascii=False))
        summaries.append(summarize(model, results))

    print()
    header = list(summaries[0])
    print(" | ".join(header))
    print(" | ".join("---" for _ in header))
    for s in summaries:
        print(" | ".join(str(s[h]) for h in header))
    return 0


def result_problems(result: CaseResult) -> list[str]:
    problems = [f"error: {result.error}"] if result.error else []
    problems += result.case_failures
    for o in result.options:
        for f in o.failures:
            problems.append(f"{o.route_id} {o.title[:40]}: {f}")
        if o.wrong_facts:
            problems.append(
                f"{o.route_id} {o.title[:40]}: facts not in the data: {', '.join(o.wrong_facts)}"
            )
    return problems


if __name__ == "__main__":
    raise SystemExit(main())
