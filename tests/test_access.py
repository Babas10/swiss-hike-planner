from hike_planner.tools.trains import Stop
from hike_planner.web import views


def _near(distance_m):
    return lambda lat, lon, limit=1: [Stop("8500001", "Near stop", distance_m)]


def test_a_stop_at_the_trailhead_is_used_directly(monkeypatch):
    monkeypatch.setattr(views.trains, "nearest_stops", _near(120))
    monkeypatch.setattr(views.access, "access_stop", lambda *a, **k: 1 / 0)  # not called
    stop = views.stop_for(46.6, 7.9, to_hike=True)
    assert stop["name"] == "Near stop" and stop["walk_min"] == 2 and stop["path"] == []


def test_a_far_stop_is_replaced_by_the_quickest_walk(monkeypatch):
    monkeypatch.setattr(views.trains, "nearest_stops", _near(3500))
    walk = {
        "id": "8500002",
        "name": "Valley stop",
        "walk_min": 70,
        "path": [[46.6, 7.9], [46.61, 7.91]],
    }
    monkeypatch.setattr(views.access, "access_stop", lambda lat, lon, to_hike: walk)
    assert views.stop_for(46.6, 7.9, to_hike=False) is walk


def test_without_a_trail_answer_the_nearest_stop_is_kept(monkeypatch):
    monkeypatch.setattr(views.trains, "nearest_stops", _near(3500))
    monkeypatch.setattr(views.access, "access_stop", lambda *a, **k: None)
    stop = views.stop_for(46.6, 7.9, to_hike=True)
    assert stop["name"] == "Near stop" and stop["walk_min"] is None
