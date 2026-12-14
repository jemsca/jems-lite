"""Generic retry/timeout wrapper for Microsoft Graph HTTP calls - shared by any jems provider talking to Graph (jems-tables' sharepoint-lists, jems-messages' outlook, and any future Graph-based provider: Outlook Calendar, OneDrive, Teams, ...)."""

from __future__ import annotations

import time
import os
import logging
from collections.abc import Mapping
from typing import Callable, Optional, Sequence

import requests

DEFAULT_TIMEOUT = (10, 60)  # (connect, read) seconds - matches the client's own
DEFAULT_RETRYABLE_STATUSES = (429, 500, 502, 503, 504)
DEFAULT_ATTEMPTS = 6  # up to ~62s of backoff total - same tuning throughout
MAX_RETRY_AFTER = 120  # seconds; caps a server-sent Retry-After wait
_log = logging.getLogger(__name__)


def _debug(message: str, *args) -> None:
    if os.environ.get("JEMS_GRAPH_DEBUG") == "1":
        _log.warning("[graph-debug] " + message, *args)


def _retry_after_seconds(result, cap: float = MAX_RETRY_AFTER) -> Optional[float]:
    """The wait a throttled response asks for in its `Retry-After` header
    (Graph sends it with 429 and some 503 responses), capped at `cap`.
    None when the header is absent or not a number of seconds (an HTTP date
    is not used by Graph and falls back to the normal backoff)."""
    headers = getattr(result, "headers", None)
    if not isinstance(headers, Mapping):
        return None
    value = headers.get("Retry-After")
    if value is None:
        return None
    try:
        seconds = float(str(value).strip())
    except ValueError:
        return None
    if seconds < 0:
        return None
    return min(seconds, cap)


def call_with_retry(make_request: Callable[[], "requests.Response"], *,
                     attempts: int = DEFAULT_ATTEMPTS,
                     retryable_statuses: Sequence[int] = DEFAULT_RETRYABLE_STATUSES) -> "requests.Response":
    """Calls `make_request()` (a zero-arg callable that performs one HTTP
    request and returns the Response - typically a lambda wrapping
    `session.request(...)` with `timeout` already defaulted via
    `with_default_timeout`/`DEFAULT_TIMEOUT`), retrying with exponential
    backoff (`2 * 2**attempt` seconds) on:
      - `requests.exceptions.ConnectionError` (a reset/refused connection)
      - a response whose status is in `retryable_statuses` (429/5xx by default);
        when that response carries a numeric `Retry-After` header, the wait
        is that many seconds (capped at MAX_RETRY_AFTER) instead of the
        backoff, as Graph's throttling guidance asks

    Returns the final result as-is - including a non-2xx Response if the last
    attempt still failed; this function only handles TRANSIENT-failure
    retrying, not response validation (401 handling, raising on a real 4xx,
    etc. stay the caller's own job, same as before this extraction).

    `make_request` doesn't have to return a `requests.Response` - status is
    read via `getattr(result, "status_code", None)`, so a callable wrapping
    something else (e.g. MSAL's `acquire_token_for_client`, which returns a
    plain dict with no `.status_code`) works too: it just never matches
    `retryable_statuses` (pass `retryable_statuses=()` to make that explicit
    when status-based retry doesn't apply at all - only ConnectionError
    retry does, in that case).

    Raises RuntimeError if every attempt raised a connection or timeout error
    (never returned a result to hand back)."""
    last_exc = None
    for attempt in range(attempts):
        _debug("request attempt %d/%d", attempt + 1, attempts)
        try:
            result = make_request()
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            last_exc = e
            _debug("connection error on attempt %d/%d: %s", attempt + 1, attempts, e)
            if attempt < attempts - 1:
                _debug("retrying after %s seconds", 2 * (2 ** attempt))
                time.sleep(2 * (2 ** attempt))
            continue
        status = getattr(result, "status_code", None)
        if status in retryable_statuses and attempt < attempts - 1:
            delay = _retry_after_seconds(result)
            if delay is None:
                delay = 2 * (2 ** attempt)
            _debug("retryable HTTP status %s; retrying after %s seconds", status, delay)
            time.sleep(delay)
            continue
        _debug("request completed with status %s", status)
        return result
    raise RuntimeError(f"Request failed after {attempts} attempts: {last_exc}")


def with_default_timeout(kwargs: dict, timeout=DEFAULT_TIMEOUT) -> dict:
    """Mutates and returns `kwargs`, setting `timeout` if the caller didn't
    already supply one. Small enough to inline, but named/shared so every
    Graph provider's own `_req` applies it the same way rather than each
    remembering (or forgetting, as happened here) to set one."""
    kwargs.setdefault("timeout", timeout)
    return kwargs
