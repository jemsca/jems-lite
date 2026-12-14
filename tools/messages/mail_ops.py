"""mail_ops.py - jems-messages' own callable operation API for other #jems tools that need real mailbox access, without reaching into a specific provider's connector directly."""

from __future__ import annotations

import base64
import importlib
import json
import os
import sys
from io import BytesIO
from typing import Any, Dict, List, Optional

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))


def _find_jems_root(start: str) -> str:
    current = start
    while True:
        if os.path.isfile(os.path.join(current, "requests", "manifest.json")):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            raise RuntimeError("could not locate jems monorepo root")
        current = parent


JEMS_ROOT = _find_jems_root(REPO_ROOT)
CLIENTS_ROOT = os.environ.get("JEMS_CLIENTS_ROOT", "C:/clients")

sys.path.insert(0, REPO_ROOT)
from unsubscribe import find_unsubscribe_link, perform_one_click_unsubscribe  # noqa: E402
sys.path.insert(0, JEMS_ROOT)
from shared.config import connector_loader  # noqa: E402
from shared.message_links import add_message_reference  # noqa: E402
from shared.classification.message_classification import strip_quoted  # noqa: E402
sys.path.insert(0, os.path.join(REPO_ROOT, "providers", "teams"))
import teams_client  # noqa: E402 - msal is imported only for graph_delegated instances

# Each provider class is imported the first time a connector needs it, so a
# client that uses one provider never loads the others (or needs their files).
# A module-level __getattr__ keeps `mail_ops.ImapClient` and the other names
# working for callers and tests that patch them.
_LAZY_PROVIDERS = {
    "OutlookClient": ("outlook", "outlook_client"),
    "GmailClient": ("gmail", "gmail_client"),
    "GmailMessagesClient": ("gmail", "gmail_messages_client"),
    "ImapClient": ("imap", "imap_client"),
    "ZohoClient": ("zoho", "zoho_client"),
    "LocalMailClient": ("local", "local_mail_client"),
}


def __getattr__(name: str):
    spec = _LAZY_PROVIDERS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    folder, module_name = spec
    path = os.path.join(REPO_ROOT, "providers", folder)
    if path not in sys.path:
        sys.path.insert(0, path)
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


def _provider(name: str):
    """A provider class by name, through the module so a test's patch wins."""
    return getattr(sys.modules[__name__], name)


_PDF_PAGE_WIDTH, _PDF_PAGE_HEIGHT = 612.0, 792.0  # reportlab's LETTER, in points
_PDF_MARGIN = 0.75 * 72  # 0.75 inch
_PDF_LINE_HEIGHT = 14


