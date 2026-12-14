#!/usr/bin/env python3
"""sweep.py - jems-go's own inbox sweep: reads a client's configured `#messages` instance through the hub request broker, which resolves the logical mailbox route to a configured instance."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set

CLIENTS_ROOT = os.environ.get("JEMS_CLIENTS_ROOT", "C:/clients")

DEFAULT_RECEIPT_SUBJECT_KEYWORDS = ("your receipt", "order confirmation", "payment receipt", "invoice")


def _sender_domain_matches(sender: str, domain: str) -> bool:
    """The sender's domain is `domain` or one of its subdomains."""
    sender_domain = sender.rpartition("@")[2]
    domain = domain.lower().lstrip("@")
    return bool(domain) and (sender_domain == domain or sender_domain.endswith("." + domain))


def is_receipt_message(message: Dict[str, Any], sender_domains: Any = (),
                       subject_keywords: Any = DEFAULT_RECEIPT_SUBJECT_KEYWORDS) -> bool:
    sender = (message.get("from_address") or "").lower()
    subject = (message.get("subject") or "").lower()
    if any(_sender_domain_matches(sender, domain) for domain in sender_domains or ()):
        return True
    return any(keyword.lower() in subject for keyword in subject_keywords or ())

from hub_requests import HubRequestError, request_hub_capability  # noqa: E402

from calendar_invite import parse_event  # noqa: E402 - local sibling
from classify import classify_acknowledge, strip_quoted  # noqa: E402 - local sibling
from routing import (  # noqa: E402 - local sibling
    DEFAULT_ROUTING_PROFILE, validate_routing_profile, warn_unwired_destinations,
)
from tagging import (  # noqa: E402 - local sibling
    resolve_label_route, resolve_label_tag, resolve_route, resolve_tag,
)

_CLASSIFIERS = {
    "acknowledge": lambda message: classify_acknowledge(
        message["subject"], strip_quoted(message["body"])),
}


def _load_go_config(client: str) -> Dict[str, Any]:
    path = os.path.join(CLIENTS_ROOT, client, "go.json")
    if not os.path.exists(path):
        raise SystemExit(f"ERROR: no {path!r} - see sweep.py's own docstring for the expected shape.")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _load_messages_instances(client: str) -> Dict[str, Any]:
    path = os.path.join(CLIENTS_ROOT, client, "jems.json")
    with open(path, encoding="utf-8") as f:
        return json.load(f).get("tools", {}).get("messages", {}).get("instances", {})


def _instance_config(client: str, instance: str) -> Dict[str, Any]:
    config = _load_go_config(client)
    instances = config.get("instances", {})
    if instance not in instances:
        raise SystemExit(
            f"ERROR: no {instance!r} instance in C:/clients/{client}/go.json's "
            f"'instances' ({sorted(instances)})."
        )
    return instances[instance]


@dataclass
class BoardState:
    """Everything about ONE task board a message might file into - the
    instance's own default board, or another board reached only via a
    tag_rule's `task_route` override (see `resolve_route`/cross-context
    routing in tagging.py). Kept separate from GoContext because a single
    mailbox sweep may now need more than one of these live at once."""
    task_route: str
    task_context: str
    new_item_bucket: Optional[str]
    seen_msg_ids: Set[str]
    conv_map: Dict[str, str] = field(default_factory=dict)
    done_conv_map: Dict[str, str] = field(default_factory=dict)
    # Every task id a conversation maps to on any bucket, from the same read.
    conv_by_bucket: Dict[str, str] = field(default_factory=dict)
    # Conversations this run filed a new task for. Some providers' task ids
    # are positions (markdown's `item::Inbox::0`), so a later insert can move
    # the task an id recorded earlier in the run points at. A board with a
    # new task is `stale` until refresh_board() reads its ids again.
    created_in_run: Set[str] = field(default_factory=set)
    stale: bool = False


