from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from hike_planner.web import app as app_module
from hike_planner.web import auth, limits

ENDPOINTS = {
    "authorization_endpoint": "https://auth.example/realms/hikerli/protocol/openid-connect/auth",
    "token_endpoint": "https://auth.example/realms/hikerli/token",
    "userinfo_endpoint": "https://auth.example/realms/hikerli/userinfo",
    "end_session_endpoint": "https://auth.example/realms/hikerli/logout",
}


@pytest.fixture
def signin(monkeypatch):
    """The app with sign-in on, against a pretend Keycloak, and no database."""
    from hike_planner.web import app as web

    monkeypatch.setattr(auth, "ENABLED", True)
    monkeypatch.setattr(auth, "_endpoints", lambda: ENDPOINTS)
    monkeypatch.setattr(limits, "ENABLED", False)
    return TestClient(web.app, base_url="https://hikerli.test")


def test_signed_cookies_resist_tampering_and_expire():
    value = auth.sign({"sub": "a"}, 60)
    assert auth.unsign(value)["sub"] == "a"
    body, _, mac = value.rpartition(".")
    assert auth.unsign(body + "x." + mac) is None
    assert auth.unsign(value[:-1] + ("0" if value[-1] != "0" else "1")) is None
    assert auth.unsign(auth.sign({"sub": "a"}, -1)) is None
    assert auth.unsign(None) is None and auth.unsign("garbage") is None


def test_a_login_only_returns_to_this_site():
    assert auth.safe_next("/#share=abc") == "/#share=abc"
    for bad in ("https://evil.example/", "//evil.example/", "/\\evil.example", "", None):
        assert auth.safe_next(bad) == "/"


def test_login_sends_to_keycloak_with_pkce(signin):
    response = signin.get("/auth/login?next=/%23demo&register=1&lang=fr", follow_redirects=False)
    assert response.status_code == 303
    url = urlparse(response.headers["location"])
    params = parse_qs(url.query)
    assert url.path.endswith("/openid-connect/registrations")  # the sign-up form
    assert params["code_challenge_method"] == ["S256"] and params["ui_locales"] == ["fr"]
    assert params["redirect_uri"] == ["https://hikerli.test/auth/callback"]
    cookie = response.headers["set-cookie"].lower()
    assert "path=/auth" in cookie and "httponly" in cookie and "secure" in cookie
    login = auth.unsign(response.cookies.get(auth.LOGIN_COOKIE))
    assert login["state"] == params["state"][0] and login["next"] == "/#demo"


def test_callback_signs_in_and_goes_back(signin, monkeypatch):
    calls = {}

    def post(url, data, auth, timeout):
        calls["verifier"] = data["code_verifier"]
        return SimpleNamespace(
            status_code=200, json=lambda: {"access_token": "token", "id_token": "id.token.x"}
        )

    def get(url, headers, timeout):
        info = {"sub": "kc-123", "email_verified": True, "given_name": "Ana"}
        return SimpleNamespace(raise_for_status=lambda: SimpleNamespace(json=lambda: info))

    monkeypatch.setattr(auth.httpx, "post", post)
    monkeypatch.setattr(auth.httpx, "get", get)
    start = signin.get("/auth/login?next=/%23demo", follow_redirects=False)
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    back = signin.get(f"/auth/callback?code=c&state={state}", follow_redirects=False)
    assert back.status_code == 303 and back.headers["location"] == "/#demo"
    assert calls["verifier"] == auth.unsign(start.cookies.get(auth.LOGIN_COOKIE))["verifier"]
    session = back.cookies.get(auth.SESSION_COOKIE)
    assert auth.account_from(session) == auth.Account("kc-123", "Ana")
    assert back.cookies.get(auth.ID_TOKEN_COOKIE) == "id.token.x"
    assert (
        "path=/auth" in next(c for c in back.headers.get_list("set-cookie") if "idt" in c).lower()
    )
    out = signin.get("/auth/logout", follow_redirects=False)
    assert "id_token_hint=id.token.x" in out.headers["location"]  # no "Do you want to log out?"
    signin.cookies.set(auth.SESSION_COOKIE, session)
    me = signin.get("/api/quota").json()
    assert me["accounts"] is True and me["account"] == {"name": "Ana"}


