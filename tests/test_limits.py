from hike_planner.web import limits


def test_visitor_id_hides_the_address():
    a = limits.visitor_id("203.0.113.7")
    assert a == limits.visitor_id("203.0.113.7")
    assert a != limits.visitor_id("203.0.113.8")
    assert "203" not in a and len(a) == 24


def test_limits_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(limits, "ENABLED", False)
    assert limits.take("anyone").left is None  # no database needed
