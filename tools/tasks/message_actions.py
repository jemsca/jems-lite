"""Configured actions for tasks linked to messages.

The task context owns the triggers and message routes. Message operations
themselves remain behind #hub and #messages.
"""

from __future__ import annotations

import re
from typing import Optional

import cli as tasks_cli
from shared.broker.hub_request_client import HubRequestError, request_hub_capability

_MESSAGE_ID_RE = re.compile(r"\[task-action:([\w-]+)\]")
_TAG_RE = re.compile(r"#[\w-]+")


def _normalized_path(path: list[str]) -> list[str]:
    return [re.sub(r"\s+\(\d+\)$", "", part).strip().casefold() for part in path]


def _message_ids_and_text(node, by_id: dict) -> tuple[list[str], str]:
    pending = [node.id]
    visited = set()
    text = []
    message_ids = []
    while pending:
        node_id = pending.pop()
        if node_id in visited:
            raise ValueError(f"Task subtree contains a repeated or cyclic node {node_id!r}.")
        visited.add(node_id)
        current = by_id.get(node_id)
        if current is None:
            raise ValueError(f"Task node references missing child {node_id!r}.")
        text.extend((current.content or "", current.note or ""))
        message_ids.extend(tasks_cli.extract_message_ids(current.note or ""))
        pending.extend(reversed(current.children))
    return list(dict.fromkeys(message_ids)), "\n".join(text)


def _route_for_message_id(message_id: str, text: str, routes: list[dict]) -> Optional[str]:
    tags = set(_TAG_RE.findall(text))
    tagged_routes = []
    for route_config in routes:
        route = route_config["route"]
        source_tag = route_config.get("source_tag")
        pattern = route_config.get("message_id_pattern")
        if source_tag and source_tag in tags:
            tagged_routes.append(route)
    if tagged_routes:
        matches = tagged_routes
    else:
        matches = [
            route_config["route"]
            for route_config in routes
            if route_config.get("message_id_pattern")
            and re.fullmatch(route_config["message_id_pattern"], message_id)
        ]
    unique = list(dict.fromkeys(matches))
    return unique[0] if len(unique) == 1 else None


def _action_for_task(task, color_name: Optional[str], bucket_path: list[str],
                     actions: dict) -> Optional[tuple[str, dict]]:
    if _MESSAGE_ID_RE.search(task.note or ""):
        return None
    tags = set(_TAG_RE.findall(task.content or ""))
    normalized = _normalized_path(bucket_path)
    for action, config in actions.items():
        if (
            tags.intersection(config.get("tags", []))
            or color_name in config.get("colors", [])
            or bucket_path[-1].casefold() in {
                name.casefold() for name in config.get("buckets", [])
            }
            or normalized in [
                _normalized_path(path)
                for path in config.get("bucket_paths", [])
                if isinstance(path, list)
            ]
        ):
            return action, config
    return None


def _task_candidates(provider_cls, by_id: dict, root_id: str, buckets: list[str],
                     done_bucket: Optional[str], recurring_bucket: Optional[str]):
    for bucket_name in buckets:
        if bucket_name in {done_bucket, recurring_bucket}:
            continue
        bucket = provider_cls.find_child_by_content(by_id, root_id, bucket_name)
        if bucket is None:
            continue

        def walk(parent, path: list[str]):
            for child_id in parent.children:
                child = by_id.get(child_id)
                if child is None:
                    raise ValueError(f"Task bucket references missing node {child_id!r}.")
                if child.checkbox:
                    yield child, path
                else:
                    yield from walk(child, [*path, child.content])

        yield from walk(bucket, [bucket.content])