@dataclass
class GoContext:
    client: str
    messages_instance: str
    hub_route: str
    default_task_route: str
    bucket: Optional[str]
    routing_profile: Dict[str, Any]
    tag_rules: List[Dict[str, Any]]
    default_tag: Optional[str]
    boards: Dict[str, BoardState]
    contacts_route: Optional[str] = None
    label_rules: List[Dict[str, Any]] = field(default_factory=list)
    label_cache: Dict[str, List[str]] = field(default_factory=dict)
    # CLIENT-level, same reasoning as contacts_route above - one Google
    # account's Photos library/Drive/Calendar apply the same regardless of
    # which mailbox a message arrived through. None (the default) means
    # that destination is simply not configured for this client yet -
    # handle_attachments()/handle_event() skip it rather than erroring.
    photos_route: Optional[str] = None
    files_route: Optional[str] = None
    calendar_route: Optional[str] = None
    # Same CLIENT-level reasoning as files_route - but a SEPARATE route,
    # since a receipt attachment belongs in the real family Vault (the
    # same real folder #bookkeeping's own sweep_receipts.py reads), not
    # files_route's own generic "go-attachments" catch-all folder. None
    # (the default) means receipt attachments fall through to the
    # ordinary files_route handling instead - see handle_attachments()'s
    # own docstring.
    receipts_route: Optional[str] = None
    receipts_folder: Optional[str] = None
    receipt_sender_domains: List[str] = field(default_factory=list)
    receipt_subject_keywords: List[str] = field(
        default_factory=lambda: list(DEFAULT_RECEIPT_SUBJECT_KEYWORDS))
    commit: bool = False

    def board_for(self, task_route: Optional[str]) -> BoardState:
        return self.boards[task_route or self.default_task_route]

    def labels_for(self, from_address: str) -> List[str]:
        """Google Contacts labels for a sender, via #hub's
        contacts.find_labels_for_email - only called when nothing in
        ctx.tag_rules already matched (see process_message), and cached
        per sweep run since the same sender can appear in several
        messages. Fails OPEN (treats a lookup error as "no labels") rather
        than blocking message filing on a Contacts API hiccup - the
        lookup is pure enrichment, never load-bearing for whether a
        message gets filed at all."""
        if not self.contacts_route or not from_address:
            return []
        if from_address not in self.label_cache:
            try:
                result = request_hub_capability(
                    self.client, "contacts.find_labels_for_email", self.contacts_route,
                    {"email": from_address},
                )
                labels = result.get("labels")
                if not isinstance(labels, list) or not all(isinstance(label, str) for label in labels):
                    raise HubRequestError("Hub contacts-label request returned an invalid result.")
            except HubRequestError as error:
                print(f"    ! contacts label lookup failed for {from_address!r}, treating as unlabeled: {error}")
                labels = []
            self.label_cache[from_address] = labels
        return self.label_cache[from_address]


def _load_board_state(client: str, task_route: str, expected_context: Optional[str] = None) -> BoardState:
    """One board's live state via #hub - the instance's own default board
    (expected_context given, cross-checked the way build_context always
    has) or a second board reached only via a tag_rule's `task_route`
    override (expected_context omitted - a client's go.json doesn't
    separately declare what context an OVERRIDE route resolves to, only
    the route name itself; the hub's own resolution is trusted there)."""
    task_state = request_hub_capability(
        client, "tasks.get_message_link_state", task_route, {},
    )
    conversations_by_bucket = task_state.get("conversations_by_bucket")
    if (
        set(task_state) != {
            "context", "new_item_bucket", "status_buckets", "seen_message_ids",
            "conversations_by_status", "conversations_by_bucket",
        }
        or (expected_context is not None and task_state["context"] != expected_context)
        or not isinstance(task_state["context"], str)
        or not task_state["context"]
        or (
            task_state["new_item_bucket"] is not None
            and not isinstance(task_state["new_item_bucket"], str)
        )
        or not isinstance(task_state["status_buckets"], dict)
        or not all(
            isinstance(role, str) and isinstance(bucket, str) and bucket
            for role, bucket in task_state["status_buckets"].items()
        )
        or not isinstance(task_state["seen_message_ids"], list)
        or not all(isinstance(message_id, str) and message_id for message_id in task_state["seen_message_ids"])
        or not isinstance(task_state["conversations_by_status"], dict)
        or not all(
            isinstance(role, str)
            and isinstance(mapping, dict)
            and all(isinstance(conversation_id, str) and isinstance(task_id, str)
                    for conversation_id, task_id in mapping.items())
            for role, mapping in task_state["conversations_by_status"].items()
        )
        or not isinstance(conversations_by_bucket, dict)
        or not all(
            isinstance(bucket, str)
            and isinstance(mapping, dict)
            and all(isinstance(conversation_id, str) and isinstance(task_id, str)
                    for conversation_id, task_id in mapping.items())
            for bucket, mapping in conversations_by_bucket.items()
        )
    ):
        raise HubRequestError("Hub task-state request returned an invalid result.")
    by_status = task_state["conversations_by_status"]
    open_conversations = {
        **by_status.get("doing", {}),
        **by_status.get("waiting", {}),
    }
    conv_by_bucket = {}
    for mapping in conversations_by_bucket.values():
        conv_by_bucket.update(mapping)
    return BoardState(
        task_route=task_route,
        task_context=task_state["context"],
        new_item_bucket=task_state["new_item_bucket"],
        seen_msg_ids=set(task_state["seen_message_ids"]),
        conv_map=open_conversations,
        done_conv_map=by_status.get("done", {}),
        conv_by_bucket=conv_by_bucket,
    )


