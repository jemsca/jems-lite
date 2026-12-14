"""JSON-stdio handler for the hub's narrow task message-link capabilities."""

from __future__ import annotations

import importlib
import json
import os
import re
import sys
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, Callable, Optional

import cli as tasks_cli
sys.path.insert(0, str(Path(__file__).resolve().parent))
_ENGINE_ROOT = Path(__file__).resolve().parents[2]
if str(_ENGINE_ROOT) not in sys.path:
    sys.path.insert(1, str(_ENGINE_ROOT))
from shared.broker import tool_health  # noqa: E402
import engine  # noqa: E402

# Structured Task records and shift planning: tables-backed instances. Their
# handlers load on the first request that is not an outline capability, so an
# outline-only request never imports them, and a build of the engine without
# them still serves the outline capabilities.
_RECORD_MODULES = (
    "record_handler", "plan_handler", "version_handler", "review_handler", "draft_handler",
    "ack_handler", "comment_handler", "cycle_handler", "capture_handler", "auto_start_handler",
)
_record_runners_cache: Optional[dict] = None


def record_runners() -> dict:
    """Every record capability and its runner, from the handlers present."""
    global _record_runners_cache
    if _record_runners_cache is None:
        runners: dict = {}
        for name in _RECORD_MODULES:
            try:
                module = importlib.import_module(name)
            except ModuleNotFoundError as error:
                if error.name != name:
                    raise
                continue
            runners.update(module.RUNNERS)
        _record_runners_cache = runners
    return _record_runners_cache

TARGET_INSTANCE_ENV = "JEMS_REQUEST_TARGET_INSTANCE"
_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_REQUIRED_KEYS = {"protocol", "request_id", "client", "caller", "capability", "input"}
_OPTIONAL_KEYS = {"idempotency_key", "route"}
_CAPABILITIES = {
    "tasks.get_message_link_state",
    "tasks.add_message_task",
    "tasks.append_message_note",
    "tasks.add_task",
    "tasks.append_task_note",
    "tasks.insert_step",
    "tasks.resurface_task",
    "tasks.get_recurring_template",
    "tasks.instantiate_recurring_template_steps",
    "tasks.update_node",
    "tasks.get_task_buckets_tree",
    "tasks.get_task_tree",
    "tasks.search_tasks",
    "tasks.get_designated_action_steps",
    "tasks.move_task_to_bucket",
    "tasks.move_task_under_task",
    "tasks.delete_task",
    "tasks.sweep_context",
}


def _response(request_id: Optional[str], status: str, result: object = None, error: Optional[dict] = None) -> dict:
    response = {
        "protocol": "jems.response.v1",
        "request_id": request_id,
        "status": status,
    }
    if status == "succeeded":
        response["result"] = result
    else:
        response["error"] = error
    return response


def _reject(request_id: Optional[str], code: str, message: str) -> dict:
    return _response(request_id, "rejected", error={
        "code": code,
        "message": message,
        "retryable": False,
    })


def _valid_custom_fields(value: object) -> bool:
    """None (omitted) or a JSON-object of scalar values only - same bar
    `tables.write_rows` already holds every row's extra fields to, and
    the same raw-passthrough posture `#register`'s own `custom_fields`
    config takes (no declared-schema enforcement here)."""
    if value is None:
        return True
    return (
        isinstance(value, dict)
        and all(isinstance(key, str) and key.strip() and len(key) <= 200 for key in value)
        and all(
            v is None or isinstance(v, (str, int, float, bool))
            for v in value.values()
        )
    )


def _valid_attachments(value: object) -> bool:
    if value is None:
        return True
    return (
        isinstance(value, list) and len(value) <= 20
        and all(isinstance(ref, str) and ref.strip() and len(ref) <= 500 for ref in value)
    )


def _linked_note(
    note: str,
) -> str:
    if not tasks_cli.extract_message_ids(note):
        raise ValueError("Message-task note must contain a Subject link with message reference metadata.")
    return note


def _target_context(request: dict, target_instance: Optional[str]) -> Optional[str]:
    context = target_instance or os.environ.get(TARGET_INSTANCE_ENV)
    if not isinstance(context, str) or not _IDENTIFIER_RE.fullmatch(context):
        return None
    return context


