import pytest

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


def test_limit_message_thanks_the_visitor(monkeypatch):
    monkeypatch.setattr(limits, "QUESTIONS_PER_DAY", 5)
    message = limits.visitor_limit_message()
    assert message.startswith("Thank you for using Hikerli!") and "5 questions" in message


def test_quiet_streams_get_keep_alives(monkeypatch):
    """A slow agent must not leave the stream silent long enough for a proxy to cut it."""
    import time
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from hike_planner.web import app as web

    def slow_plan(question, **kwargs):
        time.sleep(0.3)
        return SimpleNamespace(
            flags=[],
            answer="done",
            stop_reason="end_turn",
            trace_id=None,
            cost_usd=0.0,
            model="m",
            tool_calls=[],
            seconds=0.3,
            input_tokens=0,
            cache_read_tokens=0,
            cache_write_tokens=0,
            output_tokens=0,
        )

    monkeypatch.setattr(limits, "ENABLED", False)
    monkeypatch.setattr(web, "HEARTBEAT_S", 0.05)
    monkeypatch.setattr(web.agent, "plan", slow_plan)
    client = TestClient(web.app)
    client.get("/api/quota")
    body = client.post("/api/options", json={"question": "A hike"}).text
    assert body.count(": keep-alive") >= 2
    assert body.rstrip().splitlines()[-2] == "event: done"
    assert "cost_usd" not in body and '"model"' not in body  # the page never sees them


def test_a_visitor_flagged_too_often_is_paused_for_the_day():
    limits.check(limits.Quota(3), 0, flagged=limits.FLAGS_PER_DAY - 1)
    with pytest.raises(limits.LimitReached, match="paused"):
        limits.check(limits.Quota(3), 0, flagged=limits.FLAGS_PER_DAY)
