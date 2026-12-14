"""Sign-in with Keycloak (OpenID Connect, authorization code with PKCE).

Signing in is only needed to keep asking questions: the map, the trails, shared hikes and
the demo stay public. Without HIKE_OIDC_ISSUER the app has no sign-in at all and every
visitor is limited by an anonymous cookie, as before (handy for local development).

    HIKE_OIDC_ISSUER         https://auth.hikerli.ch/realms/hikerli
    HIKE_OIDC_CLIENT_ID      hikerli
    HIKE_OIDC_CLIENT_SECRET  from Vault
    HIKE_SESSION_KEY         signs the session cookie, from Vault
    HIKE_PUBLIC_URL          https://hikerli.ch: where Keycloak sends people back to

The session cookie holds only the account's id and display name, signed, never a token:
cookies must stay small behind the cluster's router.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass
from functools import cache
from urllib.parse import urlencode

import httpx

ISSUER = os.getenv("HIKE_OIDC_ISSUER", "").rstrip("/")
CLIENT_ID = os.getenv("HIKE_OIDC_CLIENT_ID", "hikerli")
CLIENT_SECRET = os.getenv("HIKE_OIDC_CLIENT_SECRET", "")
PUBLIC_URL = os.getenv("HIKE_PUBLIC_URL", "").rstrip("/")
ENABLED = bool(ISSUER)
_KEY = os.getenv("HIKE_SESSION_KEY", "").encode() or secrets.token_bytes(32)

SESSION_COOKIE = "hikerli_session"
LOGIN_COOKIE = "hikerli_login"  # state and PKCE verifier, for the few minutes of a login
# Keycloak's ID token, sent back when signing out so Keycloak needn't ask "Do you want to log
# out?". Only ever sent to /auth, and never read by the app.
ID_TOKEN_COOKIE = "hikerli_idt"
SESSION_DAYS = 30
LOGIN_MINUTES = 15


@dataclass(frozen=True)
class Account:
    id: str  # Keycloak's subject: stable, and not an email address
    name: str


class SignInFailed(Exception):
    """The login came back wrong: expired, tampered with, or refused by Keycloak."""


# ---------- signed cookies ----------


def sign(data: dict, max_age_s: int) -> str:
    body = (
        base64.urlsafe_b64encode(
            json.dumps(
                {**data, "exp": int(time.time()) + max_age_s}, separators=(",", ":")
            ).encode()
        )
        .decode()
        .rstrip("=")
    )  # no padding: a "=" would make the cookie quoted
    return f"{body}.{_mac(body)}"


def unsign(value: str | None) -> dict | None:
    """The cookie's data, or None if it is missing, tampered with or expired."""
    body, _, mac = (value or "").rpartition(".")
    if not body or not hmac.compare_digest(mac, _mac(body)):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("exp"), int):
        return None
    return data if data["exp"] > time.time() else None


def _mac(body: str) -> str:
    return hmac.new(_KEY, body.encode(), hashlib.sha256).hexdigest()[:43]


def session_cookie(account: Account) -> str:
    return sign({"sub": account.id, "name": account.name}, SESSION_DAYS * 86400)


def account_from(cookie: str | None) -> Account | None:
    data = unsign(cookie) if ENABLED else None
    return Account(data["sub"], data.get("name", "")) if data and data.get("sub") else None


# ---------- the login flow ----------


@cache
def _endpoints() -> dict:
    response = httpx.get(f"{ISSUER}/.well-known/openid-configuration", timeout=10)
    return response.raise_for_status().json()


def safe_next(path: str | None) -> str:
    """Only paths on this site: a login must not send people elsewhere afterwards."""
    if not path or not path.startswith("/") or path.startswith("//") or "\\" in path:
        return "/"
    return path


LANGS = ("en", "de", "fr", "it")


def login_redirect(
    base_url: str, next_path: str, *, register: bool = False, lang: str = "en"
) -> tuple[str, str]:
    """Keycloak's sign-in (or sign-up) page, and the cookie that remembers this login."""
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )
    params = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": redirect_uri(base_url),
        "scope": "openid email profile",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "ui_locales": lang if lang in LANGS else "en",  # Keycloak speaks the page's language
    }
    cookie = sign(
        {"state": state, "verifier": verifier, "next": safe_next(next_path)}, LOGIN_MINUTES * 60
    )
    url = _endpoints()["authorization_endpoint"]
    if register:  # Keycloak's sign-up form, which then continues like a sign-in
        url = url.replace("/openid-connect/auth", "/openid-connect/registrations")
    return f"{url}?{urlencode(params)}", cookie


def finish_login(
    base_url: str, code: str, state: str, cookie: str | None
) -> tuple[Account, str, str]:
    """Trade the code for the account; returns it with the page to go back to and the ID
    token (for signing out)."""
    login = unsign(cookie)
    if not login or not hmac.compare_digest(login["state"], state or ""):
        raise SignInFailed("The sign-in expired or came from elsewhere.")
    endpoints = _endpoints()
    tokens = httpx.post(
        endpoints["token_endpoint"],
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri(base_url),
            "code_verifier": login["verifier"],
        },
        auth=(CLIENT_ID, CLIENT_SECRET),
        timeout=10,
    )
    if tokens.status_code != 200:
        raise SignInFailed(f"Keycloak refused the code ({tokens.status_code}).")
    # Straight from Keycloak over TLS, with the client's secret: no need to check signatures.
    info = (
        httpx.get(
            endpoints["userinfo_endpoint"],
            headers={"Authorization": f"Bearer {tokens.json()['access_token']}"},
            timeout=10,
        )
        .raise_for_status()
        .json()
    )
    if not info.get("email_verified"):
        raise SignInFailed("The email address is not verified yet.")
    name = info.get("given_name") or info.get("preferred_username") or ""
    return Account(info["sub"], name[:40]), login["next"], tokens.json().get("id_token", "")


def logout_url(base_url: str, id_token: str | None = None) -> str:
    """Keycloak's sign-out, which then brings people back to the start page."""
    params = {"client_id": CLIENT_ID, "post_logout_redirect_uri": f"{public(base_url)}/"}
    if id_token:
        params["id_token_hint"] = id_token
    return f"{_endpoints()['end_session_endpoint']}?{urlencode(params)}"


def public(base_url: str) -> str:
    return PUBLIC_URL or base_url.rstrip("/")


def redirect_uri(base_url: str) -> str:
    return f"{public(base_url)}/auth/callback"
