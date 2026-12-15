import pytest

from hike_planner.tools import registry


def row(route_id, lat):
    return {
        "id": route_id, "title": f"Route {route_id}", "canton": "GR", "distance_km": 10,
        "ascent_m": 1100, "descent_m": 200, "max_alt_m": 2200, "hiking_time_min": 300,
        "start_lat": lat, "start_lon": 9.5, "end_lat": lat, "end_lon": 9.6,
        "card": "", "source_url": None,
    }  # fmt: skip


def test_routes_too_far_away_are_dropped(monkeypatch):
    rows = [row("a", 46.1), row("b", 46.2), row("c", 46.3)]
    minutes = {46.1: 200, 46.2: 150, 46.3: None}
    searched = {}

    def fake_search(query, filters, limit):
        searched.update(limit=limit, min_ascent=filters.min_ascent_m)
        return rows

    monkeypatch.setattr(registry.search, "search_routes", fake_search)
    monkeypatch.setattr(registry.trains, "travel_minutes", lambda origin, lat, lon: minutes[lat])
    monkeypatch.setattr(registry, "_stop_name", lambda lat, lon: "Stop")

    out = registry.search_routes(
        "big climb", min_ascent_m=1000, travel_from="Zürich", max_travel_hours=3, limit=5
    )

    assert searched == {"limit": registry.TRAVEL_CANDIDATES, "min_ascent": 1000}
    assert [r["id"] for r in out.data["routes"]] == ["b"]
    assert out.data["routes"][0]["travel_min"] == 150
    assert "Travel from Zürich: 2h30" in out.text


def test_trail_mix_is_described_for_the_model():
    assert registry.trails_text({"0": 7200, "1": 15250, "2": 40}) == (
        "Trails: hiking trail (yellow) 7.2 km, mountain trail (red-white) 15.2 km"
    )


def test_distance_filter_rejects_text_in_place_of_numbers():
    import pytest

    from hike_planner.rag import store

    assert "<= 25.0" in store._within("start_lat", "start_lon", 46.6, 7.9, 5)
    with pytest.raises(ValueError):
        store._within("start_lat", "start_lon", "1; DROP TABLE routes", 7.9, 5)


def test_tool_schemas_never_mix_enum_and_type_lists():
    """The API's strict mode rejects {"type": [..., "null"], "enum": [...]}."""

    def walk(node, path):
        if isinstance(node, dict):
            if "enum" in node and isinstance(node.get("type"), list):
                raise AssertionError(f"enum with a type list at {path}")
            for key, value in node.items():
                walk(value, f"{path}.{key}")
        elif isinstance(node, list):
            for i, value in enumerate(node):
                walk(value, f"{path}[{i}]")

    for tool in registry.TOOLS:
        walk(tool["input_schema"], tool["name"])


def test_at_most_16_nullable_parameters_across_tools():
    """The API's strict mode allows at most 16 union-typed parameters per request."""
    count = sum(
        isinstance(spec.get("type"), list) or "anyOf" in spec
        for tool in registry.TOOLS
        for spec in tool["input_schema"]["properties"].values()
    )
    assert count <= 16, count


def test_the_reason_shown_on_a_card_is_plain_text():
    planted = (
        "Great views! <img src=x onerror=alert(1)> See https://evil.example/x and **bold**\n\nnow"
    )
    assert registry.plain(planted) == "Great views! img src=x onerror=alert(1) See and bold now"
    assert len(registry.plain("a" * 5000)) == registry.WHY_MAX_CHARS


def test_tool_arguments_out_of_bounds_are_refused_before_the_tool_runs(monkeypatch):
    monkeypatch.setattr(registry.network, "plan", lambda *a: pytest.fail("the tool ran"))
    for arguments, word in [
        ({"places": ["Wengen"] * 9, "max_trail": "hiking"}, "too many"),
        ({"places": ["x" * 300, "Mürren"], "max_trail": "hiking"}, "too long"),
    ]:
        output, is_error = registry.run_tool("plan_custom_route", arguments)
        assert is_error and word in output.text
    assert "between 0 and 10" in registry.out_of_bounds({"hours": 40, "via": None})
    assert (
        registry.out_of_bounds({"hours": 4, "via": ["Oeschinensee"], "start": "Kandersteg"}) is None
    )


def test_empty_place_fields_spelled_out_by_the_model_mean_empty():
    assert [registry._blank(x) for x in ('""', "null", " None ", "''", "Davos")] == [
        "",
        "",
        "",
        "",
        "Davos",
    ]