def _messages_config(client: str) -> Dict[str, Any]:
    path = os.path.join(CLIENTS_ROOT, client, "messages.json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def signature_html(client: str, profile: str) -> str:
    """Return one named, client-configured HTML signature profile."""
    signatures = _messages_config(client).get("signatures", {})
    if profile not in signatures:
        raise KeyError(
            f"no signature profile {profile!r} configured for client {client!r} "
            f"in messages.json")
    signature = signatures[profile]
    if not isinstance(signature, dict) or signature.get("format") != "html":
        raise ValueError(f"signature profile {profile!r} for {client!r} must use format='html'")
    content = signature.get("content")
    if not isinstance(content, str) or not content.strip():
        raise ValueError(f"signature profile {profile!r} for {client!r} has no HTML content")
    return content


def signature_text(client: str, profile: str) -> str:
    """Return the plain-text counterpart for a configured signature profile."""
    signatures = _messages_config(client).get("signatures", {})
    if profile not in signatures:
        raise KeyError(
            f"no signature profile {profile!r} configured for client {client!r} "
            f"in messages.json")
    text = signatures[profile].get("text") if isinstance(signatures[profile], dict) else None
    if not isinstance(text, str) or not text.strip():
        raise ValueError(f"signature profile {profile!r} for {client!r} has no text content")
    return text


def _load_jems_config(client: str) -> Dict[str, Any]:
    with open(os.path.join(CLIENTS_ROOT, client, "jems.json"), encoding="utf-8") as f:
        return json.load(f)


def _client_for(client: str, instance: str):
    jems_cfg = _load_jems_config(client)
    instances = jems_cfg.get("tools", {}).get("messages", {}).get("instances", {})
    if instance not in instances:
        raise ValueError(
            f"no {instance!r} messages instance configured for client {client!r} "
            f"(see C:/clients/{client}/jems.json's tools.messages.instances)"
        )
    instance_cfg = instances[instance]
    connector = instance_cfg["connector"]
    if connector == "outlook":
        graph, _ = connector_loader.build_client(
            "outlook", instance_cfg, auth_profiles=jems_cfg.get("auth_profiles"),
        )
        return _provider("OutlookClient")(graph)
    if connector == "gmail":
        return _provider("GmailMessagesClient")(_gmail_client_for(instance_cfg))
    if connector == "imap":
        return _imap_client_for(instance_cfg)
    if connector == "zoho":
        return _zoho_client_for(instance_cfg)
    if connector == "teams":
        return teams_client.build_client_for_instance(
            connector_loader.resolve_auth_profile(instance_cfg, jems_cfg.get("auth_profiles")))
    if connector == "local":
        return _local_client_for(client, instance, instance_cfg)
    raise NotImplementedError(
        f"messages instance {instance!r} (client {client!r}) uses connector {connector!r}, "
        f"which this module doesn't wrap yet - only 'outlook'/'gmail'/'imap'/'zoho'/'teams'/'local' are "
        f"wired through providers/outlook/, providers/gmail/, providers/imap/, providers/zoho/, "
        f"providers/teams/, providers/local/ so far."
    )


def _gmail_client_for(instance_cfg: Dict[str, Any]) -> GmailClient:
    oauth, _ = connector_loader.build_client("google-oauth", instance_cfg)
    return _provider("GmailClient")(oauth.credentials())


def _local_client_for(client: str, instance: str, instance_cfg: Dict[str, Any]):
    """A folder of `.eml` files inside the client's own directory: `root`,
    relative to it (default `data/messages/<instance>`), never outside it.
    No account and no secret - see providers/local/local_mail_client.py."""
    client_dir = os.path.realpath(os.path.join(CLIENTS_ROOT, client))
    relative = instance_cfg.get("root") or os.path.join("data", "messages", instance)
    if not isinstance(relative, str) or os.path.isabs(relative):
        raise ValueError("local messages instance `root` must be a path relative to the client's folder")
    root = os.path.realpath(os.path.join(client_dir, relative))
    if os.path.commonpath([client_dir, root]) != client_dir:
        raise ValueError("local messages instance `root` may not leave the client's folder")
    return _provider("LocalMailClient")(root)


def _imap_client_for(instance_cfg: Dict[str, Any]) -> ImapClient:
    missing = [key for key in ("host", "username", "password_env") if not instance_cfg.get(key)]
    if missing:
        raise ValueError(f"imap instance config is missing {missing!r}")
    password_env = instance_cfg["password_env"]
    password = os.environ.get(password_env)
    if not password:
        raise ValueError(f"env var {password_env!r} is not set - dot-source Load-jemsSecrets.ps1 first")
    kwargs = {
        "host": instance_cfg["host"], "username": instance_cfg["username"], "password": password,
        "port": instance_cfg.get("port", 993),
        "webmail_base_url": instance_cfg.get("webmail_base_url", ""),
    }
    if "junk_folder" in instance_cfg:
        kwargs["junk_folder"] = instance_cfg["junk_folder"]
    return _provider("ImapClient")(**kwargs)


def _zoho_client_for(instance_cfg: Dict[str, Any]) -> ZohoClient:
    """Builds a ZohoClient from plain config plus two secrets (the OAuth
    client secret and refresh token, named by `client_secret_env` and
    `refresh_token_env`). The OAuth client id is an identifier: a literal
    `client_id`, or `client_id_env`. Tool-owned like imap, so missing config
    or secrets are reported here by hand."""
    missing = [key for key in ("client_secret_env", "refresh_token_env") if not instance_cfg.get(key)]
    if not instance_cfg.get("client_id") and not instance_cfg.get("client_id_env"):
        missing.insert(0, "client_id")
    if missing:
        raise ValueError(f"zoho instance config is missing {missing!r}")
    client_id = instance_cfg.get("client_id") or os.environ.get(instance_cfg["client_id_env"], "")
    if not client_id:
        raise ValueError(f"env var {instance_cfg['client_id_env']!r} is not set - dot-source Load-jemsSecrets.ps1 first")
    secrets = {}
    for key in ("client_secret_env", "refresh_token_env"):
        value = os.environ.get(instance_cfg[key])
        if not value:
            raise ValueError(f"env var {instance_cfg[key]!r} is not set - dot-source Load-jemsSecrets.ps1 first")
        secrets[key] = value
    return _provider("ZohoClient")(
        client_id=client_id,
        client_secret=secrets["client_secret_env"],
        refresh_token=secrets["refresh_token_env"],
        region=instance_cfg.get("region", "com"),
        account_email=instance_cfg.get("account_email", ""),
    )


def _resolve_folder_id(mail_client, folder: Any) -> Optional[str]:
    if isinstance(folder, str):
        return folder
    if not isinstance(folder, list) or any(not isinstance(part, str) or not part for part in folder):
        raise ValueError("folder must be a well-known folder id or a non-empty path of folder names")
    if not folder:
        return "inbox"
    return mail_client.find_folder_id(folder)


def message_to_dict(message: Any) -> Dict[str, Any]:
    """Convert a provider message to the small JSON-safe metadata contract."""
    return {
        "id": getattr(message, "id", "") or "",
        "subject": getattr(message, "subject", "") or "",
        "from_address": getattr(message, "from_address", "") or "",
        "from_name": getattr(message, "from_name", "") or "",
        "received_at": getattr(message, "received_at", "") or "",
        "is_read": bool(getattr(message, "is_read", False)),
        "conversation_id": getattr(message, "conversation_id", "") or "",
        "web_link": getattr(message, "web_link", "") or "",
        "body_preview": getattr(message, "body_preview", "") or "",
        "cc_addresses": list(getattr(message, "cc_addresses", None) or []),
        "to_addresses": list(getattr(message, "to_addresses", None) or []),
    }


def find_folder_messages(client: str, instance: str, folder_path: Any,
                          unread_only: bool = False, top: int = 200) -> List[Any]:
    """Every message in one folder (resolved by display-name path, e.g."""
    mail_client = _client_for(client, instance)
    folder_id = _resolve_folder_id(mail_client, folder_path)
    if folder_id is None:
        return []
    return mail_client.list_messages(folder_id, unread_only=unread_only, top=top)


def find_flagged_messages(client: str, instance: str, folder_path: Any, top: int = 50) -> List[Any]:
    mail_client = _client_for(client, instance)
    if "flagged_list" not in getattr(mail_client, "CAPABILITIES", set()):
        raise NotImplementedError(f"messages instance {client}/{instance} cannot list flagged messages")
    folder_id = _resolve_folder_id(mail_client, folder_path)
    if folder_id is None:
        return []
    return mail_client.list_flagged_messages(folder_id, top=top)


def search_messages_by_conversation(
    client: str, instance: str, folder_path: Any, conversation_id: str, top: int = 10,
) -> List[Any]:
    mail_client = _client_for(client, instance)
    if "conversation_search" not in getattr(mail_client, "CAPABILITIES", set()):
        raise NotImplementedError(
            f"messages instance {client}/{instance} cannot search messages by conversation"
        )
    folder_id = _resolve_folder_id(mail_client, folder_path)
    if folder_id is None:
        return []
    return mail_client.search_messages_by_conversation(folder_id, conversation_id, top=top)


def get_message(client: str, instance: str, message_id: str) -> Any:
    return _client_for(client, instance).get_message(message_id)


def get_message_attachments(client: str, instance: str, message_id: str) -> List[dict]:
    mail_client = _client_for(client, instance)
    if "attachment_read" not in getattr(mail_client, "CAPABILITIES", set()):
        raise NotImplementedError(
            f"messages instance {client}/{instance} cannot read message attachments")
    return mail_client.get_message_attachments(message_id)


def get_message_body_text(client: str, instance: str, message_id: str) -> str:
    """The message's own full plain-text body (not `bodyPreview` - `list_
    messages`/`get_message` intentionally don't fetch the full body, since
    most callers only need the metadata)."""
    return _client_for(client, instance).get_message_body_text(message_id)


def mark_message_read(client: str, instance: str, message_id: str) -> None:
    _client_for(client, instance).mark_as_read(message_id)


def mark_messages_read(client: str, instance: str, message_ids: List[str]) -> None:
    """Marks a batch read using one resolved provider client."""
    mail_client = _client_for(client, instance)
    for message_id in message_ids:
        mail_client.mark_as_read(message_id)


def move_message(
    client: str, instance: str, message_id: str, folder_path: Any, *, skip_if_missing: bool = False,
) -> Optional[str]:
    """Moves a message to a folder (resolved by display-name path, e.g."""
    mail_client = _client_for(client, instance)
    folder_id = _resolve_folder_id(mail_client, folder_path)
    if folder_id is None:
        if skip_if_missing:
            return None
        raise ValueError(f"no folder found at path {folder_path!r} for {client}/{instance}")
    return mail_client.move_message(message_id, folder_id)


def move_conversation(client: str, instance: str, conversation_id: str,
                       folder_path: Any) -> List[str]:
    """Moves every message sharing conversation_id (whole mailbox, not
    folder-scoped - see GraphClient.list_messages_by_conversation()'s own
    docstring) to one destination folder - the whole thread, not just one
    message, since the client's real `_file_completed_email()` files an entire
    conversation (a completed case is usually a back-and-forth, not one
    email). Returns the moved messages' own NEW ids, in the same order
    list_messages_by_conversation() returned them.

    A conversation with no messages currently in the mailbox (already
    moved elsewhere, or a stale id) returns an empty list, not an error -
    same "config/state ahead of reality is not a bug" convention as
    find_folder_messages(). A genuinely missing destination folder still
    raises ValueError, same as move_message() above."""
    mail_client = _client_for(client, instance)
    if "conversation_search" not in getattr(mail_client, "CAPABILITIES", set()):
        raise NotImplementedError(
            f"messages instance {client}/{instance} cannot move a conversation"
        )
    folder_id = _resolve_folder_id(mail_client, folder_path)
    if folder_id is None:
        raise ValueError(f"no folder found at path {folder_path!r} for {client}/{instance}")
    messages = mail_client.list_messages_by_conversation(conversation_id)
    return [mail_client.move_message(m.id, folder_id) for m in messages]


def _require_folder_manage(mail_client, client: str, instance: str) -> None:
    if "folder_manage" not in getattr(mail_client, "CAPABILITIES", set()):
        raise NotImplementedError(
            f"messages instance {client}/{instance} cannot manage mail folders")


def find_root_folder(client: str, instance: str, display_name: str) -> Optional[str]:
    """A TOP-LEVEL mailbox folder (a sibling of Inbox, e.g."""
    mail_client = _client_for(client, instance)
    _require_folder_manage(mail_client, client, instance)
    return mail_client.find_root_folder_id(display_name)


def ensure_folder_path(client: str, instance: str, root_folder_id: str, path_segments: List[str]) -> str:
    """Walk `path_segments` under `root_folder_id`, creating any missing
    segment - e.g. ensure_folder_path(..., archive_id, ["Registration", "2026"])
    to get (or build) the year-scoped archive folder before moving the
    closing session's folder into it. Returns the final segment's id."""
    mail_client = _client_for(client, instance)
    _require_folder_manage(mail_client, client, instance)
    if not path_segments or any(not isinstance(p, str) or not p for p in path_segments):
        raise ValueError("path_segments must be a non-empty list of non-empty names")
    return mail_client.ensure_folder_path(root_folder_id, path_segments)


def list_child_folders(client: str, instance: str, parent_folder_id: str) -> List[dict]:
    """[{"id":, "displayName":}] for every direct child of `parent_folder_id`."""
    mail_client = _client_for(client, instance)
    _require_folder_manage(mail_client, client, instance)
    return mail_client.list_child_folders(parent_folder_id)


def move_folder(client: str, instance: str, folder_id: str, destination_parent_id: str) -> None:
    mail_client = _client_for(client, instance)
    _require_folder_manage(mail_client, client, instance)
    mail_client.move_folder(folder_id, destination_parent_id)


def rename_folder(client: str, instance: str, folder_id: str, new_name: str) -> None:
    mail_client = _client_for(client, instance)
    _require_folder_manage(mail_client, client, instance)
    mail_client.rename_folder(folder_id, new_name)


def list_inbox_rules(client: str, instance: str) -> List[dict]:
    """Every Inbox rule, bounded to id/display_name/move_to_folder_id/
    copy_to_folder_id - see GraphClient.list_inbox_rules()'s own docstring
    for why nothing else of the rule's schema is exposed."""
    mail_client = _client_for(client, instance)
    if "rule_manage" not in getattr(mail_client, "CAPABILITIES", set()):
        raise NotImplementedError(
            f"messages instance {client}/{instance} cannot manage inbox rules")
    return mail_client.list_inbox_rules()


def update_inbox_rule_folders(client: str, instance: str, rule_id: str, *,
                               move_to_folder_id: Optional[str] = None,
                               copy_to_folder_id: Optional[str] = None) -> None:
    mail_client = _client_for(client, instance)
    if "rule_manage" not in getattr(mail_client, "CAPABILITIES", set()):
        raise NotImplementedError(
            f"messages instance {client}/{instance} cannot manage inbox rules")
    mail_client.update_inbox_rule_folder_ids(
        rule_id, move_to_folder_id=move_to_folder_id, copy_to_folder_id=copy_to_folder_id,
    )


def tag_message(client: str, instance: str, message_id: str, categories: List[str]) -> None:
    """Apply one or more named tags to a message - Outlook's own free-text
    categories, or a Gmail label (created if it doesn't exist yet). Uniform
    across providers: a caller (e.g. #go's own sweep, classifying mail by
    sender into Family/Friends/Services/etc.) never needs to know which
    mechanism the configured instance actually uses. Additive - never
    clears an existing tag the message already has."""
    mail_client = _client_for(client, instance)
    if "tag_message" not in getattr(mail_client, "CAPABILITIES", set()):
        raise NotImplementedError(
            f"messages instance {client}/{instance} cannot tag messages")
    if not categories or any(not isinstance(c, str) or not c.strip() for c in categories):
        raise ValueError("categories must be a non-empty list of non-empty strings")
    mail_client.tag_message(message_id, categories)


def delete_message(client: str, instance: str, message_id: str) -> None:
    r"""Reversible delete - each provider's own equivalent of the user's "Delete" button, never a permanent/unrecoverable erase: Gmail moves to its own TRASH label (auto-purged after Gmail's own 30-day policy, restorable before then); IMAP sets the standard `\Deleted` flag without ever expunging (left to the account's own mail client/server policy to purge for real)."""
    mail_client = _client_for(client, instance)
    if "delete_message" not in getattr(mail_client, "CAPABILITIES", set()):
        raise NotImplementedError(
            f"messages instance {client}/{instance} cannot delete messages")
    mail_client.delete_message(message_id)

def delete_draft(client: str, instance: str, message_id: str) -> None:
    """Permanently delete one draft only; providers must verify draft state."""
    mail_client = _client_for(client, instance)
    if "draft_delete" not in getattr(mail_client, "CAPABILITIES", set()):
        raise NotImplementedError(
            f"messages instance {client}/{instance} cannot delete drafts")
    mail_client.delete_draft(message_id)


def mark_spam(client: str, instance: str, message_id: str) -> None:
    r"""Reversible spam/junk marking: Gmail moves to its own SPAM label (removing INBOX); IMAP copies into a `Junk` folder (cPanel/Horde's own default name - IMAP has no standard protocol-level spam flag the way Gmail/Outlook do) and flags the original `\Deleted`, same never-expunge reasoning as `delete_message`."""
    mail_client = _client_for(client, instance)
    if "mark_spam" not in getattr(mail_client, "CAPABILITIES", set()):
        raise NotImplementedError(
            f"messages instance {client}/{instance} cannot mark messages as spam")
    mail_client.mark_spam(message_id)


def get_unsubscribe_info(client: str, instance: str, message_id: str) -> dict:
    """Return a header unsubscribe target, falling back to a marked body link."""
    mail_client = _client_for(client, instance)
    if "unsubscribe_info" not in getattr(mail_client, "CAPABILITIES", set()):
        raise NotImplementedError(
            f"messages instance {client}/{instance} cannot look up unsubscribe info")
    info = mail_client.get_unsubscribe_info(message_id)
    if info.get("url") or info.get("mailto"):
        return info
    if "get_body" not in getattr(mail_client, "CAPABILITIES", set()):
        return info
    body = mail_client.get_message_body_text(message_id)
    target = find_unsubscribe_link(body)
    if target:
        if target.lower().startswith("mailto:"):
            info["mailto"] = target
        else:
            info["url"] = target
    return info


def unsubscribe_message(client: str, instance: str, message_id: str, *, commit: bool) -> dict:
    """Perform an RFC 8058 one-click unsubscribe, or return manual details.

    Ordinary HTTPS links and mailto targets are returned for human action;
    only a URL explicitly paired with the RFC 8058 one-click header is POSTed.
    The POST is never retried because a timeout can leave its outcome unknown.
    """
    if commit is not True:
        raise ValueError("unsubscribe_message requires explicit commit=True")
    info = get_unsubscribe_info(client, instance, message_id)
    if not info.get("url") or not info.get("one_click"):
        return {
            "unsubscribed": False,
            "manual_required": True,
            "outcome_unknown": False,
            "url": info.get("url"),
            "mailto": info.get("mailto"),
            "one_click": bool(info.get("one_click")),
        }
    try:
        perform_one_click_unsubscribe(info["url"])
    except ValueError:
        return {
            "unsubscribed": False,
            "manual_required": True,
            "outcome_unknown": False,
            "url": info.get("url"),
            "mailto": info.get("mailto"),
            "one_click": True,
        }
    except RuntimeError:
        return {
            "unsubscribed": False,
            "manual_required": True,
            "outcome_unknown": True,
            "url": info.get("url"),
            "mailto": info.get("mailto"),
            "one_click": True,
        }
    return {
        "unsubscribed": True,
        "manual_required": False,
        "outcome_unknown": False,
        "url": info["url"],
        "mailto": info.get("mailto"),
        "one_click": True,
    }


def create_draft(client: str, instance: str, to_addresses: List[str],
                 subject: str, body_text: str, attachments: Optional[List[dict]] = None) -> str:
    """Create a new composed draft, never send it."""
    if not to_addresses or any(not isinstance(address, str) or not address.strip() for address in to_addresses):
        raise ValueError("create_draft requires at least one non-empty To address")
    if not isinstance(subject, str) or not isinstance(body_text, str):
        raise ValueError("create_draft subject and body must be strings")
    prepared_attachments = []
    for attachment in attachments or []:
        if (not isinstance(attachment, dict)
                or set(attachment) - {"name", "content_base64", "content_type"}
                or not isinstance(attachment.get("name"), str) or not attachment["name"].strip()
                or not isinstance(attachment.get("content_base64"), str)):
            raise ValueError("each attachment requires a name and base64 content")
        try:
            content = base64.b64decode(attachment["content_base64"], validate=True)
        except (ValueError, TypeError) as error:
            raise ValueError("attachment content_base64 is invalid") from error
        content_type = attachment.get("content_type") or "application/octet-stream"
        if not isinstance(content_type, str):
            raise ValueError("attachment content_type must be a string")
        prepared_attachments.append((attachment["name"], content, content_type))
    mail_client = _client_for(client, instance)
    if "add_draft" not in getattr(mail_client, "CAPABILITIES", set()):
        raise NotImplementedError(
            f"messages instance {client}/{instance} does not support composed draft creation")
    return mail_client.create_draft(
        to_addresses, subject, body_text, attachments=prepared_attachments,
    )


def forward_message(client: str, instance: str, message_id: str,
                     to_addresses: List[str], comment: str = "") -> str:
    """Creates a DRAFT forward - never auto-sent, same "the registrar
    reviews/edits/sends it themselves" convention as every other outbound
    Graph operation in this family. Returns the new draft's own id."""
    return _client_for(client, instance).create_forward_draft(message_id, to_addresses, comment=comment)


def create_reply_draft(client: str, instance: str, message_id: str, comment: str, *,
                       signature_profile: Optional[str] = None,
                       to_addresses: Optional[List[str]] = None,
                       cc_addresses: Optional[List[str]] = None,
                       body_format: str = "text") -> str:
    """Create a reply draft with an optional configured HTML signature and
    recipient overrides. `body_format="html"` preserves a caller-rendered HTML
    comment; the default converts plain text. This remains draft-only, never a send."""
    if body_format not in ("text", "html"):
        raise ValueError("body_format must be 'text' or 'html'")
    mail_client = _client_for(client, instance)
    if (to_addresses is not None or cc_addresses is not None) and \
            "draft_recipients" not in getattr(mail_client, "CAPABILITIES", set()):
        raise NotImplementedError(
            f"messages instance {client}/{instance} cannot override draft recipients")
    signature = signature_html(client, signature_profile) if signature_profile else ""
    draft_options = {"signature_html": signature}
    if body_format == "html":
        draft_options["body_format"] = body_format
    draft_id = mail_client.create_reply_draft(message_id, comment, **draft_options)
    if to_addresses is not None or cc_addresses is not None:
        mail_client.set_draft_recipients(
            draft_id, to_addresses=to_addresses, cc_addresses=cc_addresses,
        )
    return draft_id


def send_message(client: str, instance: str, to_addresses: List[str], subject: str,
                 body: str, *, cc_addresses: Optional[List[str]] = None,
                 bcc_addresses: Optional[List[str]] = None,
                 attachments: Optional[List[dict]] = None,
                 body_format: str = "text", commit: bool,
                 print_payload: bool = False) -> str:
    """Send a composed message only when explicitly committed and enabled
    for this client/mailbox in messages.json. Unlike reply/forward draft
    operations, this is an opt-in operation for reviewed workflow
    notifications that must retain their existing send-on-commit behaviour.
    Dry runs validate the client-level opt-in without resolving provider
    credentials; provider capability validation occurs before a committed send.
    """
    if body_format not in ("text", "html"):
        raise ValueError("body_format must be 'text' or 'html'")
    if not to_addresses or any(not address for address in to_addresses):
        raise ValueError("send_message requires at least one non-empty To address")
    prepared_attachments = []
    for attachment in attachments or []:
        if (not isinstance(attachment, dict)
                or set(attachment) - {"name", "content_base64", "content_type"}
                or not isinstance(attachment.get("name"), str) or not attachment["name"].strip()
                or not isinstance(attachment.get("content_base64"), str)):
            raise ValueError("each attachment requires a name and base64 content")
        try:
            content = base64.b64decode(attachment["content_base64"], validate=True)
        except (ValueError, TypeError) as error:
            raise ValueError("attachment content_base64 is invalid") from error
        content_type = attachment.get("content_type") or "application/octet-stream"
        if not isinstance(content_type, str):
            raise ValueError("attachment content_type must be a string")
        prepared_attachments.append((attachment["name"], content, content_type))
    instances = _messages_config(client).get("instances", {})
    instance_config = instances.get(instance)
    if instance_config is None:
        raise ValueError(
            f"no {instance!r} messages instance configured for client {client!r} "
            "in messages.json")
    if instance_config.get("send_enabled") is not True:
        raise PermissionError(
            f"message sending is disabled for {client}/{instance}; "
            "set messages.json instances.<name>.send_enabled=true to enable it")
    message = {
        "subject": subject,
        "body": {"contentType": "HTML" if body_format == "html" else "Text", "content": body},
        "toRecipients": [{"emailAddress": {"address": address}} for address in to_addresses],
    }
    if cc_addresses:
        message["ccRecipients"] = [
            {"emailAddress": {"address": address}} for address in cc_addresses
        ]
    if bcc_addresses:
        message["bccRecipients"] = [
            {"emailAddress": {"address": address}} for address in bcc_addresses
        ]
    if prepared_attachments:
        message["attachments"] = [{
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": name,
            "contentType": content_type,
            "contentBytes": base64.b64encode(content).decode("ascii"),
        } for name, content, content_type in prepared_attachments]
    payload = {"message": message, "saveToSentItems": True}
    if print_payload:
        import json as _json
        print(_json.dumps(payload, indent=2, ensure_ascii=False))
    if not commit:
        return f"would email {', '.join(to_addresses)}: {subject}"
    mail_client = _client_for(client, instance)
    if "send" not in getattr(mail_client, "CAPABILITIES", set()):
        raise NotImplementedError(
            f"messages instance {client}/{instance} does not support composed message sending")
    mail_client.send_message(
        to_addresses, subject, body, cc_addresses=cc_addresses or [],
        bcc_addresses=bcc_addresses or [], attachments=prepared_attachments,
        body_format=body_format,
    )
    return f"emailed {', '.join(to_addresses)}: {subject}"


def post_message(client: str, instance: str, target: str, body: str, *,
                 body_format: str = "text", subject: str = "",
                 mentions: Optional[List[dict]] = None, card: Optional[dict] = None,
                 commit: bool) -> Dict[str, Any]:
    """Post one message to a named target (a Teams channel or chat) of a
    conversation provider. Teams has no drafts, so this is the write; like
    `send_message()` it needs `send_enabled: true` on the instance in
    messages.json, and it only posts with `commit=True`. A dry run builds
    and returns the exact payload without resolving any credential.

    Email providers have no `post_message` capability: the draft-only rule
    for Gmail, IMAP, and Zoho, and Outlook's `send_message()` path, are
    unchanged."""
    instance_config = _messages_config(client).get("instances", {}).get(instance)
    if instance_config is None:
        raise ValueError(
            f"no {instance!r} messages instance configured for client {client!r} "
            "in messages.json")
    if instance_config.get("send_enabled") is not True:
        raise PermissionError(
            f"posting is disabled for {client}/{instance}; "
            "set messages.json instances.<name>.send_enabled=true to enable it")
    instances = _load_jems_config(client).get("tools", {}).get("messages", {}).get("instances", {})
    instance_cfg = instances.get(instance)
    if not isinstance(instance_cfg, dict):
        raise ValueError(f"no {instance!r} messages instance configured for client {client!r}")
    if instance_cfg.get("connector") != "teams":
        raise NotImplementedError(
            f"messages instance {client}/{instance} cannot post to a channel or chat")
    mode = instance_cfg.get("mode")
    if mode not in teams_client.MODES:
        raise ValueError(f"Teams instance mode must be one of {', '.join(teams_client.MODES)}")
    targets = teams_client.parse_targets(instance_cfg, mode)
    if target not in targets:
        raise ValueError(f"no Teams target {target!r} on {client}/{instance}")
    if mode == "graph_delegated" and not instance_cfg.get("allow_send"):
        raise PermissionError(
            f"{client}/{instance} signs in without send rights; set allow_send: true in jems.json")
    payload = teams_client.build_post(
        mode, targets[target], body, body_format=body_format, subject=subject,
        mentions=mentions, card=card,
    )
    summary = {"mode": mode, "target": target, "kind": targets[target].kind}
    if not commit:
        return {**summary, "committed": False, "payload": payload}
    provider = _client_for(client, instance)
    if "post_message" not in getattr(provider, "CAPABILITIES", set()):
        raise NotImplementedError(f"messages instance {client}/{instance} cannot post messages")
    result = provider.post_message(target, payload)
    return {**summary, "committed": True, "id": result.get("id", ""),
            "web_link": result.get("web_link", "")}


def render_message_pdf(message: Any, body_text: str) -> bytes:
    """Render one message to a plain text-and-header PDF - "printing an email to PDF and archiving it" is a #messages-owned mechanical capability."""
    from reportlab.lib.pagesizes import LETTER
    from reportlab.lib.utils import simpleSplit
    from reportlab.pdfgen import canvas

    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=LETTER)
    usable_width = _PDF_PAGE_WIDTH - 2 * _PDF_MARGIN
    y = _PDF_PAGE_HEIGHT - _PDF_MARGIN

    def new_page():
        nonlocal y
        c.showPage()
        y = _PDF_PAGE_HEIGHT - _PDF_MARGIN

    def write_line(text: str, font: str = "Helvetica", size: int = 10, bold_label: str = ""):
        nonlocal y
        if y < _PDF_MARGIN:
            new_page()
        if bold_label:
            c.setFont("Helvetica-Bold", size)
            c.drawString(_PDF_MARGIN, y, bold_label)
            label_width = c.stringWidth(bold_label, "Helvetica-Bold", size)
            c.setFont(font, size)
            c.drawString(_PDF_MARGIN + label_width, y, text)
        else:
            c.setFont(font, size)
            c.drawString(_PDF_MARGIN, y, text)
        y -= _PDF_LINE_HEIGHT

    from_name = getattr(message, "from_name", "") or ""
    from_address = getattr(message, "from_address", "") or ""
    cc_addresses = getattr(message, "cc_addresses", None) or []

    write_line(getattr(message, "subject", "") or "(no subject)", bold_label="Subject: ")
    write_line(f"{from_name} <{from_address}>" if from_name else from_address, bold_label="From: ")
    write_line(getattr(message, "received_at", "") or "", bold_label="Received: ")
    if cc_addresses:
        write_line(", ".join(cc_addresses), bold_label="Cc: ")

    y -= _PDF_LINE_HEIGHT  # blank line before the body
    c.setFont("Helvetica", 10)

    for paragraph in (body_text or "").splitlines():
        if not paragraph.strip():
            y -= _PDF_LINE_HEIGHT
            if y < _PDF_MARGIN:
                new_page()
            continue
        for wrapped_line in simpleSplit(paragraph, "Helvetica", 10, usable_width):
            if y < _PDF_MARGIN:
                new_page()
                c.setFont("Helvetica", 10)
            c.drawString(_PDF_MARGIN, y, wrapped_line)
            y -= _PDF_LINE_HEIGHT

    c.showPage()
    c.save()
    return buf.getvalue()