def refresh_board(ctx: "GoContext", board: BoardState) -> None:
    """Re-read a stale board's task ids from #tasks, keeping this run's own
    additions: a conversation filed this run maps to wherever its task is now."""
    fresh = _load_board_state(ctx.client, board.task_route)
    conv_map = dict(fresh.conv_map)
    for conv_id in board.created_in_run:
        task_id = fresh.conv_by_bucket.get(conv_id)
        if task_id:
            conv_map[conv_id] = task_id
    board.conv_map = conv_map
    board.done_conv_map = fresh.done_conv_map
    board.conv_by_bucket = fresh.conv_by_bucket
    board.seen_msg_ids |= fresh.seen_msg_ids
    board.stale = False


def build_context(client: str, messages_instance: str, commit: bool = False) -> GoContext:
    instance_cfg = _instance_config(client, messages_instance)
    task_context = instance_cfg.get("task_context")
    if not task_context:
        raise SystemExit(f"ERROR: instance {messages_instance!r} has no 'task_context' configured.")
    hub_route = instance_cfg.get("hub_route")
    if not isinstance(hub_route, str) or not hub_route:
        raise SystemExit(
            f"ERROR: instance {messages_instance!r} has no 'hub_route' configured in "
            f"C:/clients/{client}/go.json."
        )
    task_route = instance_cfg.get("task_route")
    if not isinstance(task_route, str) or not task_route:
        raise SystemExit(
            f"ERROR: instance {messages_instance!r} has no 'task_route' configured in "
            f"C:/clients/{client}/go.json."
        )

    routing_profile = instance_cfg.get("routing_profile") or DEFAULT_ROUTING_PROFILE
    validate_routing_profile(routing_profile)
    tag_rules = instance_cfg.get("tag_rules", [])
    # label_rules/contacts_route are CLIENT-level, not per-instance - one
    # Google Contacts account's labels apply the same way regardless of
    # which mailbox a message arrived through (see tagging.resolve_label_tag).
    go_config = _load_go_config(client)
    label_rules = go_config.get("label_rules", [])
    contacts_route = go_config.get("contacts_route")
    photos_route = go_config.get("photos_route")
    files_route = go_config.get("files_route")
    calendar_route = go_config.get("calendar_route")
    receipts_route = go_config.get("receipts_route")
    receipts_folder = go_config.get("receipts_folder")
    receipt_sender_domains = list(go_config.get("receipt_sender_domains") or [])
    receipt_subject_keywords = go_config.get("receipt_subject_keywords")
    if receipt_subject_keywords is None:
        receipt_subject_keywords = list(DEFAULT_RECEIPT_SUBJECT_KEYWORDS)

    boards ={task_route: _load_board_state(client, task_route, expected_context=task_context)}
    # A tag_rule's or label_rule's own `task_route` override (cross-context
    # routing - see tagging.resolve_route/resolve_label_route) can send a
    # message to a DIFFERENT board than this instance's own default; that
    # board's dedup/open-thread state needs loading too, so a redirected
    # message is checked against the board it will actually file to, not
    # the instance's default one.
    for rule in tag_rules + label_rules:
        other_route = rule.get("task_route")
        if other_route and other_route not in boards:
            boards[other_route] = _load_board_state(client, other_route)

    return GoContext(
        client=client,
        messages_instance=messages_instance,
        hub_route=hub_route,
        default_task_route=task_route,
        bucket=instance_cfg.get("bucket"),
        routing_profile=routing_profile,
        tag_rules=tag_rules,
        default_tag=instance_cfg.get("default_tag"),
        boards=boards,
        contacts_route=contacts_route,
        label_rules=label_rules,
        photos_route=photos_route,
        files_route=files_route,
        calendar_route=calendar_route,
        receipts_route=receipts_route,
        receipts_folder=receipts_folder,
        receipt_sender_domains=receipt_sender_domains,
        receipt_subject_keywords=list(receipt_subject_keywords),
        commit=commit,
    )


def _verb(commit: bool) -> str:
    return "  + " if commit else "  [dry-run] would "


def _message_subject_line(message: Dict[str, Any], reply: bool = False) -> str:
    """Link the subject to the provider reference carrying its message/thread ids."""
    subject = message.get("subject") or "(no subject)"
    text = f"Re: {subject}" if reply and not re.match(r"\s*re\s*:", subject, re.I) else subject
    link = message.get("task_link") or message.get("web_link") or ""
    if not link:
        return text
    return f"[{text}]({link})"