def test_a_callback_with_the_wrong_state_is_refused(signin):
    signin.get("/auth/login", follow_redirects=False)
    back = signin.get("/auth/callback?code=c&state=forged", follow_redirects=False)
    assert back.headers["location"] == "/?signin=failed"
    assert auth.SESSION_COOKIE not in back.cookies


def test_without_keycloak_there_is_no_sign_in(monkeypatch):
    from hike_planner.web import app as web

    monkeypatch.setattr(auth, "ENABLED", False)
    monkeypatch.setattr(limits, "ENABLED", False)
    client = TestClient(web.app)
    assert client.get("/auth/login", follow_redirects=False).status_code == 404
    assert client.get("/api/quota").json()["accounts"] is False
    # A session cookie means nothing while sign-in is off.
    assert auth.account_from(auth.session_cookie(auth.Account("x", "X"))) is None


def test_anonymous_visitors_get_a_free_question_then_need_an_account(monkeypatch):
    monkeypatch.setattr(limits, "SIGN_IN", True)
    monkeypatch.setattr(limits, "FREE_QUESTIONS", 1)
    monkeypatch.setattr(limits, "ANONYMOUS_PER_DAY", 20)
    monkeypatch.setattr(limits, "QUESTIONS_PER_DAY", 5)
    anonymous, account = limits.visitor_id("cookie"), limits.account_id("kc-123")
    assert limits._left(anonymous, 0, 0).left == 1
    asked = limits._left(anonymous, 1, 1)
    assert asked.left == 0 and asked.sign_in
    with pytest.raises(limits.SignInRequired):
        limits.check(asked, 0)
    # Clearing cookies gives a new visitor, but the anonymous pool still runs out.
    pool_empty = limits._left(limits.visitor_id("fresh"), 0, 20)
    assert pool_empty.left == 0 and pool_empty.sign_in
    assert limits._left(account, 0, 20).left == 5  # accounts don't share the pool
    used = limits._left(account, 5, 0)
    assert used.left == 0 and not used.sign_in
    with pytest.raises(limits.LimitReached) as error:
        limits.check(used, 0)
    assert not isinstance(error.value, limits.SignInRequired)


def test_without_sign_in_everyone_gets_the_full_allowance(monkeypatch):
    monkeypatch.setattr(limits, "SIGN_IN", False)
    monkeypatch.setattr(limits, "QUESTIONS_PER_DAY", 5)
    assert limits._left(limits.visitor_id("cookie"), 1, 50).left == 4


def test_accounts_are_stored_as_hashes():
    account = limits.account_id("kc-123")
    assert account.startswith("acct:") and "kc-123" not in account
    assert account == limits.account_id("kc-123") != limits.account_id("kc-124")


def test_a_login_from_another_host_moves_to_the_public_one(signin, monkeypatch):
    monkeypatch.setattr(auth, "PUBLIC_URL", "https://hikerli.ch")
    response = signin.get("/auth/login?next=/%23demo&lang=de", follow_redirects=False)
    assert response.headers["location"] == "https://hikerli.ch/auth/login?next=/%23demo&lang=de"
    assert auth.LOGIN_COOKIE not in response.cookies


def test_pages_carry_security_headers(signin):
    response = signin.get("/api/quota")
    csp = response.headers["content-security-policy"]
    assert "script-src 'self' https://cdnjs.cloudflare.com https://cdn.jsdelivr.net;" in csp
    assert "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]
    assert "frame-ancestors 'none'" in csp
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["strict-transport-security"].startswith("max-age=")


def test_the_map_tile_hosts_are_allowed():
    """The style's tiles.json sends MapLibre to numbered hosts; a missing one blanks the map."""
    for i in range(5):
        assert f"https://vectortiles{i}.geo.admin.ch" in app_module.CSP