def _run_action(client: str, context: str, task, action: str,
                config: dict, message_routes: list[dict],
                by_id: dict, *, commit: bool) -> bool:
    message_ids, related_text = _message_ids_and_text(task, by_id)
    if not message_ids:
        print(f"  ! {task.content!r} matches {action!r} but has no linked message; skipped")
        return False
    routes = {
        message_id: _route_for_message_id(message_id, related_text, message_routes)
        for message_id in message_ids
    }
    if any(route is None for route in routes.values()):
        print(f"  ! {task.content!r} matches {action!r} but its message route is not unique; skipped")
        return False

    message_action = config.get("message_action")
    task_action = config.get("task_action")
    if message_action not in {"delete", "spam", "move", "unsubscribe"}:
        raise ValueError(f"Unknown message action {message_action!r} in {action!r}.")
    if task_action not in {"delete", "move", "update"}:
        raise ValueError(f"Unknown task action {task_action!r} in {action!r}.")
    target = config.get("move_to_bucket")
    if task_action == "move" and not target:
        raise ValueError(f"Action {action!r} requires move_to_bucket.")
    if message_action == "move" and not config.get("message_destination"):
        raise ValueError(f"Action {action!r} requires message_destination.")
    if message_action == "unsubscribe" and len(message_ids) != 1:
        print(f"  ! {task.content!r} matches {action!r} but has multiple linked messages; skipped")
        return False

    verb = "+" if commit else "[dry-run] would"
    print(f"  {verb} {action} {len(message_ids)} linked message(s) for {task.content!r}")
    if not commit:
        return True

    unsubscribe_result = None
    marker = f"[task-action:{action}]"
    unsubscribe_prepared = False
    if message_action == "unsubscribe":
        # Persist a retry guard before the external POST. Task edits and the
        # provider request cannot be atomic; a later timeout or note-write
        # failure must not make a future sweep silently POST a second time.
        tasks_cli.update_task(
            client, context, task.id,
            append_note=("Unsubscribe action started; review its result before trying again.\n"
                         f"{marker}"),
        )
        trigger_tags = set(config.get("tags", []))
        new_title = " ".join(word for word in task.content.split() if word not in trigger_tags).strip()
        if new_title != task.content:
            tasks_cli.update_task(client, context, task.id, title=new_title)
        unsubscribe_prepared = True
        message_id, route = next(iter(routes.items()))
        unsubscribe_result = request_hub_capability(
            client, "tasks", "messages.unsubscribe",
            {"message_id": message_id, "commit": True}, route=route,
        )
        if (
            not isinstance(unsubscribe_result.get("unsubscribed"), bool)
            or not isinstance(unsubscribe_result.get("outcome_unknown"), bool)
        ):
            raise HubRequestError("HUB_PROTOCOL_ERROR", "Hub returned an invalid unsubscribe result.")

    if task_action == "move":
        tasks_cli.move_task_to_bucket(client, context, task.id, target)

    for message_id, route in routes.items():
        if message_action == "move":
            result = request_hub_capability(
                client, "tasks", "messages.move_message",
                {"message_id": message_id, "destination": config["message_destination"]},
                route=route,
            )
            if result.get("moved") is not True:
                raise HubRequestError(
                    "MESSAGE_NOT_MOVED", f"Message {message_id!r} was not moved.",
                )
        elif message_action in {"delete", "spam"}:
            capability = (
                "messages.delete_message"
                if message_action == "delete" else "messages.mark_spam"
            )
            result = request_hub_capability(
                client, "tasks", capability, {"message_id": message_id}, route=route,
            )
            if message_action == "delete" and result.get("deleted") is not True:
                raise HubRequestError(
                    "MESSAGE_NOT_DELETED", f"Message {message_id!r} was not deleted.",
                )

    if task_action == "delete":
        tasks_cli.delete_task(client, context, task.id)
    else:
        if message_action == "unsubscribe":
            info = unsubscribe_result or {}
            link = info.get("url") or info.get("mailto")
            if info.get("unsubscribed") is True:
                detail = "Unsubscribed via RFC 8058 one-click."
            elif info.get("outcome_unknown") is True:
                detail = "Unsubscribe outcome unknown; check subscription status before retrying."
            elif link:
                detail = f"Unsubscribe manually: {link}"
            else:
                detail = "Unsubscribe: no usable one-click link or mailto target found."
            if detail not in (task.note or ""):
                tasks_cli.update_task(client, context, task.id, append_note=detail)
        if not unsubscribe_prepared:
            tasks_cli.update_task(client, context, task.id, append_note=marker)
        if message_action == "unsubscribe" and not unsubscribe_prepared:
            trigger_tags = set(config.get("tags", []))
            new_title = " ".join(word for word in task.content.split() if word not in trigger_tags).strip()
            if new_title != task.content:
                tasks_cli.update_task(client, context, task.id, title=new_title)
    return True