def _message_note(message: Dict[str, Any], include_sender: bool = False, reply: bool = False) -> str:
    lines = [_message_subject_line(message, reply=reply)]
    preview = (message.get("body") or "").strip().replace("\n", " ")
    if len(preview) > 200:
        preview = preview[:199].rstrip() + "…"
    if preview:
        lines.append(preview)
    if include_sender:
        lines.append(f"From: {message.get('from_name') or message.get('from_address')}")
    return "\n".join(lines)


def handle_already_triaged(ctx: GoContext, board: BoardState, message: Dict[str, Any]) -> None:
    print(f"    [{message['id']}] {message['subject']!r} - already triaged, skipping")


def handle_open_conversation(
    ctx: GoContext, board: BoardState, message: Dict[str, Any], task_root_id: str,
) -> Optional[str]:
    verb = _verb(ctx.commit)
    print(f"    [{message['id']}] {message['subject']!r} - reply in open thread "
          f"{verb.strip()} add subtask to task {task_root_id}")
    if ctx.commit:
        return _add_conversation_reply(ctx, board, message, task_root_id)
    return None


def _add_conversation_reply(
    ctx: GoContext, board: BoardState, message: Dict[str, Any], task_root_id: str,
) -> str:
    input_data: Dict[str, Any] = {
        "title": "New reply received",
        "note": _message_note(message, include_sender=True, reply=True),
        "parent": task_root_id,
    }
    result = request_hub_capability(
        ctx.client, "tasks.add_message_task", board.task_route, input_data,
    )
    if not isinstance(result.get("task_id"), str) or not result["task_id"]:
        raise HubRequestError("Hub task-add request returned an invalid result.")
    return result["task_id"]


def handle_done_conversation(
    ctx: GoContext, board: BoardState, message: Dict[str, Any], task_root_id: str,
) -> Optional[str]:
    verb = _verb(ctx.commit)
    print(f"    [{message['id']}] {message['subject']!r} - reply on a DONE thread "
          f"{verb.strip()} resurface task {task_root_id} + add response subtask")
    if not ctx.commit:
        return None
    new_bucket = ctx.bucket or board.new_item_bucket
    if not new_bucket:
        raise HubRequestError(f"No new-item bucket is configured for {ctx.client}/{board.task_context}.")
    moved = request_hub_capability(
        ctx.client,
        "tasks.resurface_task",
        board.task_route,
        {"task_id": task_root_id, "bucket": new_bucket},
    )
    if moved != {"moved": True}:
        raise HubRequestError("Hub task-resurface request returned an invalid result.")
    reply_task_id = _add_conversation_reply(ctx, board, message, task_root_id)
    conversation_id = message.get("conversation_id")
    if conversation_id:
        board.done_conv_map.pop(conversation_id, None)
        board.conv_map[conversation_id] = task_root_id
    return reply_task_id


def handle_filed(ctx: GoContext, board: BoardState, message: Dict[str, Any], tag: Optional[str]) -> None:
    verb = _verb(ctx.commit)
    print(f"    [{message['id']}] {message['subject']!r} {verb}file with no task (acknowledge-only)")


def handle_task(ctx: GoContext, board: BoardState, message: Dict[str, Any], tag: Optional[str]) -> Optional[str]:
    verb = _verb(ctx.commit)
    content = message.get("from_name") or message.get("from_address") or "(unknown sender)"
    print(f"    [{message['id']}] {message['subject']!r} {verb}file task for {content!r}"
          f"{f' ({tag})' if tag else ''}")
    if not ctx.commit:
        return None
    note = _message_note(message, include_sender=True)
    input_data: Dict[str, Any] = {
        "title": content,
        "note": note,
    }
    if ctx.bucket is not None:
        input_data["bucket"] = ctx.bucket
    if tag is not None:
        input_data["tag"] = tag
    result = request_hub_capability(
        ctx.client, "tasks.add_message_task", board.task_route, input_data,
    )
    if not isinstance(result.get("task_id"), str) or not result["task_id"]:
        raise HubRequestError("Hub task-add request returned an invalid result.")
    return result["task_id"]


def _save_photo(ctx: GoContext, name: str, content_base64: str, content_type: str) -> str:
    result = request_hub_capability(
        ctx.client, "photos.upload_media_item", ctx.photos_route,
        {"filename": name, "content_base64": content_base64, "mime_type": content_type},
    )
    return f"Photos: {'already saved' if result.get('duplicate') else 'saved'} {name!r}"


def _save_file(ctx: GoContext, name: str, content_base64: str, content_type: str) -> str:
    result = request_hub_capability(
        ctx.client, "files.upload_file", ctx.files_route,
        {"filename": name, "content_base64": content_base64, "content_type": content_type,
         "folder": "go-attachments"},
    )
    return f"Drive: {'already saved' if result.get('duplicate') else 'saved'} {name!r}"


