"""Shared bounded synchronous HTTP client for engine inference endpoints."""
from __future__ import annotations

import atexit
from threading import Lock
from typing import Any

import httpx

_DEFAULT_HTTPX_POST = httpx.post
_CLIENT_LOCK = Lock()
_CLIENT: httpx.Client | None = None
_LIMITS = httpx.Limits(
    max_connections=32,
    max_keepalive_connections=16,
    keepalive_expiry=30.0,
)


def _shared_client() -> httpx.Client:
    global _CLIENT
    with _CLIENT_LOCK:
        if _CLIENT is None or _CLIENT.is_closed:
            _CLIENT = httpx.Client(limits=_LIMITS)
        return _CLIENT


def post(
    url: str,
    *,
    json: Any,
    headers: dict[str, str],
    timeout: float,
) -> httpx.Response:
    """POST using one shared connection/TLS pool, respecting httpx.post monkeypatches."""
    if httpx.post is not _DEFAULT_HTTPX_POST:
        return httpx.post(url, json=json, headers=headers, timeout=timeout)
    return _shared_client().post(url, json=json, headers=headers, timeout=timeout)


def close_shared_client() -> None:
    """Close and discard the shared engine HTTP client."""
    global _CLIENT
    with _CLIENT_LOCK:
        client = _CLIENT
        _CLIENT = None
    if client is not None and not client.is_closed:
        client.close()


atexit.register(close_shared_client)
