"""Microsoft Graph app-only (client-credentials) auth - shared by any jems provider talking to Graph, same "genuinely shared, no single tool owns it" category as this folder's own http_retry.py."""

from __future__ import annotations

import os
import sys
import logging
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from http_retry import call_with_retry, DEFAULT_TIMEOUT  # noqa: E402

import requests

_log = logging.getLogger(__name__)


def request_with_refresh(
    acquire_token: Callable[[], str],
    token: Optional[str],
    send: Callable[[str], requests.Response],
    *,
    retryable_statuses: Optional[Sequence[int]] = None,
) -> Tuple[requests.Response, str]:
    """Send through shared transient retries and refresh once only for
    Graph's explicit InvalidAuthenticationToken response.

    `retryable_statuses` narrows the statuses that are retried, for a write
    that must not be repeated after a 5xx whose outcome is unknown (a Teams
    post retries only on 429). The default is `call_with_retry`'s own."""
    retry = {} if retryable_statuses is None else {"retryable_statuses": tuple(retryable_statuses)}
    if token is None:
        token = acquire_token()
    response = call_with_retry(lambda: send(token), **retry)
    if response.status_code != 401:
        return response, token

    try:
        body = response.json()
    except ValueError:
        body = {}
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict) or error.get("code") != "InvalidAuthenticationToken":
        return response, token

    token = acquire_token()
    return call_with_retry(lambda: send(token), **retry), token


class GraphAuth:
    """Microsoft Graph app-only (client-credentials) token acquisition.

    `scopes` defaults to Graph. Another Microsoft API reached by the same
    app identity passes its own `.default` scope (Power BI:
    `https://analysis.windows.net/powerbi/api/.default`)."""

    def __init__(self, tenant_id: str, client_id: str, client_secret: str,
                 scopes: Optional[list] = None):
        self.tenant_id = tenant_id
        self.client_id = client_id
        self.client_secret = client_secret
        self.authority = f"https://login.microsoftonline.com/{tenant_id}"
        self.scopes = list(scopes) if scopes else ["https://graph.microsoft.com/.default"]

    def token(self) -> str:
        """Acquire a Graph app-only token through the documented OAuth endpoint.
        The explicit HTTP request is intentional: MSAL's internal network call
        did not reliably honor the configured timeout on a slow connection, so
        the migration could appear hung before its first SharePoint request.
        This request uses the same shared timeout and retry policy as Graph API
        calls."""
        if os.environ.get("JEMS_GRAPH_DEBUG") == "1":
            _log.warning("[graph-debug] acquiring Graph token for tenant %s", self.tenant_id)
        endpoint = f"{self.authority}/oauth2/v2.0/token"
        res = call_with_retry(
            lambda: requests.post(
                endpoint,
                data={
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "scope": " ".join(self.scopes),
                    "grant_type": "client_credentials",
                },
                timeout=DEFAULT_TIMEOUT,
            )
        )
        try:
            body: Dict[str, Any] = res.json()
        except ValueError:
            body = {}
        if not res.ok:
            raise RuntimeError(
                f"Token request failed ({res.status_code}): "
                f"{body.get('error_description') or res.text[:800]}")
        if "access_token" in body:
            if os.environ.get("JEMS_GRAPH_DEBUG") == "1":
                _log.warning("[graph-debug] Graph token acquired")
            return body["access_token"]
        raise RuntimeError(f"Token error: {body.get('error_description', body)}")