def normalize_message(message: Any, body_text: str = "") -> Dict[str, Any]:
    message_id = getattr(message, "id", "") or ""
    conversation_id = getattr(message, "conversation_id", "") or ""
    web_link = getattr(message, "web_link", "") or ""
    return {
        "id": message_id,
        "conversation_id": conversation_id,
        "web_link": web_link,
        "task_link": (
            add_message_reference(web_link, message_id, conversation_id)
            if web_link and message_id else ""
        ),
        "subject": getattr(message, "subject", "") or "",
        "from_name": getattr(message, "from_name", "") or "",
        "from_address": getattr(message, "from_address", "") or "",
        "to": list(getattr(message, "to_addresses", None) or []),
        "cc": list(getattr(message, "cc_addresses", None) or []),
        "bcc": [],
        "received_at": getattr(message, "received_at", "") or "",
        "body": strip_quoted(body_text) if body_text else "",
    }


def sweep_messages(client: str, instance: str, folder_path: List[str], *,
                    unread_only: bool = False, top: int = 200) -> List[Dict[str, Any]]:
    messages = find_folder_messages(client, instance, folder_path, unread_only=unread_only, top=top)
    result = []
    for message in messages:
        body_text = get_message_body_text(client, instance, message.id)
        result.append(normalize_message(message, body_text))
    return result