def _save_receipt(ctx: GoContext, name: str, content_base64: str, content_type: str) -> str:
    """Saves a receipt-email attachment to the real family Vault folder
    #bookkeeping's own sweep_receipts.py already reads (receipts_folder,
    client-configured - no default guessed here, since the real Vault
    layout varies per client) - a DIFFERENT real Drive location than
    _save_file's own generic "go-attachments" catch-all."""
    result = request_hub_capability(
        ctx.client, "files.upload_file", ctx.receipts_route,
        {"filename": name, "content_base64": content_base64, "content_type": content_type,
         "folder": ctx.receipts_folder or ""},
    )
    return f"Vault: {'already saved' if result.get('duplicate') else 'saved'} receipt {name!r}"


def _save_calendar_invite(ctx: GoContext, content_base64: str, name: str) -> Optional[str]:
    try:
        content = base64.b64decode(content_base64)
    except (ValueError, TypeError):
        return None
    event_fields = parse_event(content)
    if event_fields is None:
        return None
    result = request_hub_capability(ctx.client, "calendar.create_event", ctx.calendar_route, event_fields)
    verb = "already on calendar" if result.get("duplicate") else "added to calendar"
    return f"Calendar: {verb} {event_fields['summary']!r}"


def handle_mailbox_tag(ctx: GoContext, message: Dict[str, Any], tag: Optional[str]) -> None:
    """Apply the resolved tag as a real label (Gmail) or category (Outlook)
    on the source message itself, through messages.tag_message - mail_ops.
    tag_message's own docstring covers the per-provider mechanism, which
    this caller never needs to know. Keeps the mailbox organized the same
    way the task board already is (e.g. a "Family" message gets a real
    "Family" Gmail label, not just a #family-tagged task). Runs
    independently of destination, same as handle_attachments below. A
    no-op when nothing resolved a tag (ctx.default_tag of None, the most
    common case for an unmatched sender), or on a dry run - same "a real
    write isn't previewed per-message" shape handle_attachments uses."""
    if not ctx.commit or not tag:
        return
    try:
        request_hub_capability(
            ctx.client, "messages.tag_message", ctx.hub_route,
            {"message_id": message["id"], "categories": [tag]},
        )
    except HubRequestError as error:
        print(f"    ! tagging failed for [{message['id']}], skipping: {error}")


def handle_attachments(
    ctx: GoContext, board: BoardState, message: Dict[str, Any], tag: Optional[str],
    parent_task_id: Optional[str] = None,
) -> None:
    """Fetch a message's own attachments ONCE (a real, metered #messages
    API call - there's no cheaper way to know in advance whether a
    message even has any, since sweep_messages()'s own normalized shape
    carries no attachment-presence flag - see mail_ops.normalize_message's
    own docstring) and route each one: a calendar invite (.ics/text/
    calendar) creates a #calendar event; an image saves to #photos;
    anything else saves to #files. Each save/create is dedup-checked by
    its own target tool, never redone here. Runs independently of the
    message's own classified `destination` (handle_task/handle_filed/etc.
    already ran before this in process_message) - an attachment worth
    saving doesn't depend on what KIND of message it rode in on. A no-op
    when this client has none of photos_route/files_route/calendar_route
    configured, or on a dry run (saving is a real write, not something to
    preview as "would save" per-attachment - the one real difference from
    every other handler here)."""
    if not ctx.commit or not (ctx.photos_route or ctx.files_route or ctx.calendar_route or ctx.receipts_route):
        return
    try:
        result = request_hub_capability(
            ctx.client, "messages.get_message_attachments", ctx.hub_route,
            {"message_id": message["id"]},
        )
    except HubRequestError as error:
        print(f"    ! attachment lookup failed for [{message['id']}], skipping: {error}")
        return
    receipt = ctx.receipts_route and is_receipt_message(
        message, ctx.receipt_sender_domains, ctx.receipt_subject_keywords)
    notes = []
    for attachment in result.get("attachments") or []:
        name = attachment.get("name") or "attachment"
        content_type = attachment.get("content_type") or ""
        content_base64 = attachment.get("content_base64") or ""
        note = None
        if ctx.calendar_route and (content_type == "text/calendar" or name.lower().endswith(".ics")):
            note = _save_calendar_invite(ctx, content_base64, name)
        if note is None and ctx.photos_route and content_type.startswith("image/"):
            note = _save_photo(ctx, name, content_base64, content_type)
        # Receipt attachments go to the real Vault, not the generic
        # go-attachments folder - checked BEFORE the generic files_route
        # fallback, so a receipt email's own attachment lands in the one
        # place #bookkeeping's own sweep_receipts.py actually looks.
        if note is None and receipt and not content_type.startswith("image/") \
                and not content_type == "text/calendar" and not name.lower().endswith(".ics"):
            note = _save_receipt(ctx, name, content_base64, content_type)
        if note is None and ctx.files_route and not content_type == "text/calendar" \
                and not name.lower().endswith(".ics"):
            note = _save_file(ctx, name, content_base64, content_type)
        if note:
            print(f"    [{message['id']}] {note}")
            notes.append(note)
    if notes:
        handle_attachment_task(ctx, board, message, tag, notes, parent_task_id)


