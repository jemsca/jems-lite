"""teams_client.py - #messages' Microsoft Teams provider.

Posts to and reads Teams channel and chat messages. One instance runs in
one of three modes, because Microsoft Graph splits what an app may do by
who is signed in:

- `workflow_webhook`: post only, to the channel or chat a Teams Workflows
  (Power Automate) flow is bound to, through the flow's "When a Teams
  webhook request is received" URL. No Graph token. The URL carries its
  own signature, so it is a secret, named by `webhook_url_env`. Office 365
  connector incoming webhooks are retired [verify]; Workflows is their
  replacement. Messages appear as the Workflows (Flow bot) identity.
- `graph_delegated`: read and post as the signed-in person, through
  Graph's `ChannelMessage.Send` and `ChatMessage.Send` (delegated only:
  Graph allows application sends only for migration imports [verify]).
  Uses the device-code sign-in and Windows-protected token cache that
  OneNote, Planner, and #contacts use, so it runs on Windows only for now.
- `graph_app`: read only, app-only (client secret), through
  `ChannelMessage.Read.All` and `Chat.Read.All`. Those are protected Teams
  APIs: besides admin consent, the tenant may need Microsoft's approval
  (https://aka.ms/teamsgraph/requestaccess) before the calls return data
  [verify].

Callers never pass raw team, channel, or chat ids: the instance names its
`targets` (`{"general": {"kind": "channel", "team_id": ..., "channel_id":
...}}`), and a request names a target. A message id returned by this
provider is `<target>/<graph message id>`, so `get_message` knows where to
look, the same way IMAP and Zoho ids carry their folder.

Writes: a post is retried only when the service said it did not take it
(HTTP 429, or a connect timeout before anything was sent). Any other
transport failure raises `TeamsOutcomeUnknown` and is never retried, so a
reviewed post is not sent twice. Reads retry like every other Graph call
(`shared/auth/http_retry.py`). Errors from the webhook never include its
URL.

Not yet run against a live tenant: Graph and Workflows behaviour marked
[verify] in the README comes from Microsoft's documentation."""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sys
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote, urlsplit

import requests


def _find_jems_root(start: str) -> str:
    current = start
    while True:
        if os.path.isfile(os.path.join(current, "requests", "manifest.json")):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            raise RuntimeError("could not locate jems monorepo root")
        current = parent


JEMS_ROOT = _find_jems_root(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(JEMS_ROOT, "shared", "auth"))
from graph_auth import GraphAuth, request_with_refresh  # noqa: E402
from http_retry import call_with_retry, with_default_timeout  # noqa: E402

sys.path.insert(0, JEMS_ROOT)
from shared.config import connector_loader  # noqa: E402

__all__ = [
    "MODES", "TeamsClient", "TeamsError", "TeamsMessage", "TeamsOutcomeUnknown",
    "TeamsTarget", "build_client_for_instance", "build_post", "parse_targets",
]

GRAPH = "https://graph.microsoft.com/v1.0"
MODES = ("workflow_webhook", "graph_delegated", "graph_app")
PAGE_SIZE = 50  # Graph's maximum $top for channel and chat messages [verify]
MAX_PAGES = 200  # a runaway nextLink loop stops here
MAX_TOP = 500
# Teams rejects a message much over about 28 KB, including the card [verify].
MAX_PAYLOAD_BYTES = 28 * 1024
MAX_MENTIONS = 20
ADAPTIVE_CARD = "application/vnd.microsoft.card.adaptive"
CARD_VERSION = "1.4"  # rendered by Teams desktop, web, and mobile [verify]
# Workflows webhook URLs live on these hosts [verify]. An instance can widen
# the list with `webhook_hosts`, so a mistyped secret cannot send a post
# (and the report in it) to some other server.
DEFAULT_WEBHOOK_HOSTS = (".logic.azure.com", ".api.powerplatform.com")
_TARGET_RE = re.compile(r"^[a-z][a-z0-9_-]*$")

