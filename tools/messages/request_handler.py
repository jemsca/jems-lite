"""JSON-stdio handler for the hub's narrow messages capabilities."""

from __future__ import annotations

import base64
import json
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import mail_ops
import notification_templates

_JEMS_ROOT = next(
    p for p in Path(__file__).resolve().parents
    if (p / "requests" / "manifest.json").exists()
)
sys.path.insert(0, str(_JEMS_ROOT))

from shared.broker import tool_health  # noqa: E402
from shared.config import connector_loader  # noqa: E402

TARGET_INSTANCE_ENV = "JEMS_REQUEST_TARGET_INSTANCE"
CLIENTS_ROOT = Path(os.environ.get("JEMS_CLIENTS_ROOT", "C:/clients"))
_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_SEND_MESSAGE_CALLERS = {"register", "tree", "pomotrain", "webapp"}
_POST_MESSAGE_CALLERS = {"share", "webapp"}
_POST_BODY_MAX = 28000
_ENVELOPE_KEYS = {
    "protocol", "request_id", "client", "caller", "capability", "input",
}
_OPTIONAL_KEYS = {"idempotency_key", "route"}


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


def _valid_folder(value: object) -> bool:
    return (
        isinstance(value, str) and bool(value.strip()) and len(value) <= 200
    ) or (
        isinstance(value, list)
        and len(value) <= 20
        and all(isinstance(part, str) and part.strip() and len(part) <= 200 for part in value)
    )