def handle_attachment_task(ctx: GoContext, board: BoardState, message: Dict[str, Any],
                            tag: Optional[str], notes: List[str],
                            parent_task_id: Optional[str] = None) -> None:
    content = message.get("from_name") or message.get("from_address") or "(unknown sender)"
    note = "\n".join([_message_subject_line(message), *notes])
    input_data: Dict[str, Any] = {"title": f"Attachments from {content}", "note": note}
    if parent_task_id:
        input_data["parent"] = parent_task_id
    if ctx.bucket is not None:
        input_data["bucket"] = ctx.bucket
    if tag is not None:
        input_data["tag"] = tag
    result = request_hub_capability(ctx.client, "tasks.add_message_task", board.task_route, input_data)
    if not isinstance(result.get("task_id"), str) or not result["task_id"]:
        raise HubRequestError("Hub task-add request returned an invalid result.")


_DESTINATION_HANDLERS = {
    "filed": handle_filed,
    "tasks": handle_task,
}


def _resolve_tag_and_route(ctx: GoContext, message: Dict[str, Any]) -> tuple:
    """tag_rules (domain/address/subject) are tried first; only when NONE
    of them match does this fall back to a Google Contacts label lookup
    (ctx.labels_for) - a real API call, so it's skipped entirely whenever
    a plain rule already answered the question. ctx.default_tag is the
    final fallback once neither tag_rules nor label_rules match."""
    tag = resolve_tag(message, ctx.tag_rules, default_tag=None)
    route = resolve_route(message, ctx.tag_rules, default_route=None)
    if tag is None:
        labels = ctx.labels_for(message.get("from_address") or "")
        if labels:
            tag = resolve_label_tag(labels, ctx.label_rules, default_tag=None)
            route = resolve_label_route(labels, ctx.label_rules, default_route=None)
    if tag is None:
        tag = ctx.default_tag
    return tag, route


def process_message(ctx: GoContext, message: Dict[str, Any]) -> str:
    """Dispatches one already-normalized message dict (see mail_ops."""
    tag, route = _resolve_tag_and_route(ctx, message)
    board = ctx.board_for(route)

    if message["id"] in board.seen_msg_ids:
        handle_already_triaged(ctx, board, message)
        return board.task_route

    conv_id = message.get("conversation_id")
    if conv_id and board.stale and (conv_id in board.conv_map or conv_id in board.done_conv_map):
        refresh_board(ctx, board)
    if conv_id and conv_id in board.conv_map:
        parent_task_id = handle_open_conversation(ctx, board, message, board.conv_map[conv_id])
        handle_attachments(ctx, board, message, tag, parent_task_id)
        handle_mailbox_tag(ctx, message, tag)
        return board.task_route
    if conv_id and conv_id in board.done_conv_map:
        parent_task_id = handle_done_conversation(ctx, board, message, board.done_conv_map[conv_id])
        handle_attachments(ctx, board, message, tag, parent_task_id)
        handle_mailbox_tag(ctx, message, tag)
        return board.task_route

    destination = "tasks"
    for rule in ctx.routing_profile["rules"]:
        classifier = _CLASSIFIERS.get(rule.get("classifier"))
        if classifier is not None and classifier(message):
            destination = rule["destination"]
            break

    handler = _DESTINATION_HANDLERS.get(destination)
    if handler is None:
        # A registered-but-unwired destination (see routing.py) - already
        # warned about once per sweep by warn_unwired_destinations(); fall
        # through to "tasks" so the message is never silently dropped.
        handler = handle_task
    created_task_id = handler(ctx, board, message, tag)
    if ctx.commit and isinstance(created_task_id, str):
        board.stale = True
        if conv_id:
            board.conv_map[conv_id] = created_task_id
            board.created_in_run.add(conv_id)
    handle_attachments(
        ctx, board, message, tag,
        created_task_id if isinstance(created_task_id, str) else None,
    )
    handle_mailbox_tag(ctx, message, tag)
    return board.task_route


