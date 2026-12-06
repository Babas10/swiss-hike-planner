"""Shared HTTP client with a small on-disk cache, so ingestion can be re-run cheaply."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any

import httpx

from hike_planner.config import CACHE_DIR, USER_AGENT

_client = httpx.Client(
    headers={"User-Agent": USER_AGENT},
    timeout=httpx.Timeout(60.0),
    follow_redirects=True,
)


def cached_json(
    namespace: str,
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    retries: int = 5,
    pause_s: float = 0.0,
    max_age_s: float | None = None,
) -> Any:
    """GET/POST `url` and return its JSON, caching the response under data/raw/<namespace>/.

    Cached responses are reused forever unless `max_age_s` is given.
    """
    key = hashlib.sha256(
        json.dumps([method, url, params, data], sort_keys=True).encode()
    ).hexdigest()
    path = CACHE_DIR / namespace / f"{key[:32]}.json"
    if path.exists() and (max_age_s is None or time.time() - path.stat().st_mtime < max_age_s):
        return json.loads(path.read_text())

    for attempt in range(retries):
        try:
            response = _client.request(method, url, params=params, data=data)
            if response.status_code in (429, 502, 503, 504):
                raise httpx.HTTPStatusError(
                    "retryable", request=response.request, response=response
                )
            response.raise_for_status()
            break
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            if attempt == retries - 1:
                raise
            time.sleep(_backoff_s(exc, attempt))

    payload = response.json()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))
    if pause_s:
        time.sleep(pause_s)  # be polite to shared public services
    return payload


def _backoff_s(exc: Exception, attempt: int) -> float:
    """Honour the server's Retry-After when given, else 5, 10, 20, 40 s."""
    if isinstance(exc, httpx.HTTPStatusError):
        retry_after = exc.response.headers.get("retry-after", "")
        if retry_after.isdigit():
            return min(float(retry_after), 120.0)
    return 5.0 * 2**attempt