def _valid_identifier(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 2048


def _messages_instance_config(client: str, instance_name: str) -> dict:
    """One configured `tools.messages.instances.<instance_name>` block
    from a client's own jems.json. Raises LookupError if the instance
    itself isn't configured at all, regardless of which connector it uses -
    callers decide what to do with whichever connector comes back."""
    config_path = CLIENTS_ROOT / client / "jems.json"
    try:
        with open(config_path, encoding="utf-8") as config_file:
            client_config = json.load(config_file)
    except json.JSONDecodeError as error:
        raise ValueError("Client configuration contains invalid JSON.") from error
    if not isinstance(client_config, dict):
        raise ValueError("Client configuration must be an object.")
    tools = client_config.get("tools", {})
    if not isinstance(tools, dict):
        raise ValueError("Client tools configuration must be an object.")
    messages = tools.get("messages", {}) if isinstance(tools, dict) else None
    instances = messages.get("instances", {}) if isinstance(messages, dict) else None
    instance_config = instances.get(instance_name) if isinstance(instances, dict) else None
    if not isinstance(instance_config, dict):
        raise LookupError(f"Configured messages instance {instance_name!r} was not found.")
    return instance_config


def handle_request(request: object, target_instance: Optional[str] = None) -> dict:
    """Validate the forwarded envelope and invoke one narrow messages operation."""
    request_id = request.get("request_id") if isinstance(request, dict) else None
    if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
        request_id = None
    if not isinstance(request, dict) or set(request) - _ENVELOPE_KEYS - _OPTIONAL_KEYS or not _ENVELOPE_KEYS.issubset(request):
        return _reject(request_id, "INVALID_ENVELOPE", "Request envelope has missing or unsupported fields.")
    if request["protocol"] != "jems.request.v1":
        return _reject(request_id, "UNSUPPORTED_PROTOCOL", "Request protocol is not supported.")
    if not isinstance(request_id, str):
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
    if request.get("capability") == "messages.health":  # the status panel's cheap check (shared/broker/tool_health.py)
        return tool_health.respond(request_id, request, "messages", target_instance or os.environ.get(TARGET_INSTANCE_ENV), _response, _reject)
    if not isinstance(request["capability"], str) or request["capability"] not in {
        "messages.create_draft",
        "messages.create_reply_draft",
        "messages.send_notification",
        "messages.send_message",
        "messages.post_message",
        "messages.sweep_messages",
        "messages.mark_read",
        "messages.list_folder",
        "messages.get_message",
        "messages.get_message_attachments",
        "messages.get_message_body",
        "messages.search_conversation",
        "messages.move_message",
        "messages.move_conversation",
        "messages.render_message_pdf",
        "messages.find_root_folder",
        "messages.ensure_folder_path",
        "messages.list_child_folders",
        "messages.move_folder",
        "messages.rename_folder",
        "messages.list_inbox_rules",
        "messages.update_inbox_rule_folders",
        "messages.tag_message",
        "messages.get_unsubscribe_info",
        "messages.unsubscribe",
        "messages.delete_message",
        "messages.delete_draft",
        "messages.mark_spam",
    }:
        return _reject(request_id, "UNKNOWN_CAPABILITY", "This handler does not expose the requested capability.")
    instance = target_instance or os.environ.get(TARGET_INSTANCE_ENV)
    if not isinstance(instance, str) or not _IDENTIFIER_RE.fullmatch(instance):
        return _reject(request_id, "INVALID_TARGET", "The hub did not provide a valid target instance.")

    data = request["input"]
    if request["capability"] == "messages.send_message":
        required = {"to", "subject", "body", "commit"}
        allowed = required | {"cc", "bcc", "body_format", "attachments"}
        if (
            request["caller"] not in _SEND_MESSAGE_CALLERS
            or not isinstance(data, dict)
            or not required.issubset(data)
            or set(data) - allowed
            or not isinstance(data["to"], list) or not data["to"]
            or len(data["to"]) > 100
            or not all(isinstance(item, str) and item.strip() and len(item) <= 320 for item in data["to"])
            or any(not isinstance(data.get(key, []), list)
                   or len(data.get(key, [])) > 100
                   or not all(isinstance(item, str) and item.strip() and len(item) <= 320
                              for item in data.get(key, []))
                   for key in ("cc", "bcc"))
            or not isinstance(data["subject"], str) or len(data["subject"]) > 1000
            or not isinstance(data["body"], str) or len(data["body"]) > 200000
            or not isinstance(data["commit"], bool)
            or data.get("body_format", "text") not in ("text", "html")
            or not isinstance(data.get("body_format", "text"), str)
            or not isinstance(data.get("attachments", []), list)
            or len(data.get("attachments", [])) > 10
            or any(
                not isinstance(item, dict)
                or not {"name", "content_base64"}.issubset(item)
                or set(item) - {"name", "content_base64", "content_type"}
                or not isinstance(item.get("name"), str) or not item["name"].strip()
                or len(item["name"]) > 255
                or not isinstance(item.get("content_base64"), str)
                or len(item["content_base64"]) > 4_000_000
                or ("content_type" in item and (
                    not isinstance(item["content_type"], str) or len(item["content_type"]) > 255
                ))
                for item in data.get("attachments", [])
            )
        ):
            return _reject(request_id, "INVALID_INPUT", "Composed message input is invalid or outside its limits.")
        try:
            message = mail_ops.send_message(
                request["client"], instance, data["to"], data["subject"], data["body"],
                cc_addresses=data.get("cc"), bcc_addresses=data.get("bcc"),
                attachments=data.get("attachments"), body_format=data.get("body_format", "text"),
                commit=data["commit"],
            )
        except (LookupError, PermissionError, ValueError, NotImplementedError) as error:
            return _reject(request_id, "OPERATION_REJECTED", str(error))
        except Exception as error:
            print(f"messages send request failed: {type(error).__name__}: {error}", file=sys.stderr)
            return _response(request_id, "failed", error={
                "code": "OPERATION_FAILED", "message": "The composed-message operation failed.",
                "retryable": False,
            })
        return _response(request_id, "succeeded", result={"message": message})
    elif request["capability"] == "messages.post_message":
        if request["caller"] not in _POST_MESSAGE_CALLERS:
            return _reject(request_id, "INVALID_CALLER", "This caller may not post messages.")
        allowed = {"target", "body", "body_format", "subject", "mentions", "card", "commit"}
        mentions = data.get("mentions", []) if isinstance(data, dict) else None
        if (
            not isinstance(data, dict)
            or not {"target", "body", "commit"}.issubset(data)
            or set(data) - allowed
            or not isinstance(data["target"], str) or not _IDENTIFIER_RE.fullmatch(data["target"])
            or len(data["target"]) > 64
            or not isinstance(data["body"], str) or len(data["body"]) > _POST_BODY_MAX
            or not isinstance(data["commit"], bool)
            or data.get("body_format", "text") not in ("text", "html")
            or not isinstance(data.get("subject", ""), str) or len(data.get("subject", "")) > 255
            or not isinstance(mentions, list) or len(mentions) > 20
            or any(
                not isinstance(item, dict)
                or set(item) != {"id", "user_id", "display_name"}
                or not isinstance(item["id"], int) or isinstance(item["id"], bool)
                or not 0 <= item["id"] <= 19
                or not isinstance(item["user_id"], str) or not item["user_id"].strip()
                or len(item["user_id"]) > 128
                or not isinstance(item["display_name"], str) or not item["display_name"].strip()
                or len(item["display_name"]) > 256
                for item in mentions
            )
            or ("card" in data and (
                not isinstance(data["card"], dict) or data["card"].get("type") != "AdaptiveCard"
                or len(json.dumps(data["card"])) > _POST_BODY_MAX
            ))
        ):
            return _reject(request_id, "INVALID_INPUT", "Post input is invalid or outside its limits.")
        try:
            post = mail_ops.post_message(
                request["client"], instance, data["target"], data["body"],
                body_format=data.get("body_format", "text"), subject=data.get("subject", ""),
                mentions=data.get("mentions"), card=data.get("card"), commit=data["commit"],
            )
        except NotImplementedError as error:
            return _reject(request_id, "CAPABILITY_UNAVAILABLE", str(error))
        except mail_ops.teams_client.TeamsOutcomeUnknown as error:
            print(f"messages post outcome unknown: {error}", file=sys.stderr)
            return _response(request_id, "failed", error={
                "code": "OUTCOME_UNKNOWN",
                "message": "The post may or may not have been delivered; check before posting again.",
                "retryable": False,
            })
        except (LookupError, PermissionError, ValueError) as error:
            return _reject(request_id, "OPERATION_REJECTED", str(error))
        except Exception as error:
            print(f"messages post request failed: {type(error).__name__}: {error}", file=sys.stderr)
            return _response(request_id, "failed", error={
                "code": "OPERATION_FAILED", "message": "The post failed.", "retryable": False,
            })
        return _response(request_id, "succeeded", result={"post": post})
    elif request["capability"] == "messages.send_notification":
        if request["caller"] != "register":
            return _reject(request_id, "INVALID_CALLER", "Only #register may send configured notifications.")
        if (
            not isinstance(data, dict)
            or not {"notification_type", "commit"}.issubset(data)
            or not isinstance(data["notification_type"], str)
            or not _IDENTIFIER_RE.fullmatch(data["notification_type"])
            or data["commit"] is not True
        ):
            return _reject(
                request_id, "INVALID_INPUT",
                "Notification input requires notification_type and commit=true.",
            )
        try:
            instance_config = _messages_instance_config(request["client"], instance)
        except LookupError as error:
            return _reject(request_id, "OPERATION_REJECTED", str(error))
        except ValueError as error:
            return _reject(request_id, "INVALID_INPUT", str(error))

        if instance_config.get("connector") == "gravity-forms":
            # Gravity Forms is a pre-authored TEMPLATE OBJECT jems triggers by
            # id - it renders and sends itself; no notification_templates
            # lookup or recipient is needed or accepted on this path.
            if (
                set(data) != {"entry_id", "notification_type", "commit"}
                or not isinstance(data.get("entry_id"), str)
                or not data["entry_id"].isascii()
                or not data["entry_id"].isdigit()
                or len(data["entry_id"]) > 32
            ):
                return _reject(
                    request_id, "INVALID_INPUT",
                    "A Gravity Forms notification requires a numeric entry_id, "
                    "notification_type, and commit=true - no recipient/merge_values.",
                )
            try:
                notification_client = connector_loader.build_client("gravity-forms", instance_config)[0]
                notification_client.send_notification(data["entry_id"], data["notification_type"])
            except (LookupError, PermissionError, ValueError, connector_loader.ConnectorError) as error:
                return _reject(request_id, "OPERATION_REJECTED", str(error))
            except Exception as error:
                print(f"messages notification request failed: {type(error).__name__}: {error}", file=sys.stderr)
                return _response(request_id, "failed", error={
                    "code": "OPERATION_FAILED", "message": "The notification operation failed.",
                    "retryable": False,
                })
            return _response(request_id, "succeeded", result={"sent": True})

        if (
            set(data) - {"notification_type", "commit", "recipient", "merge_values"}
            or not {"recipient", "merge_values"}.issubset(data)
            or not isinstance(data["recipient"], str) or not data["recipient"].strip()
            or not isinstance(data["merge_values"], dict)
        ):
            return _reject(
                request_id, "INVALID_INPUT",
                "A non-Gravity-Forms notification requires notification_type, commit, "
                "recipient, and merge_values - no entry_id.",
            )
        try:
            subject, body = notification_templates.render_notification(
                request["client"], data["notification_type"], data["merge_values"],
            )
        except notification_templates.NotificationTemplateError as error:
            return _reject(request_id, "OPERATION_REJECTED", str(error))
        try:
            mail_ops.send_message(
                request["client"], instance, [data["recipient"]], subject, body, commit=data["commit"],
            )
        except (LookupError, PermissionError, ValueError, NotImplementedError) as error:
            return _reject(request_id, "OPERATION_REJECTED", str(error))
        except Exception as error:
            print(f"messages notification request failed: {type(error).__name__}: {error}", file=sys.stderr)
            return _response(request_id, "failed", error={
                "code": "OPERATION_FAILED", "message": "The notification operation failed.",
                "retryable": False,
            })
        return _response(request_id, "succeeded", result={"sent": True})
    elif request["capability"] == "messages.create_draft":
        if (
            not isinstance(data, dict)
            or not {"to", "subject", "body"}.issubset(data)
            or set(data) - {"to", "subject", "body", "attachments"}
            or not isinstance(data["to"], list)
            or not data["to"]
            or not all(isinstance(address, str) and address.strip() for address in data["to"])
            or not isinstance(data["subject"], str)
            or not isinstance(data["body"], str)
            or not isinstance(data.get("attachments", []), list)
            or len(data.get("attachments", [])) > 10
            or any(
                not isinstance(item, dict)
                or not {"name", "content_base64"}.issubset(item)
                or set(item) - {"name", "content_base64", "content_type"}
                or not isinstance(item.get("name"), str)
                or not item["name"].strip()
                or len(item["name"]) > 255
                or not isinstance(item.get("content_base64"), str)
                or len(item["content_base64"]) > 4000000
                or ("content_type" in item and (
                    not isinstance(item["content_type"], str) or len(item["content_type"]) > 255
                ))
                for item in data.get("attachments", [])
            )
        ):
            return _reject(request_id, "INVALID_INPUT", "Draft input must contain recipients, subject, body, and bounded attachments only.")
        try:
            draft_id = mail_ops.create_draft(
                request["client"], instance, data["to"], data["subject"], data["body"],
                attachments=data.get("attachments"),
            )
        except NotImplementedError:
            return _reject(request_id, "CAPABILITY_UNAVAILABLE", "The configured messages instance cannot create drafts.")
        except ValueError as error:
            return _reject(request_id, "INVALID_INPUT", str(error))
        return _response(request_id, "succeeded", result={"draft_id": draft_id})
    elif request["capability"] == "messages.create_reply_draft":
        allowed_fields = {"message_id", "comment", "body_format", "signature_profile", "to", "cc"}
        if (
            not isinstance(data, dict)
            or not {"message_id", "comment"}.issubset(data)
            or set(data) - allowed_fields
            or not isinstance(data["message_id"], str)
            or not data["message_id"].strip()
            or not isinstance(data["comment"], str)
            or ("body_format" in data and data["body_format"] not in ("text", "html"))
            or ("signature_profile" in data and (
                not isinstance(data["signature_profile"], str) or not data["signature_profile"]
            ))
            or any(
                key in data and (
                    not isinstance(data[key], list)
                    or not data[key]
                    or not all(isinstance(address, str) and address.strip() for address in data[key])
                )
                for key in ("to", "cc")
            )
        ):
            return _reject(request_id, "INVALID_INPUT", "Reply input must contain a message and comment with optional format, recipients, and signature.")
        try:
            reply_options = {}
            if "body_format" in data:
                reply_options["body_format"] = data["body_format"]
            draft_id = mail_ops.create_reply_draft(
                request["client"],
                instance,
                data["message_id"],
                data["comment"],
                signature_profile=data.get("signature_profile"),
                to_addresses=data.get("to"),
                cc_addresses=data.get("cc"),
                **reply_options,
            )
        except NotImplementedError:
            return _reject(request_id, "CAPABILITY_UNAVAILABLE", "The configured messages instance cannot create reply drafts.")
        return _response(request_id, "succeeded", result={"draft_id": draft_id})
    elif request["capability"] == "messages.sweep_messages":
        if (
            not isinstance(data, dict)
            or set(data) != {"folder", "unread_only", "top"}
            or not isinstance(data["folder"], list)
            or not 0 <= len(data["folder"]) <= 20
            or not all(isinstance(folder, str) and folder.strip() for folder in data["folder"])
            or not isinstance(data["unread_only"], bool)
            or not isinstance(data["top"], int)
            or isinstance(data["top"], bool)
            or not 1 <= data["top"] <= 500
        ):
            return _reject(request_id, "INVALID_INPUT", "Mailbox sweep input must contain a folder path, unread_only, and top only.")
        messages = mail_ops.sweep_messages(
            request["client"],
            instance,
            data["folder"],
            unread_only=data["unread_only"],
            top=data["top"],
        )
        return _response(request_id, "succeeded", result={"messages": messages})
    elif request["capability"] == "messages.list_folder":
        if (
            not isinstance(data, dict)
            or set(data) != {"folder", "unread_only", "top", "include_flagged"}
            or not _valid_folder(data["folder"])
            or not isinstance(data["unread_only"], bool)
            or not isinstance(data["top"], int) or isinstance(data["top"], bool)
            or not 1 <= data["top"] <= 500
            or not isinstance(data["include_flagged"], bool)
        ):
            return _reject(request_id, "INVALID_INPUT", "Folder listing input is invalid.")
        try:
            messages = mail_ops.find_folder_messages(
                request["client"], instance, data["folder"],
                unread_only=data["unread_only"], top=data["top"],
            )
        except NotImplementedError as error:
            # For example, unread_only on Teams, which has no read state.
            return _reject(request_id, "CAPABILITY_UNAVAILABLE", str(error))
        if data["include_flagged"]:
            try:
                flagged = mail_ops.find_flagged_messages(
                    request["client"], instance, data["folder"], top=data["top"],
                )
            except NotImplementedError:
                return _reject(
                    request_id, "CAPABILITY_UNAVAILABLE",
                    "The configured messages instance cannot list flagged messages.",
                )
            seen = {message.id for message in messages}
            for message in flagged:
                if message.id not in seen:
                    messages.append(message)
                    seen.add(message.id)
        return _response(request_id, "succeeded", result={
            "messages": [mail_ops.message_to_dict(message) for message in messages],
        })
    elif request["capability"] == "messages.get_message":
        if (
            not isinstance(data, dict)
            or set(data) != {"message_id"}
            or not _valid_identifier(data["message_id"])
        ):
            return _reject(request_id, "INVALID_INPUT", "Message lookup requires a message_id only.")
        message = mail_ops.get_message(request["client"], instance, data["message_id"])
        return _response(request_id, "succeeded", result={
            "message": mail_ops.message_to_dict(message),
        })
    elif request["capability"] == "messages.get_message_attachments":
        if (
            request["caller"] not in {"register", "go", "bookkeeping"}
            or not isinstance(data, dict)
            or set(data) != {"message_id"}
            or not _valid_identifier(data["message_id"])
        ):
            return _reject(
                request_id, "INVALID_INPUT",
                "Attachment lookup requires a message_id only.",
            )
        try:
            attachments = mail_ops.get_message_attachments(
                request["client"], instance, data["message_id"],
            )
        except NotImplementedError:
            return _reject(
                request_id, "CAPABILITY_UNAVAILABLE",
                "The configured messages instance cannot read message attachments.",
            )
        bounded = []
        for attachment in attachments:
            # Two real raw shapes land here, never normalized at the
            # client level (see gmail_client.py's own get_message_
            # attachments() docstring for why Gmail's IS already
            # normalized, unlike Outlook's raw Graph dict) - accept
            # either rather than assuming one provider's shape:
            # Graph's own fileAttachment ("name"/"contentType"/
            # "contentBytes", marked by "@odata.type"), or the already-
            # normalized shape ("name"/"content_type"/"content_base64").
            if not isinstance(attachment, dict):
                return _reject(
                    request_id, "INVALID_ATTACHMENT",
                    "The message has an unsupported or oversized attachment.",
                )
            is_graph = attachment.get("@odata.type") == "#microsoft.graph.fileAttachment"
            name = attachment.get("name")
            content_type = attachment.get("contentType") if is_graph else attachment.get("content_type")
            content_base64 = attachment.get("contentBytes") if is_graph else attachment.get("content_base64")
            if (
                not isinstance(name, str) or len(name) > 255
                or not isinstance(content_type, str)
                or not isinstance(content_base64, str)
                or len(content_base64) > 4000000
                or len(bounded) >= 10
            ):
                return _reject(
                    request_id, "INVALID_ATTACHMENT",
                    "The message has an unsupported or oversized attachment.",
                )
            bounded.append({
                "name": name,
                "content_type": content_type,
                "content_base64": content_base64,
            })
        return _response(request_id, "succeeded", result={"attachments": bounded})
    elif request["capability"] == "messages.get_message_body":
        if (
            not isinstance(data, dict)
            or set(data) != {"message_id"}
            or not _valid_identifier(data["message_id"])
        ):
            return _reject(request_id, "INVALID_INPUT", "Message body lookup requires a message_id only.")
        body = mail_ops.get_message_body_text(request["client"], instance, data["message_id"])
        return _response(request_id, "succeeded", result={"body": body})
    elif request["capability"] == "messages.search_conversation":
        if (
            not isinstance(data, dict)
            or set(data) != {"folder", "conversation_id", "top"}
            or not _valid_folder(data["folder"])
            or not _valid_identifier(data["conversation_id"])
            or not isinstance(data["top"], int) or isinstance(data["top"], bool)
            or not 1 <= data["top"] <= 100
        ):
            return _reject(request_id, "INVALID_INPUT", "Conversation-search input is invalid.")
        try:
            messages = mail_ops.search_messages_by_conversation(
                request["client"], instance, data["folder"], data["conversation_id"], top=data["top"],
            )
        except NotImplementedError:
            return _reject(
                request_id, "CAPABILITY_UNAVAILABLE",
                "The configured messages instance cannot search by conversation.",
            )
        return _response(request_id, "succeeded", result={
            "messages": [mail_ops.message_to_dict(message) for message in messages],
        })
    elif request["capability"] == "messages.move_message":
        if (
            not isinstance(data, dict)
            or set(data) - {"message_id", "destination", "skip_if_missing"}
            or not {"message_id", "destination"}.issubset(data)
            or not _valid_identifier(data["message_id"])
            or not _valid_folder(data["destination"])
            or ("skip_if_missing" in data and not isinstance(data["skip_if_missing"], bool))
        ):
            return _reject(request_id, "INVALID_INPUT", "Message move input is invalid.")
        try:
            new_id = mail_ops.move_message(
                request["client"], instance, data["message_id"], data["destination"],
                skip_if_missing=data.get("skip_if_missing", False),
            )
        except NotImplementedError:
            return _reject(request_id, "CAPABILITY_UNAVAILABLE", "The configured messages instance cannot move messages.")
        return _response(request_id, "succeeded", result={
            "moved": new_id is not None,
            "message_id": new_id,
        })
    elif request["capability"] == "messages.move_conversation":
        if (
            not isinstance(data, dict)
            or set(data) != {"conversation_id", "destination"}
            or not _valid_identifier(data["conversation_id"])
            or not _valid_folder(data["destination"])
        ):
            return _reject(request_id, "INVALID_INPUT", "Conversation move input is invalid.")
        try:
            moved_ids = mail_ops.move_conversation(
                request["client"], instance, data["conversation_id"], data["destination"],
            )
        except NotImplementedError:
            return _reject(request_id, "CAPABILITY_UNAVAILABLE", "The configured messages instance cannot move conversations.")
        return _response(request_id, "succeeded", result={"message_ids": moved_ids})
    elif request["capability"] == "messages.render_message_pdf":
        allowed_fields = {
            "subject", "from_address", "body", "from_name", "received_at", "cc_addresses",
        }
        if (
            not isinstance(data, dict)
            or not {"subject", "from_address", "body"}.issubset(data)
            or set(data) - allowed_fields
            or any(
                not isinstance(data[key], str) or len(data[key]) > max_length
                for key, max_length in (
                    ("subject", 1000), ("from_address", 500), ("body", 200_000),
                )
            )
            or any(
                key in data and (not isinstance(data[key], str) or len(data[key]) > 1000)
                for key in ("from_name", "received_at")
            )
            or ("cc_addresses" in data and (
                not isinstance(data["cc_addresses"], list)
                or len(data["cc_addresses"]) > 100
                or not all(isinstance(address, str) and len(address) <= 500
                           for address in data["cc_addresses"])
            ))
        ):
            return _reject(request_id, "INVALID_INPUT", "Message PDF input is invalid.")
        message = SimpleNamespace(
            subject=data["subject"],
            from_address=data["from_address"],
            from_name=data.get("from_name", ""),
            received_at=data.get("received_at", ""),
            cc_addresses=data.get("cc_addresses", []),
        )
        pdf_bytes = mail_ops.render_message_pdf(message, data["body"])
        if not isinstance(pdf_bytes, bytes) or not pdf_bytes or len(pdf_bytes) > 5 * 1024 * 1024:
            return _reject(request_id, "OUTPUT_TOO_LARGE", "Rendered message PDF exceeds the 5 MiB limit.")
        return _response(request_id, "succeeded", result={
            "pdf_base64": base64.b64encode(pdf_bytes).decode("ascii"),
        })
    elif request["capability"] == "messages.find_root_folder":
        if (
            request["caller"] != "register"
            or not isinstance(data, dict)
            or set(data) != {"display_name"}
            or not _valid_identifier(data["display_name"])
        ):
            return _reject(request_id, "INVALID_INPUT", "Root folder lookup requires a display_name only.")
        try:
            folder_id = mail_ops.find_root_folder(request["client"], instance, data["display_name"])
        except NotImplementedError:
            return _reject(request_id, "CAPABILITY_UNAVAILABLE", "The configured messages instance cannot manage folders.")
        return _response(request_id, "succeeded", result={"folder_id": folder_id})
    elif request["capability"] == "messages.ensure_folder_path":
        if (
            request["caller"] != "register"
            or not isinstance(data, dict)
            or set(data) != {"root_folder_id", "path_segments"}
            or not _valid_identifier(data["root_folder_id"])
            or not isinstance(data["path_segments"], list)
            or not 1 <= len(data["path_segments"]) <= 20
            or not all(isinstance(p, str) and p.strip() and len(p) <= 200 for p in data["path_segments"])
        ):
            return _reject(request_id, "INVALID_INPUT", "Folder path input requires a root_folder_id and 1-20 path_segments.")
        try:
            folder_id = mail_ops.ensure_folder_path(
                request["client"], instance, data["root_folder_id"], data["path_segments"],
            )
        except NotImplementedError:
            return _reject(request_id, "CAPABILITY_UNAVAILABLE", "The configured messages instance cannot manage folders.")
        return _response(request_id, "succeeded", result={"folder_id": folder_id})
    elif request["capability"] == "messages.list_child_folders":
        if (
            request["caller"] != "register"
            or not isinstance(data, dict)
            or set(data) != {"parent_folder_id"}
            or not _valid_identifier(data["parent_folder_id"])
        ):
            return _reject(request_id, "INVALID_INPUT", "Child-folder listing requires a parent_folder_id only.")
        try:
            folders = mail_ops.list_child_folders(request["client"], instance, data["parent_folder_id"])
        except NotImplementedError:
            return _reject(request_id, "CAPABILITY_UNAVAILABLE", "The configured messages instance cannot manage folders.")
        return _response(request_id, "succeeded", result={"folders": folders})
    elif request["capability"] == "messages.move_folder":
        if (
            request["caller"] != "register"
            or not isinstance(data, dict)
            or set(data) != {"folder_id", "destination_parent_id"}
            or not _valid_identifier(data["folder_id"])
            or not _valid_identifier(data["destination_parent_id"])
        ):
            return _reject(request_id, "INVALID_INPUT", "Folder move requires folder_id and destination_parent_id only.")
        try:
            mail_ops.move_folder(request["client"], instance, data["folder_id"], data["destination_parent_id"])
        except NotImplementedError:
            return _reject(request_id, "CAPABILITY_UNAVAILABLE", "The configured messages instance cannot manage folders.")
        return _response(request_id, "succeeded", result={"moved": True})
    elif request["capability"] == "messages.rename_folder":
        if (
            request["caller"] != "register"
            or not isinstance(data, dict)
            or set(data) != {"folder_id", "new_name"}
            or not _valid_identifier(data["folder_id"])
            or not isinstance(data["new_name"], str) or not data["new_name"].strip() or len(data["new_name"]) > 255
        ):
            return _reject(request_id, "INVALID_INPUT", "Folder rename requires folder_id and a bounded new_name only.")
        try:
            mail_ops.rename_folder(request["client"], instance, data["folder_id"], data["new_name"])
        except NotImplementedError:
            return _reject(request_id, "CAPABILITY_UNAVAILABLE", "The configured messages instance cannot manage folders.")
        return _response(request_id, "succeeded", result={"renamed": True})
    elif request["capability"] == "messages.list_inbox_rules":
        if request["caller"] != "register" or not isinstance(data, dict) or data != {}:
            return _reject(request_id, "INVALID_INPUT", "Inbox rule listing takes no input.")
        try:
            rules = mail_ops.list_inbox_rules(request["client"], instance)
        except NotImplementedError:
            return _reject(request_id, "CAPABILITY_UNAVAILABLE", "The configured messages instance cannot manage inbox rules.")
        return _response(request_id, "succeeded", result={"rules": rules})
    elif request["capability"] == "messages.update_inbox_rule_folders":
        allowed = {"rule_id", "move_to_folder_id", "copy_to_folder_id"}
        if (
            request["caller"] != "register"
            or not isinstance(data, dict)
            or "rule_id" not in data
            or set(data) - allowed
            or not _valid_identifier(data["rule_id"])
            or not any(key in data for key in ("move_to_folder_id", "copy_to_folder_id"))
            or any(
                key in data and not _valid_identifier(data[key])
                for key in ("move_to_folder_id", "copy_to_folder_id")
            )
        ):
            return _reject(
                request_id, "INVALID_INPUT",
                "Inbox rule update requires rule_id and at least one of move_to_folder_id/copy_to_folder_id.",
            )
        try:
            mail_ops.update_inbox_rule_folders(
                request["client"], instance, data["rule_id"],
                move_to_folder_id=data.get("move_to_folder_id"),
                copy_to_folder_id=data.get("copy_to_folder_id"),
            )
        except NotImplementedError:
            return _reject(request_id, "CAPABILITY_UNAVAILABLE", "The configured messages instance cannot manage inbox rules.")
        return _response(request_id, "succeeded", result={"updated": True})
    elif request["capability"] == "messages.tag_message":
        if (
            request["caller"] not in {"go", "register", "bookkeeping"}
            or not isinstance(data, dict)
            or set(data) != {"message_id", "categories"}
            or not _valid_identifier(data["message_id"])
            or not isinstance(data["categories"], list)
            or not 1 <= len(data["categories"]) <= 20
            or not all(isinstance(c, str) and c.strip() and len(c) <= 255 for c in data["categories"])
        ):
            return _reject(
                request_id, "INVALID_INPUT",
                "Tagging requires a message_id and 1-20 bounded, non-empty categories.",
            )
        try:
            mail_ops.tag_message(request["client"], instance, data["message_id"], data["categories"])
        except NotImplementedError:
            return _reject(request_id, "CAPABILITY_UNAVAILABLE", "The configured messages instance cannot tag messages.")
        except ValueError as error:
            return _reject(request_id, "INVALID_INPUT", str(error))
        return _response(request_id, "succeeded", result={"tagged": True})
    elif request["capability"] == "messages.get_unsubscribe_info":
        if (
            request["caller"] not in {"register", "go", "tasks"}
            or not isinstance(data, dict)
            or set(data) != {"message_id"}
            or not _valid_identifier(data["message_id"])
        ):
            return _reject(request_id, "INVALID_INPUT", "Unsubscribe lookup requires a message_id.")
        try:
            info = mail_ops.get_unsubscribe_info(request["client"], instance, data["message_id"])
        except NotImplementedError:
            return _reject(
                request_id, "CAPABILITY_UNAVAILABLE",
                "The configured messages instance cannot look up unsubscribe info.",
            )
        return _response(request_id, "succeeded", result=info)
    elif request["capability"] == "messages.unsubscribe":
        if (
            request["caller"] != "tasks"
            or not isinstance(data, dict)
            or set(data) != {"message_id", "commit"}
            or not _valid_identifier(data["message_id"])
            or data["commit"] is not True
        ):
            return _reject(
                request_id, "INVALID_INPUT",
                "Unsubscribe requires a message_id and explicit commit=true.",
            )
        try:
            result = mail_ops.unsubscribe_message(
                request["client"], instance, data["message_id"], commit=True,
            )
        except NotImplementedError:
            return _reject(
                request_id, "CAPABILITY_UNAVAILABLE",
                "The configured messages instance cannot look up unsubscribe info.",
            )
        except RuntimeError:
            return _response(request_id, "failed", error={
                "code": "UNSUBSCRIBE_OUTCOME_UNKNOWN",
                "message": "The one-click request failed or timed out; check the subscription status before retrying.",
                "retryable": False,
            })
        return _response(request_id, "succeeded", result=result)
    elif request["capability"] == "messages.delete_message":
        if (
            request["caller"] not in {"go", "tasks"}
            or not isinstance(data, dict)
            or set(data) != {"message_id"}
            or not _valid_identifier(data["message_id"])
        ):
            return _reject(request_id, "INVALID_INPUT", "Delete requires a message_id.")
        try:
            mail_ops.delete_message(request["client"], instance, data["message_id"])
        except NotImplementedError:
            return _reject(
                request_id, "CAPABILITY_UNAVAILABLE",
                "The configured messages instance cannot delete messages.",
            )
        return _response(request_id, "succeeded", result={"deleted": True})
    elif request["capability"] == "messages.delete_draft":
        if (
            request["caller"] != "register"
            or not isinstance(data, dict)
            or set(data) != {"message_id"}
            or not _valid_identifier(data["message_id"])
        ):
            return _reject(request_id, "INVALID_INPUT", "Draft deletion requires a message_id.")
        try:
            mail_ops.delete_draft(request["client"], instance, data["message_id"])
        except NotImplementedError:
            return _reject(
                request_id, "CAPABILITY_UNAVAILABLE",
                "The configured messages instance cannot delete drafts.",
            )
        except ValueError as error:
            return _reject(request_id, "INVALID_INPUT", str(error))
        return _response(request_id, "succeeded", result={"deleted": True})
    elif request["capability"] == "messages.mark_spam":
        if (
            request["caller"] not in {"go", "tasks"}
            or not isinstance(data, dict)
            or set(data) != {"message_id"}
            or not _valid_identifier(data["message_id"])
        ):
            return _reject(request_id, "INVALID_INPUT", "Spam marking requires a message_id.")
        try:
            mail_ops.mark_spam(request["client"], instance, data["message_id"])
        except NotImplementedError:
            return _reject(
                request_id, "CAPABILITY_UNAVAILABLE",
                "The configured messages instance cannot mark messages as spam.",
            )
        return _response(request_id, "succeeded", result={"marked_spam": True})
    else:
        if (
            not isinstance(data, dict)
            or set(data) != {"message_ids"}
            or not isinstance(data["message_ids"], list)
            or not 1 <= len(data["message_ids"]) <= 500
            or not all(isinstance(message_id, str) and message_id.strip() for message_id in data["message_ids"])
        ):
            return _reject(request_id, "INVALID_INPUT", "Mark-read input must contain 1-500 message_ids only.")
        mail_ops.mark_messages_read(request["client"], instance, data["message_ids"])
        return _response(request_id, "succeeded", result={"marked_count": len(data["message_ids"])})
    return _response(request_id, "succeeded", result={"draft_id": draft_id})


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