def process_instance(client: str, messages_instance: str, *,
                      unread_only: Optional[bool] = None, commit: bool = False,
                      limit: int = 200) -> None:
    ctx = build_context(client, messages_instance, commit=commit)
    warn_unwired_destinations(ctx.routing_profile["rules"])

    instance_cfg = _instance_config(client, messages_instance)
    folder = instance_cfg.get("folder") or ["INBOX"]
    if unread_only is None:
        unread_only = instance_cfg.get("unread_only", False)

    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
        raise SystemExit("ERROR: --limit must be between 1 and 500 for hub-mediated mailbox requests.")
    result = request_hub_capability(
        client,
        "messages.sweep_messages",
        ctx.hub_route,
        {"folder": folder, "unread_only": unread_only, "top": limit},
        timeout=330,
    )
    messages = result.get("messages")
    if (
        set(result) != {"messages"}
        or not isinstance(messages, list)
        or any(not isinstance(message, dict) or not isinstance(message.get("id"), str) or not message["id"]
               for message in messages)
    ):
        raise HubRequestError("Hub mailbox sweep returned an invalid messages result.")
    print(f"--- {client}/{messages_instance} {'/'.join(folder)} ({len(messages)} message(s)) ---")
    message_ids: List[str] = []
    for message in messages:
        target_route = process_message(ctx, message)
        if ctx.commit:
            ctx.boards[target_route].seen_msg_ids.add(message["id"])
            message_ids.append(message["id"])
    for start in range(0, len(message_ids), 500):
        batch = message_ids[start:start + 500]
        marked = request_hub_capability(
            client,
            "messages.mark_read",
            ctx.hub_route,
            {"message_ids": batch},
        )
        if marked != {"marked_count": len(batch)}:
            raise HubRequestError("Hub mark-read request returned an invalid result.")


def _all_task_routes(client: str) -> List[str]:
    """Every distinct task_route this client's go.json could ever file a message to - each instance's own default `task_route` plus any `tag_rules`/`label_rules` override - so sweep_task_boards() covers every board #go owns, not just the ones a particular run's messages happened to touch this time."""
    config = _load_go_config(client)
    routes: List[str] = []
    seen: Set[str] = set()

    def _add(route: Optional[str]) -> None:
        if route and route not in seen:
            seen.add(route)
            routes.append(route)

    for instance_cfg in config.get("instances", {}).values():
        _add(instance_cfg.get("task_route"))
        for rule in instance_cfg.get("tag_rules", []):
            _add(rule.get("task_route"))
    for rule in config.get("label_rules", []):
        _add(rule.get("task_route"))
    return routes


def sweep_task_boards(client: str, task_routes: List[str], *, commit: bool = False) -> None:
    for task_route in task_routes:
        print(f"--- {client}/{task_route} board sweep ---")
        try:
            result = request_hub_capability(
                client, "tasks.sweep_context", task_route, {"commit": commit}, timeout=240,
            )
        except HubRequestError as e:
            print(f"  ! board sweep failed, continuing with the rest: {e}")
            continue
        print(result["output"], end="")
        print(f"  {result['sweep']}")


_MSG_ID_RE = re.compile(r"\[msg:([^\]]+)\]")
_ARCHIVED_MESSAGE_RE = re.compile(r"\[go-archived:([^\]]+)\]")


def _message_instance_for_id(go_config: Dict[str, Any], message_id: str) -> Optional[str]:
    matches = []
    for name, instance_cfg in go_config.get("instances", {}).items():
        pattern = instance_cfg.get("message_id_pattern")
        if not isinstance(pattern, str) or not pattern:
            continue
        try:
            if re.fullmatch(pattern, message_id):
                matches.append(name)
        except re.error as error:
            raise HubRequestError(f"Invalid message_id_pattern in go.json: {error}") from error
    return matches[0] if len(matches) == 1 else None