def _invoke_task_api(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    with redirect_stdout(sys.stderr):
        return function(*args, **kwargs)


def _task_provider(client: str, context: str):
    provider, provider_cls, doc_ref, _ = tasks_cli._connector_for(client, context)
    document = provider.read_doc(doc_ref)
    by_id = provider.index_nodes(document["nodes"])
    if not document["nodes"]:
        raise ValueError(f"Task document for {client}/{context} is empty.")
    recurring = provider_cls.find_child_by_content(by_id, document["nodes"][0]["id"], "Recurring")
    return provider, provider_cls, doc_ref, by_id, recurring


def _recurring_template(by_id: dict, recurring, tag: str, provider_cls):
    if recurring is None:
        return None
    template = engine.find_recurring_template(by_id, recurring.id, tag, client_cls=provider_cls)
    if template is None:
        return None
    steps = []
    for step_id in template.children:
        step = by_id.get(step_id)
        if step is None:
            raise ValueError(f"Recurring template {template.id!r} references missing step {step_id!r}.")
        steps.append(step)
    return template, steps


def _serialize_tree(by_id: dict, root_id: str, include_root: bool, color_codes: dict) -> list[dict]:
    root = by_id.get(root_id)
    if root is None:
        raise ValueError(f"Task node {root_id!r} was not found.")
    nodes = []
    color_names = {code: name for name, code in color_codes.items()}
    stack = [(root, None, include_root)]
    visited = set()
    while stack:
        node, parent_id, include = stack.pop()
        if node.id in visited:
            raise ValueError(f"Task tree contains a repeated or cyclic node reference {node.id!r}.")
        visited.add(node.id)
        if include:
            nodes.append({
                "id": node.id,
                "parent_id": parent_id,
                "content": node.content,
                "note": node.note or "",
                "color": color_names.get(node.color),
                "checked": bool(node.checked),
                "checkbox": bool(node.checkbox),
            })
        children = []
        for child_id in node.children:
            child = by_id.get(child_id)
            if child is None:
                raise ValueError(f"Task node {node.id!r} references missing child {child_id!r}.")
            children.append((child, node.id, True))
        stack.extend(reversed(children))
    return nodes


def _search_nodes(by_id: dict, root_id: str, query: str, limit: int = 50) -> list[dict]:
    """Case-insensitive substring match against every node's own title
    (`content`) or note, walking the whole document from `root_id`. Built
    for the web UI's own "find a task without already knowing its raw
    node id" use case (see jems-webapp's views/tasks.php) - the ONLY way
    to reach tasks.get_task_tree before this existed was to already have
    the exact Dynalist node id in hand, which a person reading the board
    by eye never does. Matches both buckets and tasks/steps (the caller
    distinguishes via the returned `checkbox` flag) - a bucket name is as
    reasonable a thing to search for as a task title. Capped at `limit`
    matches (first-found, document order) rather than returning every
    hit in a very large board; this is a lookup aid, not a report."""
    needle = query.strip().casefold()
    matches: list[dict] = []
    stack = [(root_id, None, "")]
    visited = set()
    while stack and len(matches) < limit:
        node_id, parent_id, inherited_bucket = stack.pop()
        if node_id in visited:
            continue
        visited.add(node_id)
        node = by_id.get(node_id)
        if node is None:
            continue
        bucket = inherited_bucket
        if parent_id == root_id and not node.checkbox:
            bucket = node.content or bucket
        if needle in (node.content or "").casefold() or needle in (node.note or "").casefold():
            matches.append({
                "id": node.id,
                "content": node.content,
                "note": node.note or "",
                "checked": bool(node.checked),
                "checkbox": bool(node.checkbox),
                "bucket": bucket if node.checkbox else "",
            })
        stack.extend((child_id, node_id, bucket) for child_id in reversed(node.children))
    return matches


def _bucket_path_input(value: object) -> Optional[list[str]]:
    if isinstance(value, str) and value.strip() and len(value) <= 200:
        return [value]
    if (
        isinstance(value, list) and 1 <= len(value) <= 10
        and all(isinstance(part, str) and part.strip() and len(part) <= 200 for part in value)
    ):
        return value
    return None


def _find_bucket_path(by_id: dict, root_id: str, path: list[str]):
    parent_id = root_id
    target = None
    for segment in path:
        parent = by_id.get(parent_id)
        children = parent.children if parent is not None else []
        normalized = re.sub(r"\s+\(\d+\)$", "", segment).strip().casefold()
        matches = [
            by_id[child_id] for child_id in children
            if re.sub(r"\s+\(\d+\)$", "", by_id[child_id].content).strip().casefold() == normalized
        ]
        if len(matches) != 1 or getattr(matches[0], "checkbox", False):
            return None
        target = matches[0]
        parent_id = target.id
    return target


def handle_request(request: object, target_instance: Optional[str] = None) -> dict:
    request_id = request.get("request_id") if isinstance(request, dict) else None
    if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
        request_id = None
    if (
        not isinstance(request, dict)
        or set(request) - _REQUIRED_KEYS - _OPTIONAL_KEYS
        or not _REQUIRED_KEYS.issubset(request)
    ):
        return _reject(request_id, "INVALID_ENVELOPE", "Request envelope has missing or unsupported fields.")
    if request["protocol"] != "jems.request.v1":
        return _reject(request_id, "UNSUPPORTED_PROTOCOL", "Request protocol is not supported.")
    if request_id is None:
        return _reject(None, "INVALID_ENVELOPE", "Request request_id must be a non-empty string.")
    if "idempotency_key" in request and (
        not isinstance(request["idempotency_key"], str)
        or not request["idempotency_key"]
        or len(request["idempotency_key"]) > 256
    ):
        return _reject(request_id, "INVALID_ENVELOPE", "idempotency_key must be a non-empty string.")
    if "route" in request and (
        not isinstance(request["route"], str) or not _IDENTIFIER_RE.fullmatch(request["route"])
    ):
        return _reject(request_id, "INVALID_ENVELOPE", "route must be a valid logical route alias.")
    if (
        not isinstance(request["client"], str)
        or not _IDENTIFIER_RE.fullmatch(request["client"])
        or not isinstance(request["caller"], str)
        or not _IDENTIFIER_RE.fullmatch(request["caller"])
    ):
        return _reject(request_id, "INVALID_ENVELOPE", "Client and caller names must be valid tool identifiers.")
    if request.get("capability") == "tasks.health":  # the status panel's cheap check (shared/broker/tool_health.py)
        return tool_health.respond(request_id, request, "tasks", target_instance or os.environ.get(TARGET_INSTANCE_ENV), _response, _reject)
    if not isinstance(request["capability"], str) or (
        request["capability"] not in _CAPABILITIES and request["capability"] not in record_runners()
    ):
        return _reject(request_id, "UNKNOWN_CAPABILITY", "This handler does not expose the requested capability.")
    context = _target_context(request, target_instance)
    if context is None:
        return _reject(request_id, "INVALID_TARGET", "The hub did not provide a valid target instance.")

    data = request["input"]
    capability = request["capability"]
    if capability not in _CAPABILITIES:
        # Structured Task records: a tables-backed instance, not an outline document.
        try:
            result = record_runners()[capability](data, request["client"], context)
        except (LookupError, PermissionError, ValueError) as error:
            return _reject(request_id, "OPERATION_REJECTED", str(error))
        except Exception as error:
            print(f"tasks request failed: {type(error).__name__}: {error}", file=sys.stderr)
            return _response(request_id, "failed", error={
                "code": "OPERATION_FAILED", "message": "The tasks operation failed.",
                "retryable": False,
            })
        return _response(request_id, "succeeded", result=result)
    if capability == "tasks.get_message_link_state":
        if not isinstance(data, dict) or data:
            return _reject(request_id, "INVALID_INPUT", "Message-link state takes an empty input object.")
        client_config = tasks_cli.load_client_config(request["client"])
        context_config = tasks_cli._context_config(client_config, context)
        status_buckets = context_config.get("status_buckets", {})
        if not isinstance(status_buckets, dict) or not all(
            isinstance(role, str) and isinstance(bucket, str) and bucket
            for role, bucket in status_buckets.items()
        ):
            raise ValueError(f"Invalid status_buckets configuration for {request['client']}/{context}.")
        new_item_bucket = context_config.get("new_item_bucket")
        if new_item_bucket is not None and (
            not isinstance(new_item_bucket, str) or not new_item_bucket
        ):
            raise ValueError(f"Invalid new_item_bucket configuration for {request['client']}/{context}.")
        buckets = list(dict.fromkeys(
            ([new_item_bucket] if new_item_bucket else []) + list(status_buckets.values())
        ))
        bucket_cache = {}
        for bucket in buckets:
            bucket_cache[bucket] = tasks_cli.conversation_task_map(request["client"], context, [bucket])
        conversations_by_status = {
            role: bucket_cache[bucket]
            for role, bucket in status_buckets.items()
        }
        result = {
            "context": context,
            "new_item_bucket": new_item_bucket,
            "status_buckets": status_buckets,
            "seen_message_ids": sorted(tasks_cli.all_recorded_message_ids(request["client"], context)),
            "conversations_by_status": conversations_by_status,
            "conversations_by_bucket": bucket_cache,
        }
        return _response(request_id, "succeeded", result=result)

    if capability == "tasks.add_message_task":
        allowed = {
            "title", "note", "bucket", "tag", "parent",
        }
        if (
            not isinstance(data, dict)
            or not {"title", "note"}.issubset(data)
            or set(data) - allowed
            or not isinstance(data["title"], str) or not data["title"].strip() or len(data["title"]) > 500
            or not isinstance(data["note"], str) or len(data["note"]) > 10000
            or not tasks_cli.extract_message_ids(data["note"])
            or any(
                key in data and (
                    not isinstance(data[key], str) or not data[key].strip() or len(data[key]) > max_length
                )
                for key, max_length in (("bucket", 200), ("tag", 200), ("parent", 256))
            )
        ):
            return _reject(request_id, "INVALID_INPUT", "Message-task input has invalid fields or values.")
        note = _linked_note(data["note"])
        task_id = _invoke_task_api(
            tasks_cli.add_task,
            request["client"],
            context,
            data["title"],
            note=note,
            bucket=data.get("bucket"),
            tag=data.get("tag"),
            parent=data.get("parent"),
        )
        return _response(request_id, "succeeded", result={"task_id": task_id})

    if capability == "tasks.append_message_note":
        if (
            not isinstance(data, dict)
            or set(data) != {"task_id", "note"}
            or not isinstance(data["task_id"], str) or not data["task_id"].strip() or len(data["task_id"]) > 256
            or not isinstance(data["note"], str) or not data["note"].strip() or len(data["note"]) > 10000
            or not tasks_cli.extract_message_ids(data["note"])
        ):
            return _reject(request_id, "INVALID_INPUT", "Message-note input must contain a task id and linked note only.")
        note = _linked_note(data["note"])
        _invoke_task_api(
            tasks_cli.update_task,
            request["client"], context, data["task_id"],
            append_note=f"New reply received:\n{note}",
        )
        return _response(request_id, "succeeded", result={"updated": True})

    if capability == "tasks.add_task":
        allowed = {"title", "note", "bucket", "tag", "parent", "start", "end", "custom_fields", "attachments"}
        if (
            not isinstance(data, dict)
            or not {"title", "note"}.issubset(data)
            or set(data) - allowed
            or not isinstance(data["title"], str) or not data["title"].strip() or len(data["title"]) > 500
            or not isinstance(data["note"], str) or len(data["note"]) > 10000
            or any(
                key in data and (
                    not isinstance(data[key], str) or not data[key].strip() or len(data[key]) > max_length
                )
                for key, max_length in (
                    ("bucket", 200), ("tag", 200), ("parent", 256), ("start", 40), ("end", 40),
                )
            )
            or not _valid_custom_fields(data.get("custom_fields"))
            or not _valid_attachments(data.get("attachments"))
        ):
            return _reject(request_id, "INVALID_INPUT", "Task creation input has invalid fields or values.")
        task_id = _invoke_task_api(
            tasks_cli.add_task,
            request["client"],
            context,
            data["title"],
            note=data["note"],
            bucket=data.get("bucket"),
            tag=data.get("tag"),
            parent=data.get("parent"),
            start=data.get("start"),
            end=data.get("end"),
            custom_fields=data.get("custom_fields"),
            attachments=data.get("attachments"),
        )
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("Task creation did not return a task id.")
        return _response(request_id, "succeeded", result={"task_id": task_id})

    if capability == "tasks.append_task_note":
        if (
            not isinstance(data, dict)
            or set(data) != {"task_id", "note"}
            or not isinstance(data["task_id"], str) or not data["task_id"].strip() or len(data["task_id"]) > 256
            or not isinstance(data["note"], str) or not data["note"].strip() or len(data["note"]) > 10000
        ):
            return _reject(request_id, "INVALID_INPUT", "Task-note input must contain a task id and non-empty note only.")
        _invoke_task_api(
            tasks_cli.update_task,
            request["client"], context, data["task_id"],
            append_note=data["note"],
        )
        return _response(request_id, "succeeded", result={"updated": True})

    if capability == "tasks.insert_step":
        if (
            not isinstance(data, dict)
            or set(data) != {"parent_task_id", "title"}
            or not isinstance(data["parent_task_id"], str)
            or not data["parent_task_id"].strip() or len(data["parent_task_id"]) > 256
            or not isinstance(data["title"], str) or not data["title"].strip() or len(data["title"]) > 500
        ):
            return _reject(request_id, "INVALID_INPUT", "Step input must contain a parent task id and title only.")
        step_id = _invoke_task_api(
            tasks_cli.update_task,
            request["client"], context, data["parent_task_id"],
            insert_step=data["title"],
        )
        if not isinstance(step_id, str) or not step_id:
            raise ValueError("Step insertion did not return a step id.")
        return _response(request_id, "succeeded", result={"step_id": step_id})

    if capability == "tasks.get_recurring_template":
        if (
            not isinstance(data, dict)
            or set(data) != {"tag"}
            or not isinstance(data["tag"], str) or len(data["tag"]) < 2
            or not data["tag"].startswith("#")
            or len(data["tag"]) > 200
        ):
            return _reject(request_id, "INVALID_INPUT", "Recurring-template input must contain a tag only.")
        _, provider_cls, _, by_id, recurring = _task_provider(request["client"], context)
        found = _recurring_template(by_id, recurring, data["tag"], provider_cls)
        if found is None:
            return _response(request_id, "succeeded", result={"found": False, "steps": []})
        template, steps = found
        if not steps:
            raise ValueError(f"Live {data['tag']!r} template {template.content!r} has no steps.")
        return _response(request_id, "succeeded", result={
            "found": True,
            "template_title": template.content,
            "steps": [
                {"content": step.content, "note": step.note or ""}
                for step in steps
            ],
        })

    if capability == "tasks.instantiate_recurring_template_steps":
        allowed = {"tag", "task_id", "case_values"}
        case_values = data.get("case_values") if isinstance(data, dict) else None
        if (
            not isinstance(data, dict)
            or set(data) != allowed
            or not isinstance(data["tag"], str) or len(data["tag"]) < 2
            or not data["tag"].startswith("#") or len(data["tag"]) > 200
            or not isinstance(data["task_id"], str) or not data["task_id"].strip() or len(data["task_id"]) > 256
            or not isinstance(case_values, list) or len(case_values) > 20
            or any(
                not isinstance(item, dict)
                or set(item) != {"field", "value"}
                or not isinstance(item["field"], str) or not item["field"].strip() or len(item["field"]) > 200
                or not isinstance(item["value"], str) or len(item["value"]) > 500
                for item in case_values
            )
            or len({item["field"].casefold() for item in case_values}) != len(case_values)
        ):
            return _reject(
                request_id, "INVALID_INPUT",
                "Template-instantiation input must contain a tag, task id, and unique field/value pairs.",
            )
        provider, provider_cls, doc_ref, by_id, recurring = _task_provider(request["client"], context)
        found = _recurring_template(by_id, recurring, data["tag"], provider_cls)
        if found is None:
            return _response(request_id, "succeeded", result={"copied": False, "source_step_count": 0, "steps": []})
        _, source_steps = found
        context_config = tasks_cli._context_config(
            tasks_cli.load_client_config(request["client"]), context,
        )
        with redirect_stdout(sys.stderr):
            copied_ids = engine.copy_recurring_template_steps(
                provider, doc_ref, by_id, recurring.id, data["tag"], data["task_id"],
                client_cls=provider_cls,
                checkboxes=tasks_cli._checkbox_settings(context_config, provider_cls),
            )
            if copied_ids is not None:
                engine.resolve_template_conditions(
                    provider, doc_ref, data["task_id"],
                    {item["field"]: item["value"] for item in case_values},
                    client_cls=provider_cls,
                )
        if copied_ids is None:
            return _response(request_id, "succeeded", result={"copied": False, "source_step_count": 0, "steps": []})
        if len(copied_ids) != len(source_steps):
            raise ValueError(
                f"Copied {len(copied_ids)} of {len(source_steps)} live {data['tag']!r} template steps."
            )
        fresh_document = provider.read_doc(doc_ref)
        fresh_by_id = provider.index_nodes(fresh_document["nodes"])
        task = fresh_by_id.get(data["task_id"])
        if task is None:
            raise ValueError(f"New task {data['task_id']!r} disappeared from {request['client']}/{context}.")
        copied_steps = []
        for step_id in task.children:
            step = fresh_by_id.get(step_id)
            if step is None:
                raise ValueError(f"New task {data['task_id']!r} references missing step {step_id!r}.")
            copied_steps.append({"id": step.id, "content": step.content, "note": step.note or ""})
        return _response(request_id, "succeeded", result={
            "copied": True,
            "source_step_count": len(source_steps),
            "steps": copied_steps,
        })

    if capability == "tasks.update_node":
        allowed = {
            "node_id", "title", "note", "append_note", "set_color", "mark_checked",
            "start", "end", "custom_fields", "attachments",
        }
        updatable = {
            "title", "note", "append_note", "set_color", "mark_checked",
            "start", "end", "custom_fields", "attachments",
        }
        if (
            not isinstance(data, dict)
            or "node_id" not in data
            or set(data) - allowed
            or not updatable.intersection(data)
            or not isinstance(data["node_id"], str) or not data["node_id"].strip() or len(data["node_id"]) > 256
            or ("title" in data and (
                not isinstance(data["title"], str) or not data["title"].strip() or len(data["title"]) > 500
            ))
            or ("note" in data and (
                not isinstance(data["note"], str) or len(data["note"]) > 10000
            ))
            or ("append_note" in data and (
                not isinstance(data["append_note"], str) or not data["append_note"] or len(data["append_note"]) > 10000
            ))
            or ("set_color" in data and (
                not isinstance(data["set_color"], str)
                or data["set_color"] not in {"red", "orange", "yellow", "green", "none"}
            ))
            or ("mark_checked" in data and not isinstance(data["mark_checked"], bool))
            or ("start" in data and (not isinstance(data["start"], str) or not data["start"].strip() or len(data["start"]) > 40))
            or ("end" in data and (not isinstance(data["end"], str) or not data["end"].strip() or len(data["end"]) > 40))
            or not _valid_custom_fields(data.get("custom_fields"))
            or not _valid_attachments(data.get("attachments"))
        ):
            return _reject(request_id, "INVALID_INPUT", "Node update must contain an id and one or more supported changes.")
        kwargs = {}
        if "title" in data:
            kwargs["title"] = data["title"]
        if "note" in data:
            kwargs["notes"] = data["note"]
        if "append_note" in data:
            kwargs["append_note"] = data["append_note"]
        if "mark_checked" in data:
            kwargs["mark_checked"] = data["mark_checked"]
        if "start" in data:
            kwargs["start"] = data["start"]
        if "end" in data:
            kwargs["end"] = data["end"]
        if "custom_fields" in data:
            kwargs["custom_fields"] = data["custom_fields"]
        if "attachments" in data:
            kwargs["attachments"] = data["attachments"]
        if "set_color" in data:
            _, _, _, color_codes = tasks_cli._connector_for(request["client"], context)
            color = color_codes.get(data["set_color"])
            if color is None:
                raise ValueError(f"Task provider has no configured color code for {data['set_color']!r}.")
            kwargs["set_color"] = color
        _invoke_task_api(tasks_cli.update_task, request["client"], context, data["node_id"], **kwargs)
        return _response(request_id, "succeeded", result={"updated": True})

    if capability == "tasks.get_task_buckets_tree":
        if (
            not isinstance(data, dict)
            or set(data) != {"buckets"}
            or not isinstance(data["buckets"], list) or not data["buckets"] or len(data["buckets"]) > 50
            or any(not isinstance(bucket, str) or not bucket.strip() or len(bucket) > 200 for bucket in data["buckets"])
            or len({bucket.casefold() for bucket in data["buckets"]}) != len(data["buckets"])
        ):
            return _reject(request_id, "INVALID_INPUT", "Bucket-tree input must contain unique bucket names.")
        _, provider_cls, _, by_id, _ = _task_provider(request["client"], context)
        root = by_id.get(next(iter(by_id), ""))
        if root is None:
            raise ValueError(f"Task document for {request['client']}/{context} is empty.")
        _, _, _, color_codes = tasks_cli._connector_for(request["client"], context)
        buckets = []
        for bucket_name in data["buckets"]:
            bucket = provider_cls.find_child_by_content(by_id, root.id, bucket_name)
            buckets.append({
                "name": bucket_name,
                "found": bucket is not None,
                "bucket_id": bucket.id if bucket is not None else None,
                "nodes": (
                    _serialize_tree(by_id, bucket.id, include_root=False, color_codes=color_codes)
                    if bucket is not None else []
                ),
            })
        return _response(request_id, "succeeded", result={"buckets": buckets})

    if capability == "tasks.get_task_tree":
        if (
            not isinstance(data, dict)
            or set(data) != {"task_id"}
            or not isinstance(data["task_id"], str) or not data["task_id"].strip() or len(data["task_id"]) > 256
        ):
            return _reject(request_id, "INVALID_INPUT", "Task-tree input must contain a task id only.")
        _, _, _, by_id, _ = _task_provider(request["client"], context)
        if data["task_id"] not in by_id:
            return _response(request_id, "succeeded", result={"found": False, "nodes": []})
        _, _, _, color_codes = tasks_cli._connector_for(request["client"], context)
        return _response(request_id, "succeeded", result={
            "found": True,
            "nodes": _serialize_tree(by_id, data["task_id"], include_root=True, color_codes=color_codes),
        })

    if capability == "tasks.search_tasks":
        if (
            not isinstance(data, dict)
            or set(data) != {"query"}
            or not isinstance(data["query"], str) or not data["query"].strip() or len(data["query"]) > 200
        ):
            return _reject(request_id, "INVALID_INPUT", "Search input must contain a query string only.")
        _, _, _, by_id, _ = _task_provider(request["client"], context)
        root_id = next(iter(by_id), "")
        return _response(request_id, "succeeded", result={
            "matches": _search_nodes(by_id, root_id, data["query"]),
        })

    if capability == "tasks.get_designated_action_steps":
        buckets = data.get("buckets") if isinstance(data, dict) else None
        if (
            not isinstance(data, dict)
            or set(data) != {"buckets"}
            or not isinstance(buckets, list) or not buckets or len(buckets) > 10
            or any(not isinstance(bucket, str) or not bucket.strip() or len(bucket) > 200 for bucket in buckets)
            or len({bucket.casefold() for bucket in buckets}) != len(buckets)
        ):
            return _reject(request_id, "INVALID_INPUT", "Designated-action input must contain unique bucket names.")
        client_config = tasks_cli.load_client_config(request["client"])
        task_system = tasks_cli.load_task_system(client_config["task_system"])
        _, provider_cls, _, by_id, _ = _task_provider(request["client"], context)
        root = by_id.get(next(iter(by_id), ""))
        if root is None:
            raise ValueError(f"Task document for {request['client']}/{context} is empty.")
        pattern = task_system["status_rules"].get("designated_action_step", {}).get("pattern")
        result_steps = []
        if pattern:
            _, _, _, color_codes = tasks_cli._connector_for(request["client"], context)
            for bucket_name in buckets:
                bucket = provider_cls.find_child_by_content(by_id, root.id, bucket_name)
                if bucket is None:
                    continue
                for task_id in bucket.children:
                    task = by_id.get(task_id)
                    if task is None:
                        raise ValueError(f"Task bucket {bucket_name!r} references missing task {task_id!r}.")
                    if not task.checkbox:
                        continue
                    step = engine._find_designated_action_step(task, by_id, pattern)
                    if step is None or engine._is_step_done(step, task_system, color_codes=color_codes):
                        continue
                    result_steps.append({
                        "task": {"id": task.id, "content": task.content, "note": task.note or ""},
                        "step": {"id": step.id, "content": step.content, "note": step.note or ""},
                    })
        return _response(request_id, "succeeded", result={"steps": result_steps})

    if capability == "tasks.move_task_to_bucket":
        bucket_path = _bucket_path_input(data.get("bucket")) if isinstance(data, dict) else None
        if (
            not isinstance(data, dict)
            or set(data) != {"task_id", "bucket"}
            or not isinstance(data["task_id"], str) or not data["task_id"].strip() or len(data["task_id"]) > 256
            or bucket_path is None
        ):
            return _reject(request_id, "INVALID_INPUT", "Task movement input must contain a task id and bucket path.")
        _invoke_task_api(tasks_cli.move_task_to_bucket, request["client"], context, data["task_id"], data["bucket"])
        return _response(request_id, "succeeded", result={"moved": True})

    if capability == "tasks.delete_task":
        bucket_path = _bucket_path_input(data.get("bucket")) if isinstance(data, dict) else None
        if (
            not isinstance(data, dict)
            or set(data) != {"task_id", "bucket"}
            or not isinstance(data["task_id"], str) or not data["task_id"].strip() or len(data["task_id"]) > 256
            or bucket_path is None
        ):
            return _reject(request_id, "INVALID_INPUT", "Task deletion input must contain a task id and bucket path.")
        _, _, _, by_id, _ = _task_provider(request["client"], context)
        root = by_id.get(next(iter(by_id), ""))
        if root is None:
            raise ValueError(f"Task document for {request['client']}/{context} is empty.")
        bucket = _find_bucket_path(by_id, root.id, bucket_path)
        if bucket is None:
            raise ValueError(f"Deletion bucket path {data['bucket']!r} was not found or is ambiguous.")
        if data["task_id"] not in bucket.children:
            return _reject(
                request_id, "TASK_NOT_IN_BUCKET",
                f"Task {data['task_id']!r} is not a direct child of deletion bucket path {data['bucket']!r}.",
            )
        _invoke_task_api(tasks_cli.delete_task, request["client"], context, data["task_id"])
        return _response(request_id, "succeeded", result={"deleted": True})

    if capability == "tasks.move_task_under_task":
        if (
            not isinstance(data, dict)
            or set(data) != {"task_id", "parent_task_id"}
            or any(
                not isinstance(data[key], str) or not data[key].strip() or len(data[key]) > 256
                for key in ("task_id", "parent_task_id")
            )
        ):
            return _reject(request_id, "INVALID_INPUT", "Task nesting input must contain a task and parent task id.")
        _invoke_task_api(
            tasks_cli.move_task_under_task, request["client"], context,
            data["task_id"], data["parent_task_id"],
        )
        return _response(request_id, "succeeded", result={"moved": True})

    if capability == "tasks.sweep_context":
        if not isinstance(data, dict) or set(data) != {"commit"} or not isinstance(data["commit"], bool):
            return _reject(request_id, "INVALID_INPUT", "Task-sweep input must contain a commit boolean.")
        completed_tasks = []

        def capture_completed_task(content: str, note: str) -> None:
            completed_tasks.append({"content": content, "note": note or ""})

        sweep_output = StringIO()
        with redirect_stdout(sweep_output):
            result = tasks_cli.sweep_context(
                request["client"],
                context,
                commit=data["commit"],
                on_task_done=capture_completed_task,
            )
        return _response(request_id, "succeeded", result={
            "sweep": result,
            "output": sweep_output.getvalue(),
            "completed_tasks": completed_tasks,
        })

    if (
        not isinstance(data, dict)
        or set(data) != {"task_id", "bucket"}
        or not isinstance(data["task_id"], str) or not data["task_id"].strip() or len(data["task_id"]) > 256
        or not isinstance(data["bucket"], str) or not data["bucket"].strip() or len(data["bucket"]) > 200
    ):
        return _reject(request_id, "INVALID_INPUT", "Resurface input must contain a task id and bucket only.")
    _invoke_task_api(
        tasks_cli.move_task_to_bucket, request["client"], context, data["task_id"], data["bucket"],
    )
    return _response(request_id, "succeeded", result={"moved": True})


def main() -> int:
    try:
        request = json.loads(sys.stdin.read())
    except json.JSONDecodeError:
        response = _reject(None, "INVALID_JSON", "Request is not valid JSON.")
    else:
        response = handle_request(request)
    # Keep protocol output ASCII-safe for Windows subprocess pipes that may
    # use cp1252; JSON decoding restores any escaped Unicode characters.
    sys.stdout.write(json.dumps(response, ensure_ascii=True, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