_SCOPE = "https://graph.microsoft.com/"
_DELEGATED_CHANNEL_READ = _SCOPE + "ChannelMessage.Read.All"
_DELEGATED_CHAT_READ = _SCOPE + "Chat.Read"
_DELEGATED_CHANNEL_SEND = _SCOPE + "ChannelMessage.Send"
_DELEGATED_CHAT_SEND = _SCOPE + "ChatMessage.Send"

_CAPABILITIES = {
    "workflow_webhook": frozenset({"post_message", "adaptive_card"}),
    "graph_delegated": frozenset({"list", "get", "get_body", "post_message", "mentions", "adaptive_card"}),
    "graph_app": frozenset({"list", "get", "get_body"}),
}


class TeamsError(Exception):
    """A refused or failed Teams call, with its HTTP status and Graph code."""

    def __init__(self, message: str, status: Optional[int] = None, code: str = ""):
        self.status = status
        self.code = code
        super().__init__(message)


class TeamsOutcomeUnknown(TeamsError):
    """The post may or may not have reached Teams; check before retrying."""


@dataclass(frozen=True)
class TeamsTarget:
    name: str
    kind: str  # "channel" or "chat"
    team_id: str = ""
    channel_id: str = ""
    chat_id: str = ""


@dataclass
class TeamsMessage:
    """Duck-types the metadata contract `mail_ops.message_to_dict()` reads.

    Teams has no email addresses on a message: `from_address` is the
    sender's Entra user id, and `to_addresses`/`cc_addresses` are empty.
    Teams has no per-message read state through Graph, so `is_read` is
    always true [verify]."""

    id: str
    target: str
    subject: str = ""
    from_name: str = ""
    from_address: str = ""
    received_at: str = ""
    is_read: bool = True
    conversation_id: str = ""
    web_link: str = ""
    body_preview: str = ""
    body_content: str = ""
    body_content_type: str = "text"
    message_type: str = "message"
    to_addresses: List[str] = field(default_factory=list)
    cc_addresses: List[str] = field(default_factory=list)


