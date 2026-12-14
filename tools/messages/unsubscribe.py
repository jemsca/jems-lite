"""Pure List-Unsubscribe header parsing (RFC 2369 + RFC 8058's one-click
extension) - no I/O, no provider dependency, so every #messages provider
(outlook_client.py, gmail_messages_client.py) can share one parser instead
of each re-implementing the same header syntax."""

from __future__ import annotations

import ipaddress
import http.client
import re
import socket
import ssl
from html.parser import HTMLParser
from typing import Optional, TypedDict
from urllib.parse import urlsplit, urlunsplit


class UnsubscribeInfo(TypedDict):
    mailto: Optional[str]
    url: Optional[str]
    one_click: bool


def parse_list_unsubscribe(
    list_unsubscribe: Optional[str], list_unsubscribe_post: Optional[str] = None,
) -> UnsubscribeInfo:
    """`list_unsubscribe` is the raw header value, e.g.
    '<mailto:x@example.com>, <https://example.com/unsub?id=1>'. `one_click` is
    only ever true per RFC 8058: an https URL present AND a sibling
    List-Unsubscribe-Post header whose value is the literal
    'List-Unsubscribe=One-Click' - its presence is what tells a sender
    "POSTing to that URL with no further confirmation page is safe",
    distinguishing it from a plain link a human still has to click through."""
    mailto: Optional[str] = None
    url: Optional[str] = None
    for target in re.findall(r"<([^>]+)>", list_unsubscribe or ""):
        stripped = target.strip()
        if stripped.lower().startswith("mailto:") and mailto is None:
            mailto = stripped
        elif stripped.lower().startswith("https://") and not (url or "").lower().startswith("https://"):
            url = stripped  # first https wins; https replaces an earlier http
        elif stripped.lower().startswith("http://") and url is None:
            url = stripped
    one_click = (
        bool(url)
        and url.lower().startswith("https://")
        and "list-unsubscribe=one-click" in (list_unsubscribe_post or "").lower()
    )
    return {"mailto": mailto, "url": url, "one_click": one_click}


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, hostname: str, address: str):
        super().__init__(hostname, port=443, timeout=15, context=ssl.create_default_context())
        self._address = address

    def connect(self) -> None:
        sock = socket.create_connection((self._address, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            sock.close()
            raise


def perform_one_click_unsubscribe(url: str) -> None:
    """POST to a confirmed RFC 8058 one-click endpoint.

    Only direct HTTPS requests to public hosts on the default port are
    allowed. Redirects are rejected so an email-provided URL cannot redirect
    the request to a different host. This operation is intentionally
    one-shot: callers must not retry after a timeout because the endpoint
    may already have processed the request.
    """
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        port = parsed.port
    except (AttributeError, ValueError) as error:
        raise ValueError("The one-click unsubscribe URL is invalid.") from error
    if (
        parsed.scheme.lower() != "https"
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
    ):
        raise ValueError("The one-click unsubscribe URL must be a public HTTPS URL on port 443.")

    try:
        addresses = [
            ipaddress.ip_address(result[4][0])
            for result in socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
        ]
    except (OSError, ValueError) as error:
        raise ValueError("The one-click unsubscribe host could not be resolved safely.") from error
    if not addresses or any(not address.is_global for address in addresses):
        raise ValueError("The one-click unsubscribe host must resolve only to public IP addresses.")

    path = urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
    connection = _PinnedHTTPSConnection(hostname, str(addresses[0]))
    try:
        connection.request(
            "POST", path, body=b"List-Unsubscribe=One-Click",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "jems-messages/1.0",
            },
        )
        response = connection.getresponse()
        if not 200 <= response.status < 300:
            raise RuntimeError("The one-click unsubscribe endpoint returned a non-success status.")
    except OSError as error:
        raise RuntimeError("The one-click unsubscribe request failed or timed out; its outcome may be unknown.") from None
    finally:
        connection.close()


class _UnsubscribeAnchorParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links = []
        self._anchor_href: Optional[str] = None
        self._anchor_text = []
        self._text_seen = ""

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag.lower() == "a":
            self._anchor_href = dict(attrs).get("href")
            self._anchor_text = []

    def handle_data(self, data: str) -> None:
        self._text_seen += data
        if self._anchor_href is not None:
            self._anchor_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() != "a" or self._anchor_href is None:
            return
        href = self._anchor_href.strip()
        text = " ".join(self._anchor_text).casefold()
        context = self._text_seen[-400:].casefold()
        if (
            _valid_unsubscribe_target(href)
            and (_UNSUBSCRIBE_TERMS.search(text) or _UNSUBSCRIBE_TERMS.search(context)
                 or _UNSUBSCRIBE_URL_RE.search(href))
        ):
            self.links.append(href)
        self._anchor_href = None
        self._anchor_text = []


class _BodyHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts = []
        self._anchor_href: Optional[str] = None

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag.lower() == "a":
            self._anchor_href = dict(attrs).get("href")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() != "a":
            return
        if _valid_unsubscribe_target(self._anchor_href or ""):
            self.parts.append(f" {self._anchor_href}")
        self._anchor_href = None


def html_to_text(body: str) -> str:
    """Convert HTML to readable text while retaining safe anchor targets."""
    parser = _BodyHTMLParser()
    parser.feed(body)
    parser.close()
    return re.sub(r"\s+", " ", " ".join(parser.parts)).strip()


_UNSUBSCRIBE_TERMS = re.compile(
    r"\b(?:unsubscrib(?:e|ing)|opt[\s-]*out|email preferences|manage preferences|"
    r"remove me from|stop receiving|no longer (?:wish|want)|manage (?:your )?subscription)\b",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"(?i)\b(?:https?://|mailto:)[^\s<>\"']+")
_UNSUBSCRIBE_URL_RE = re.compile(
    r"(?i)(?:unsubscribe|opt[\s_-]*out|email[\s_-]*preferences|manage[\s_-]*preferences)"
)


def _valid_unsubscribe_target(target: str) -> bool:
    return target.lower().startswith(("https://", "http://", "mailto:"))


def find_unsubscribe_link(body: str) -> Optional[str]:
    """Find a human-facing unsubscribe link in message body text or HTML.

    Prefer explicit unsubscribe anchors and URLs whose path identifies the
    action. Plain-text URL lists are accepted only when an unsubscribe term
    appears nearby, avoiding unrelated links from the same message.
    """
    if not isinstance(body, str) or not body.strip():
        return None

    parser = _UnsubscribeAnchorParser()
    parser.feed(body)
    parser.close()
    if parser.links:
        return parser.links[0]

    for match in _URL_RE.finditer(body):
        target = match.group(0).rstrip(".,;:!?)\"]}")
        if _UNSUBSCRIBE_URL_RE.search(target):
            return target
        nearby = body[max(0, match.start() - 120):match.end() + 120]
        if _UNSUBSCRIBE_TERMS.search(nearby):
            return target
    return None