def sweep_message_actions(client: str, context: str, *, commit: bool = False) -> dict[str, int]:
    """Scan configured task buckets for message-action triggers."""
    client_config = tasks_cli.load_client_config(client)
    context_config = tasks_cli._context_config(client_config, context)
    action_config = context_config.get("message_actions")
    if not action_config:
        return {"matched": 0, "previewed": 0, "completed": 0, "failed": 0}
    if not isinstance(action_config, dict):
        raise ValueError(f"{client}/{context} message_actions must be an object.")
    actions = action_config.get("actions", {})
    routes = action_config.get("message_routes", [])
    buckets = action_config.get("scan_buckets", context_config.get("buckets", []))
    if not isinstance(actions, dict) or not isinstance(routes, list) or not isinstance(buckets, list):
        raise ValueError(f"{client}/{context} message_actions configuration is invalid.")
    for route_config in routes:
        if (
            not isinstance(route_config, dict)
            or not isinstance(route_config.get("route"), str)
            or not route_config["route"]
            or not (route_config.get("source_tag") or route_config.get("message_id_pattern"))
            or (
                "source_tag" in route_config
                and (
                    not isinstance(route_config["source_tag"], str)
                    or not _TAG_RE.fullmatch(route_config["source_tag"])
                )
            )
            or (
                "message_id_pattern" in route_config
                and not isinstance(route_config["message_id_pattern"], str)
            )
        ):
            raise ValueError(f"{client}/{context} has an invalid message route configuration.")
        if "message_id_pattern" in route_config:
            try:
                re.compile(route_config["message_id_pattern"])
            except (TypeError, re.error) as error:
                raise ValueError(f"Invalid message_id_pattern in {client}/{context}: {error}") from error

    provider, provider_cls, doc_ref, color_codes = tasks_cli._connector_for(client, context)
    document = provider.read_doc(doc_ref)
    if not document["nodes"]:
        raise ValueError(f"Task document for {client}/{context} is empty.")
    by_id = provider.index_nodes(document["nodes"])
    root_id = document["nodes"][0]["id"]
    task_system = tasks_cli.load_task_system(client_config["task_system"])
    reverse_colors = {value: name for name, value in color_codes.items()}
    status_buckets = context_config.get("status_buckets", {})
    recurring_bucket = task_system.get("movement", {}).get("recurring_templates", {}).get("bucket")

    counts = {"matched": 0, "previewed": 0, "completed": 0, "failed": 0}
    for task, bucket_path in _task_candidates(
        provider_cls, by_id, root_id, buckets,
        status_buckets.get("done"), recurring_bucket,
    ):
        match = _action_for_task(task, reverse_colors.get(task.color), bucket_path, actions)
        if match is None:
            continue
        action, config = match
        counts["matched"] += 1
        try:
            if _run_action(
                client, context, task, action, config, routes, by_id,
                commit=commit,
            ):
                counts["completed" if commit else "previewed"] += 1
            else:
                counts["failed"] += 1
        except HubRequestError as error:
            print(f"  ! {task.content!r} {action!r} failed: {error}")
            counts["failed"] += 1
    return counts