class _TextExtractor(HTMLParser):
    _BREAKS = {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self._BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._BREAKS:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def html_to_text(content: str) -> str:
    """Plain text from a message's HTML body, one blank line at most between blocks."""
    parser = _TextExtractor()
    parser.feed(content or "")
    parser.close()
    text = "".join(parser.parts).replace("\xa0", " ")
    lines = [line.strip() for line in text.splitlines()]
    out: List[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()


def parse_targets(instance_cfg: Dict[str, Any], mode: str) -> Dict[str, TeamsTarget]:
    """The instance's named targets. A `workflow_webhook` instance posts
    only where its one flow is bound, so it has at most one target; with no
    `targets` it gets one named `default`."""
    raw = instance_cfg.get("targets")
    if raw is None and mode == "workflow_webhook":
        raw = {"default": {"kind": "channel"}}
    if not isinstance(raw, dict) or not raw:
        raise ValueError("a Teams instance needs a non-empty `targets` object")
    targets = {}
    for name, cfg in raw.items():
        if not isinstance(name, str) or not _TARGET_RE.fullmatch(name):
            raise ValueError(f"Teams target name {name!r} must be a lowercase identifier")
        if not isinstance(cfg, dict):
            raise ValueError(f"Teams target {name!r} must be an object")
        kind = cfg.get("kind")
        if kind not in ("channel", "chat"):
            raise ValueError(f"Teams target {name!r} kind must be 'channel' or 'chat'")
        unknown = set(cfg) - {"kind", "team_id", "channel_id", "chat_id"}
        if unknown:
            raise ValueError(f"Teams target {name!r} has unknown keys {sorted(unknown)}")
        values = {key: cfg.get(key, "") for key in ("team_id", "channel_id", "chat_id")}
        if any(not isinstance(value, str) for value in values.values()):
            raise ValueError(f"Teams target {name!r} ids must be strings")
        if mode != "workflow_webhook":
            if kind == "channel" and not (values["team_id"] and values["channel_id"]):
                raise ValueError(f"Teams channel target {name!r} needs team_id and channel_id")
            if kind == "chat" and not values["chat_id"]:
                raise ValueError(f"Teams chat target {name!r} needs chat_id")
        targets[name] = TeamsTarget(name=name, kind=kind, **values)
    if mode == "workflow_webhook" and len(targets) > 1:
        raise ValueError("a workflow_webhook instance has one target, the channel or chat its flow "
                         "posts to; use one instance per webhook")
    return targets


def _validate_card(card: Any) -> Dict[str, Any]:
    if not isinstance(card, dict) or card.get("type") != "AdaptiveCard":
        raise ValueError("card must be an Adaptive Card object (type 'AdaptiveCard')")
    if not isinstance(card.get("body", []), list):
        raise ValueError("card body must be a list")
    return card


def _validate_mentions(mentions: Optional[List[Dict[str, Any]]], body: str, body_format: str) -> List[Dict[str, Any]]:
    if not mentions:
        return []
    if body_format != "html":
        raise ValueError("mentions need body_format 'html'")
    if len(mentions) > MAX_MENTIONS:
        raise ValueError(f"at most {MAX_MENTIONS} mentions")
    seen = set()
    graph_mentions = []
    for mention in mentions:
        if (not isinstance(mention, dict) or set(mention) != {"id", "user_id", "display_name"}
                or not isinstance(mention["id"], int) or isinstance(mention["id"], bool)
                or not 0 <= mention["id"] < MAX_MENTIONS
                or not isinstance(mention["user_id"], str) or not mention["user_id"].strip()
                or not isinstance(mention["display_name"], str) or not mention["display_name"].strip()):
            raise ValueError("each mention needs an integer id, a user_id, and a display_name")
        if mention["id"] in seen:
            raise ValueError(f"mention id {mention['id']} is used twice")
        seen.add(mention["id"])
        tag = f'<at id="{mention["id"]}">{html.escape(mention["display_name"], quote=False)}</at>'
        if tag not in body:
            raise ValueError(f"the body must contain {tag} for mention {mention['id']}")
        graph_mentions.append({
            "id": mention["id"],
            "mentionText": mention["display_name"],
            "mentioned": {"user": {
                "id": mention["user_id"],
                "displayName": mention["display_name"],
                "userIdentityType": "aadUser",
            }},
        })
    return graph_mentions


def _simple_card(subject: str, body: str, body_format: str) -> Dict[str, Any]:
    """A plain Adaptive Card: the subject as a heading, then the body as
    wrapped text. Adaptive Cards do not render HTML, so an HTML body is
    reduced to text; TextBlock renders a small Markdown subset [verify]."""
    text = html_to_text(body) if body_format == "html" else body
    blocks = []
    if subject:
        blocks.append({"type": "TextBlock", "text": subject, "weight": "Bolder", "size": "Medium", "wrap": True})
    if text:
        blocks.append({"type": "TextBlock", "text": text, "wrap": True})
    return {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": CARD_VERSION,
        "body": blocks,
    }


def build_post(mode: str, target: TeamsTarget, body: str, *, body_format: str = "text",
               subject: str = "", mentions: Optional[List[Dict[str, Any]]] = None,
               card: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The exact JSON a post sends, built without credentials, so a dry
    run can show it. Raises ValueError for a payload Teams would refuse."""
    if mode not in MODES:
        raise ValueError(f"unknown Teams mode {mode!r}")
    if "post_message" not in _CAPABILITIES[mode]:
        raise NotImplementedError(f"Teams mode {mode!r} is read-only")
    if body_format not in ("text", "html"):
        raise ValueError("body_format must be 'text' or 'html'")
    if not isinstance(body, str) or not isinstance(subject, str):
        raise ValueError("body and subject must be strings")
    if card is not None:
        _validate_card(card)
    if not body.strip() and card is None:
        raise ValueError("a Teams post needs a body or a card")

    if mode == "workflow_webhook":
        if mentions:
            raise ValueError("mentions are not supported through a Workflows webhook in this provider")
        content = card if card is not None else _simple_card(subject, body, body_format)
        payload = {
            "type": "message",
            "attachments": [{"contentType": ADAPTIVE_CARD, "contentUrl": None, "content": content}],
        }
    else:
        graph_mentions = _validate_mentions(mentions, body, body_format)
        content_type = body_format
        content = body
        if subject and target.kind == "chat":
            # Chat messages have no subject line [verify]; lead with it instead.
            if body_format == "html":
                content = f"<p><strong>{html.escape(subject, quote=False)}</strong></p>{content}"
            else:
                content = f"{subject}\n\n{content}" if content else subject
        payload: Dict[str, Any] = {}
        if subject and target.kind == "channel":
            payload["subject"] = subject
        if card is not None:
            card_json = json.dumps(card, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
            attachment_id = hashlib.sha1(card_json.encode("utf-8")).hexdigest()[:32]
            content_type = "html"
            if body_format == "text" and content:
                content = html.escape(content, quote=False).replace("\n", "<br>")
            content = f'{content}<attachment id="{attachment_id}"></attachment>'
            payload["attachments"] = [{
                "id": attachment_id, "contentType": ADAPTIVE_CARD, "contentUrl": None, "content": card_json,
            }]
        payload["body"] = {"contentType": content_type, "content": content}
        if graph_mentions:
            payload["mentions"] = graph_mentions

    size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    if size > MAX_PAYLOAD_BYTES:
        raise ValueError(f"the Teams post is {size} bytes; Teams accepts about {MAX_PAYLOAD_BYTES}")
    return payload


def _validate_webhook_url(url: str, hosts: Iterable[str]) -> str:
    parts = urlsplit(url or "")
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host:
        raise ValueError("the Workflows webhook URL must be an https URL")
    if not any(host.endswith(suffix) or host == suffix.lstrip(".") for suffix in hosts):
        raise ValueError(
            "the Workflows webhook URL's host is not an allowed Workflows host; "
            "add it to the instance's webhook_hosts if it is right")
    return url


def _graph_error(response: requests.Response, what: str) -> TeamsError:
    try:
        body = response.json()
    except ValueError:
        body = {}
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        code = str(error.get("code") or "")
        message = str(error.get("message") or code or "error")
    else:
        code, message = "", (response.text or "")[:300] or "error"
    hint = ""
    if response.status_code == 403:
        hint = " (check the Graph permissions, admin consent, and protected-API approval for this mode)"
    return TeamsError(f"Teams {what} failed ({response.status_code}): {message}{hint}",
                      response.status_code, code)


def _write_guard(send: Callable[[], requests.Response], *, hide_details: bool = False) -> Callable[[], requests.Response]:
    """Let only a connect timeout (nothing sent) reach the retry loop; any
    other transport error means the post may have landed."""
    def guarded():
        try:
            return send()
        except requests.exceptions.ConnectTimeout:
            raise
        except requests.exceptions.RequestException as error:
            detail = type(error).__name__ if hide_details else str(error)
            raise TeamsOutcomeUnknown(
                f"the Teams post may or may not have been delivered ({detail}); "
                "check the channel or chat before posting again") from (None if hide_details else error)
    return guarded


class TeamsClient:
    """One Teams instance in one mode. Build it with
    `build_client_for_instance()`; tests pass a fake `session`."""

    def __init__(self, mode: str, targets: Dict[str, TeamsTarget], *,
                 token_source: Optional[Callable[[], str]] = None,
                 webhook_urls: Optional[Dict[str, str]] = None,
                 allow_send: bool = False,
                 session: Optional[requests.Session] = None):
        if mode not in MODES:
            raise ValueError(f"unknown Teams mode {mode!r}")
        if mode != "workflow_webhook" and token_source is None:
            raise ValueError(f"Teams mode {mode!r} needs a Graph token source")
        self.mode = mode
        self.targets = dict(targets)
        self.CAPABILITIES = set(_CAPABILITIES[mode])
        if mode == "graph_delegated" and not allow_send:
            self.CAPABILITIES -= {"post_message", "mentions", "adaptive_card"}
        self._acquire_token = token_source
        self._token: Optional[str] = None
        self._webhook_urls = dict(webhook_urls or {})
        self._session = session or requests.Session()

    # -- targets and ids ---------------------------------------------------

    def target(self, name: str) -> TeamsTarget:
        if name not in self.targets:
            raise ValueError(f"no Teams target {name!r} on this instance")
        return self.targets[name]

    def find_folder_id(self, path_segments: List[str]) -> Optional[str]:
        """A one-segment path naming a configured target; None otherwise."""
        if isinstance(path_segments, list) and len(path_segments) == 1 and path_segments[0] in self.targets:
            return path_segments[0]
        return None

    def _split_id(self, message_id: str) -> Tuple[TeamsTarget, str]:
        target_name, _, graph_id = (message_id or "").partition("/")
        if not graph_id or "/" in graph_id:
            raise ValueError("a Teams message id is '<target>/<message id>'")
        return self.target(target_name), graph_id

    def _messages_url(self, target: TeamsTarget) -> str:
        if target.kind == "channel":
            return (f"{GRAPH}/teams/{quote(target.team_id, safe='')}"
                    f"/channels/{quote(target.channel_id, safe='')}/messages")
        return f"{GRAPH}/chats/{quote(target.chat_id, safe='')}/messages"

    # -- HTTP --------------------------------------------------------------

    def _graph(self, method: str, url: str, *, write: bool = False, **kwargs) -> Dict[str, Any]:
        with_default_timeout(kwargs)
        headers = dict(kwargs.pop("headers", {}))

        def send(token: str):
            call = lambda: self._session.request(  # noqa: E731
                method, url, headers={"Authorization": "Bearer " + token, **headers}, **kwargs)
            return _write_guard(call)() if write else call()

        retry = {"retryable_statuses": (429,)} if write else {}
        response, self._token = request_with_refresh(self._acquire_token, self._token, send, **retry)
        if not response.ok:
            raise _graph_error(response, "post" if write else "read")
        return response.json() if response.content else {}

    # -- reads -------------------------------------------------------------

    def _require(self, capability: str) -> None:
        if capability not in self.CAPABILITIES:
            raise NotImplementedError(f"Teams mode {self.mode!r} cannot {capability.replace('_', ' ')}")

    def _to_message(self, target: TeamsTarget, raw: Dict[str, Any]) -> TeamsMessage:
        body = raw.get("body") or {}
        content = body.get("content") or ""
        content_type = (body.get("contentType") or "text").lower()
        text = html_to_text(content) if content_type == "html" else content
        sender = (raw.get("from") or {})
        user = sender.get("user") or sender.get("application") or {}
        graph_id = str(raw.get("id") or "")
        thread = raw.get("replyToId") or graph_id
        return TeamsMessage(
            id=f"{target.name}/{graph_id}",
            target=target.name,
            subject=raw.get("subject") or "",
            from_name=user.get("displayName") or "",
            from_address=user.get("id") or "",
            received_at=raw.get("createdDateTime") or "",
            conversation_id=(f"{target.name}/{thread}" if target.kind == "channel"
                             else target.chat_id),
            web_link=raw.get("webUrl") or "",
            body_preview=text[:255],
            body_content=content,
            body_content_type=content_type,
            message_type=raw.get("messageType") or "message",
        )

    def list_messages(self, folder_id: str, unread_only: bool = False, top: int = 50) -> List[TeamsMessage]:
        """Newest-first user messages in one target (system events and
        deleted messages left out). A channel lists top-level posts, not
        replies, ordered by each thread's latest activity [verify]."""
        self._require("list")
        if unread_only:
            raise NotImplementedError("Teams has no per-message read state through Graph [verify]")
        if not isinstance(top, int) or isinstance(top, bool) or not 1 <= top <= MAX_TOP:
            raise ValueError(f"top must be 1-{MAX_TOP}")
        target = self.target(folder_id)
        url: Optional[str] = self._messages_url(target)
        params: Optional[Dict[str, Any]] = {"$top": min(PAGE_SIZE, top)}
        if target.kind == "chat":
            params["$orderby"] = "createdDateTime desc"
        messages: List[TeamsMessage] = []
        pages = 0
        while url and len(messages) < top:
            pages += 1
            if pages > MAX_PAGES:
                raise TeamsError(f"more than {MAX_PAGES} pages of Teams messages")
            data = self._graph("GET", url, params=params)
            for raw in data.get("value", []):
                if raw.get("messageType", "message") != "message" or raw.get("deletedDateTime"):
                    continue
                messages.append(self._to_message(target, raw))
                if len(messages) >= top:
                    break
            url = data.get("@odata.nextLink")
            params = None  # the next link carries every query option
        return messages

    def get_message(self, message_id: str) -> TeamsMessage:
        self._require("get")
        target, graph_id = self._split_id(message_id)
        raw = self._graph("GET", f"{self._messages_url(target)}/{quote(graph_id, safe='')}")
        return self._to_message(target, raw)

    def get_message_body_text(self, message_id: str) -> str:
        message = self.get_message(message_id)
        if message.body_content_type == "html":
            return html_to_text(message.body_content)
        return message.body_content

    def mark_as_read(self, message_id: str) -> None:
        raise NotImplementedError("Teams has no per-message read state through Graph [verify]")

    # -- writes ------------------------------------------------------------

    def post_message(self, target_name: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Send one payload built by `build_post()` for this instance's mode."""
        self._require("post_message")
        target = self.target(target_name)
        if self.mode == "workflow_webhook":
            return self._post_webhook(target, payload)
        raw = self._graph("POST", self._messages_url(target), write=True, json=payload,
                          headers={"Content-Type": "application/json"})
        message = self._to_message(target, raw)
        return {"id": message.id, "web_link": message.web_link, "target": target.name}

    def _post_webhook(self, target: TeamsTarget, payload: Dict[str, Any]) -> Dict[str, Any]:
        url = self._webhook_urls.get(target.name)
        if not url:
            raise ValueError(f"no Workflows webhook URL for Teams target {target.name!r}")
        send = _write_guard(lambda: self._session.post(
            url, json=payload, headers={"Content-Type": "application/json"},
            **with_default_timeout({})), hide_details=True)
        try:
            response = call_with_retry(send, retryable_statuses=(429,))
        except RuntimeError:
            # call_with_retry's message names the last error, which names the URL.
            raise TeamsOutcomeUnknown(
                "the Workflows webhook could not be reached; nothing was confirmed sent") from None
        if not 200 <= response.status_code < 300:
            # Never echo the response or URL: either may carry the signature.
            raise TeamsError(f"the Workflows webhook refused the post ({response.status_code})",
                             response.status_code)
        # Workflows answers 202 Accepted with no message id [verify].
        return {"id": "", "web_link": "", "target": target.name, "status": response.status_code}


def _delegated_scopes(instance_cfg: Dict[str, Any], targets: Dict[str, TeamsTarget]) -> List[str]:
    kinds = {target.kind for target in targets.values()}
    scopes = []
    if instance_cfg.get("read", True):
        if "channel" in kinds:
            scopes.append(_DELEGATED_CHANNEL_READ)
        if "chat" in kinds:
            scopes.append(_DELEGATED_CHAT_READ)
    if instance_cfg.get("allow_send"):
        if "channel" in kinds:
            scopes.append(_DELEGATED_CHANNEL_SEND)
        if "chat" in kinds:
            scopes.append(_DELEGATED_CHAT_SEND)
    if not scopes:
        raise ValueError("a graph_delegated Teams instance with read: false needs allow_send: true")
    return scopes


def _silent_or_interactive(delegated: Any, interactive: bool) -> Callable[[], str]:
    """In a hub request (no terminal), never start a device-code sign-in:
    its prompt would go to stdout, which carries the JSON response. Use the
    cached sign-in or fail with a clear message."""
    def token() -> str:
        if interactive:
            return delegated.token()
        hint = getattr(delegated, "account_hint", None)
        accounts = delegated.app.get_accounts(username=hint) if hint else delegated.app.get_accounts()
        for account in accounts:
            result = delegated.app.acquire_token_silent(delegated.scopes, account=account)
            if result and result.get("access_token"):
                save = getattr(delegated, "_save_cache", None)
                if callable(save):
                    save()
                return result["access_token"]
        raise TeamsError(
            "no cached Teams sign-in for this instance; sign in once from a terminal "
            "(for example `python cli.py sweep --client <client> --instance <instance> "
            "--folder <target> --top 1`)")
    return token


def build_client_for_instance(instance_cfg: Dict[str, Any], *,
                              session: Optional[requests.Session] = None,
                              interactive: Optional[bool] = None) -> TeamsClient:
    """Build the client from one `tools.messages.instances.<name>` block,
    already expanded by `connector_loader.resolve_auth_profile()`.

    Secrets (the webhook URL, the client secret) are read by their purpose
    names through `connector_loader.resolve_secret()`, never from config."""
    mode = instance_cfg.get("mode")
    if mode not in MODES:
        raise ValueError(f"Teams instance mode must be one of {', '.join(MODES)}")
    for flag in ("allow_send", "read"):
        if flag in instance_cfg and not isinstance(instance_cfg[flag], bool):
            raise ValueError(f"{flag} must be true or false")
    targets = parse_targets(instance_cfg, mode)

    if mode == "workflow_webhook":
        hosts = instance_cfg.get("webhook_hosts", DEFAULT_WEBHOOK_HOSTS)
        if not isinstance(hosts, (list, tuple)) or not all(isinstance(h, str) and h for h in hosts):
            raise ValueError("webhook_hosts must be a list of host suffixes")
        env_name = instance_cfg.get("webhook_url_env")
        if not env_name:
            raise ValueError("a workflow_webhook Teams instance needs webhook_url_env")
        url = connector_loader.resolve_secret(env_name)
        if not url:
            raise ValueError(f"{env_name} not set - load this client's secrets first.")
        url = _validate_webhook_url(url, hosts)
        return TeamsClient(mode, targets, webhook_urls={name: url for name in targets}, session=session)

    tenant_id = instance_cfg.get("tenant_id")
    client_id = instance_cfg.get("client_id")
    if not tenant_id or not client_id:
        raise ValueError(
            "Teams Graph instance needs tenant_id and client_id (or an auth_profile, "
            "or tenant_id_env/client_id_env that are set)")
    if mode == "graph_app":
        if instance_cfg.get("allow_send"):
            raise ValueError("graph_app is read-only: Graph does not let an app post as itself [verify]")
        secret_env = instance_cfg.get("client_secret_env")
        if not secret_env:
            raise ValueError("graph_app Teams instance needs client_secret_env")
        secret = connector_loader.resolve_secret(secret_env)
        if not secret:
            raise ValueError(f"{secret_env} not set - load this client's secrets first.")
        auth = GraphAuth(tenant_id, client_id, secret)
        return TeamsClient(mode, targets, token_source=auth.token, session=session)

    sys.path.insert(0, os.path.join(JEMS_ROOT, "shared", "connectors", "onenote"))
    from onenote_delegated_auth import DelegatedGraphAuth  # needs msal; imported only here

    delegated = DelegatedGraphAuth(
        tenant_id, client_id, instance_cfg.get("account"),
        scopes=_delegated_scopes(instance_cfg, targets), cache_name="teams", label="Teams",
    )
    if interactive is None:
        interactive = bool(getattr(sys.stdin, "isatty", lambda: False)())
    return TeamsClient(mode, targets, token_source=_silent_or_interactive(delegated, interactive),
                       allow_send=bool(instance_cfg.get("allow_send")), session=session)