def sweep_done_email_archive(client: str, task_routes: List[str], *, commit: bool = False) -> None:
    """Archive linked mail for completed tasks, retrying failures on later sweeps."""
    go_config = _load_go_config(client)
    messages_instances = _load_messages_instances(client)
    for task_route in task_routes:
        try:
            state = request_hub_capability(client, "tasks.get_message_link_state", task_route, {})
            done_bucket = state.get("status_buckets", {}).get("done")
            if not isinstance(done_bucket, str) or not done_bucket:
                continue
            result = request_hub_capability(
                client, "tasks.get_task_buckets_tree", task_route, {"buckets": [done_bucket]},
            )
        except HubRequestError as error:
            print(f"  ! completed-task archive scan failed for {task_route}: {error}")
            continue
        for bucket_state in result.get("buckets", []):
            bucket_id = bucket_state.get("bucket_id")
            nodes = bucket_state.get("nodes", [])
            nodes_by_id = {node["id"]: node for node in nodes}
            children_by_parent: Dict[str, List[Dict[str, Any]]] = {}
            for node in nodes:
                children_by_parent.setdefault(node.get("parent_id"), []).append(node)
            for task in nodes:
                note = task.get("note") or ""
                parent = nodes_by_id.get(task.get("parent_id"))
                message_ids = list(dict.fromkeys(_MSG_ID_RE.findall(note)))
                if (
                    not message_ids
                    or (parent is not None and _MSG_ID_RE.search(parent.get("note") or ""))
                ):
                    continue
                related_nodes = []
                descendants = list(children_by_parent.get(task["id"], []))
                while descendants:
                    descendant = descendants.pop()
                    related_nodes.append(descendant)
                    descendants.extend(children_by_parent.get(descendant["id"], []))
                for related in related_nodes:
                    message_ids.extend(_MSG_ID_RE.findall(related.get("note") or ""))
                message_ids = list(dict.fromkeys(message_ids))
                archived_ids = set(_ARCHIVED_MESSAGE_RE.findall(note))
                for related in related_nodes:
                    archived_ids.update(_ARCHIVED_MESSAGE_RE.findall(related.get("note") or ""))
                message_ids = [message_id for message_id in message_ids if message_id not in archived_ids]
                if not message_ids:
                    continue
                destinations = []
                for message_id in message_ids:
                    instance = _message_instance_for_id(go_config, message_id)
                    if instance is None:
                        print(f"    ! no unique message instance matches linked message {message_id!r}")
                        destinations = []
                        break
                    instance_cfg = messages_instances.get(instance, {})
                    destination = instance_cfg.get("archive_folder")
                    if not destination:
                        print(f"    ! no archive_folder configured for linked message {message_id!r}")
                        destinations = []
                        break
                    mail_route = go_config.get("instances", {}).get(instance, {}).get("hub_route")
                    if not mail_route:
                        print(f"    ! no hub_route configured for message instance {instance!r}")
                        destinations = []
                        break
                    destinations.append((message_id, mail_route, destination))
                if not destinations:
                    continue
                print(
                    f"    {('[dry-run] would ' if not commit else '')}archive "
                    f"{len(destinations)} linked message(s) for {task.get('content')!r}"
                )
                if not commit:
                    continue
                try:
                    for message_id, mail_route, destination in destinations:
                        moved = request_hub_capability(
                            client, "messages.move_message", mail_route,
                            {"message_id": message_id, "destination": destination},
                        )
                        if moved.get("moved") is not True:
                            raise HubRequestError(f"Message {message_id!r} was not moved.")
                    request_hub_capability(
                        client, "tasks.update_node", task_route,
                        {
                            "node_id": task["id"],
                            "append_note": "\n".join(
                                f"[go-archived:{message_id}]" for message_id in message_ids
                            ),
                        },
                    )
                except HubRequestError as error:
                    print(f"    ! could not archive all linked mail for {task.get('content')!r}: {error}")


def sweep_all_instances(client: str, *, unread_only: Optional[bool] = None,
                         commit: bool = False, limit: int = 200) -> None:
    instances = sorted(_load_go_config(client).get("instances", {}))
    if not instances:
        print(f"  (no instances configured in C:/clients/{client}/go.json)")
        return
    for messages_instance in instances:
        try:
            process_instance(client, messages_instance,
                              unread_only=unread_only, commit=commit, limit=limit)
        except SystemExit as e:
            print(f"  ! {client}/{messages_instance} failed, continuing with the rest: {e}")
        except HubRequestError as e:
            print(f"  ! {client}/{messages_instance} hub request failed, continuing with the rest: {e}")


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", required=True)
    parser.add_argument("--instance", dest="messages_instance",
                         help="sweep only this instance; omit to sweep every instance in go.json")
    parser.add_argument("--unread-only", action="store_true", default=None)
    parser.add_argument("--commit", action="store_true")
    parser.add_argument("--limit", type=int, default=200,
                         help="max messages to sweep this run (1-500)")
    args = parser.parse_args(argv)

    if args.messages_instance:
        try:
            process_instance(args.client, args.messages_instance,
                             unread_only=args.unread_only, commit=args.commit, limit=args.limit)
        except HubRequestError as e:
            raise SystemExit(f"ERROR: hub request failed: {e}") from e
    else:
        sweep_all_instances(args.client, unread_only=args.unread_only,
                             commit=args.commit, limit=args.limit)
    sweep_task_boards(args.client, _all_task_routes(args.client), commit=args.commit)
    sweep_done_email_archive(args.client, _all_task_routes(args.client), commit=args.commit)


if __name__ == "__main__":
    main()
