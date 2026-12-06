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