class MailOpsClient:

    def __init__(self, client: str, instance: str):
        self._client = client
        self._instance = instance

    def list_folder(self, folder_path: Any, unread_only: bool = False, top: int = 200) -> List[Any]:
        return find_folder_messages(self._client, self._instance, folder_path,
                                     unread_only=unread_only, top=top)

    def list_flagged(self, folder_path: Any, top: int = 50) -> List[Any]:
        return find_flagged_messages(self._client, self._instance, folder_path, top=top)

    def get_message(self, message_id: str) -> Any:
        return get_message(self._client, self._instance, message_id)

    def get_message_attachments(self, message_id: str) -> List[dict]:
        return get_message_attachments(self._client, self._instance, message_id)

    def get_message_body_text(self, message_id: str) -> str:
        return get_message_body_text(self._client, self._instance, message_id)

    def mark_read(self, message_id: str) -> None:
        mark_message_read(self._client, self._instance, message_id)

    def mark_many_read(self, message_ids: List[str]) -> None:
        mark_messages_read(self._client, self._instance, message_ids)

    def move_message(self, message_id: str, folder_path: Any, *, skip_if_missing: bool = False) -> Optional[str]:
        return move_message(
            self._client, self._instance, message_id, folder_path, skip_if_missing=skip_if_missing,
        )

    def move_conversation(self, conversation_id: str, folder_path: Any) -> List[str]:
        return move_conversation(self._client, self._instance, conversation_id, folder_path)

    def search_messages_by_conversation(
        self, folder_path: Any, conversation_id: str, top: int = 10,
    ) -> List[Any]:
        return search_messages_by_conversation(
            self._client, self._instance, folder_path, conversation_id, top=top,
        )

    def move_conversation(self, conversation_id: str, folder_path: List[str]) -> List[str]:
        return move_conversation(self._client, self._instance, conversation_id, folder_path)

    def unsubscribe(self, message_id: str, *, commit: bool) -> dict:
        return unsubscribe_message(self._client, self._instance, message_id, commit=commit)

    def create_draft(self, to_addresses: List[str], subject: str, body_text: str,
                     attachments: Optional[List[dict]] = None) -> str:
        return create_draft(
            self._client, self._instance, to_addresses, subject, body_text, attachments=attachments,
        )

    def forward_message(self, message_id: str, to_addresses: List[str], comment: str = "") -> str:
        return forward_message(self._client, self._instance, message_id, to_addresses, comment=comment)

    def create_reply_draft(self, message_id: str, comment: str, *,
                           signature_profile: Optional[str] = None,
                           to_addresses: Optional[List[str]] = None,
                           cc_addresses: Optional[List[str]] = None,
                           body_format: str = "text") -> str:
        return create_reply_draft(
            self._client, self._instance, message_id, comment,
            signature_profile=signature_profile, to_addresses=to_addresses,
            cc_addresses=cc_addresses, body_format=body_format,
        )

    def send_message(self, to_addresses: List[str], subject: str, body: str, *,
                       cc_addresses: Optional[List[str]] = None,
                       bcc_addresses: Optional[List[str]] = None,
                       attachments: Optional[List[dict]] = None,
                       body_format: str = "text", commit: bool,
                     print_payload: bool = False) -> str:
        return send_message(
              self._client, self._instance, to_addresses, subject, body,
              cc_addresses=cc_addresses, bcc_addresses=bcc_addresses,
              attachments=attachments, body_format=body_format, commit=commit,
            print_payload=print_payload,
        )

    def signature_html(self, profile: str) -> str:
        return signature_html(self._client, profile)

    def signature_text(self, profile: str) -> str:
        return signature_text(self._client, profile)

    def render_pdf(self, message: Any, body_text: str) -> bytes:
        return render_message_pdf(message, body_text)

    def sweep(self, folder_path: List[str], unread_only: bool = False, top: int = 200) -> List[Dict[str, Any]]:
        return sweep_messages(self._client, self._instance, folder_path, unread_only=unread_only, top=top)
