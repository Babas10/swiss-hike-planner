from hike_planner.web import limits


def test_visitor_id_hides_the_address():
    a = limits.visitor_id("203.0.113.7")
    assert a == limits.visitor_id("203.0.113.7")
    assert a != limits.visitor_id("203.0.113.8")
    assert "203" not in a and len(a) == 24


def test_limits_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(limits, "ENABLED", False)
    assert limits.take("anyone").left is None  # no database needed


def test_visitors_get_a_cookie_and_need_it_to_ask(monkeypatch):
    from fastapi.testclient import TestClient

    from hike_planner.web import app as web

    monkeypatch.setattr(limits, "ENABLED", False)
    client = TestClient(web.app)
    question = {"question": "A hike"}
    assert client.post("/api/options", json=question).status_code == 400  # no cookie yet
    first = client.get("/api/quota")
    token = first.cookies.get(web.VISITOR_COOKIE)
    assert token and "httponly" in first.headers["set-cookie"].lower()
    assert web.VISITOR_COOKIE not in client.get("/api/quota").headers.get("set-cookie", "")


def test_health_check_needs_nothing():
    from fastapi.testclient import TestClient

    from hike_planner.web import app as web

    assert TestClient(web.app).get("/healthz").json() == {"ok": True}
