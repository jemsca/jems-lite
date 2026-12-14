"""Load the hub-owned capability allowlist and resolve a client's routes.

This is registry/configuration code only: it never invokes a target tool.
Capability definitions live in ``requests/manifest.json``; each client's
``jems.json`` selects an enabled target instance and allowed callers.
"""

from __future__ import annotations

import json
import math
import os
import pickle
import re
from pathlib import Path
from typing import Optional

REQUEST_MANIFEST = next(
    p for p in Path(__file__).resolve().parents
    if (p / "requests" / "manifest.json").exists()
) / "requests" / "manifest.json"
CLIENTS_ROOT = Path(os.environ.get("JEMS_CLIENTS_ROOT", "C:/clients"))

_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_CAPABILITY_RE = re.compile(r"^[a-z][a-z0-9_-]*\.[a-z][a-z0-9_-]*$")
_SCHEMA_KEYS = {
    "object": {"type", "properties", "required", "additionalProperties", "minProperties", "maxProperties"},
    "array": {"type", "items", "minItems", "maxItems"},
    "string": {"type", "minLength", "maxLength", "enum"},
    "boolean": {"type"},
    "integer": {"type", "minimum", "maximum"},
    "number": {"type", "minimum", "maximum"},
    "null": {"type"},
}
_CAPABILITY_KEYS = {"name", "target_tool", "effect", "input_schema", "requires", "stream", "batch"}
REQUIRES_DECLARATIONS = ("tool", "caller")
# `effect` says whether a capability changes anything. #hub's audit capture
# records committed writes; a capability that declares no effect is treated
# as a write, so a new one is recorded until someone classifies it.
EFFECTS = {"read", "write"}
_ROUTE_KEYS = {
    frozenset({"enabled", "target_tool", "target_instance", "allowed_callers"}),
    frozenset({"enabled", "target_tool", "target_routes", "allowed_callers"}),
    # A default `target_instance` (used when the caller sends no route alias) PLUS
    # `target_routes` for callers that name one - lets one capability serve existing
    # alias-less callers and a new, route-aware caller (e.g. #iam's own local table).
    frozenset({"enabled", "target_tool", "target_instance", "target_routes", "allowed_callers"}),
}


class RequestRegistryError(Exception):
    """Invalid capability metadata or client routing configuration."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _read_json(path: Path, description: str, error_code: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            value = json.load(f)
    except json.JSONDecodeError as e:
        raise RequestRegistryError(error_code, f"{description} contains invalid JSON.") from e
    if not isinstance(value, dict):
        raise RequestRegistryError(error_code, f"{description} must be a JSON object.")
    return value


# Each client's jems.json as resolve_client_route reads it, kept per process
# with the exact bytes it was parsed from (read again on every call): the
# broker resolves a route on every hub call. Only read here, never handed out.
_CLIENT_CONFIGS: dict = {}


def _client_config(path: Path, client: str) -> dict:
    with open(path, "rb") as f:
        raw = f.read()
    kept = _CLIENT_CONFIGS.get(str(path))
    if kept is not None and kept[0] == raw:
        return kept[1]
    try:
        value = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as e:
        raise RequestRegistryError("INVALID_CLIENT_CONFIG", f"Client {client!r} jems.json contains invalid JSON.") from e
    if not isinstance(value, dict):
        raise RequestRegistryError("INVALID_CLIENT_CONFIG", f"Client {client!r} jems.json must be a JSON object.")
    _CLIENT_CONFIGS[str(path)] = (raw, value)
    return value


def _finite_number(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) or (
        isinstance(value, float) and math.isfinite(value)
    )


def _validate_schema(schema: object, path: str) -> None:
    if not isinstance(schema, dict):
        raise RequestRegistryError("INVALID_MANIFEST", f"{path} must be a schema object.")
    if "anyOf" in schema:
        if set(schema) != {"anyOf"}:
            raise RequestRegistryError("INVALID_MANIFEST", f"{path} anyOf schemas cannot include other keys.")
        alternatives = schema["anyOf"]
        if not isinstance(alternatives, list) or not alternatives:
            raise RequestRegistryError("INVALID_MANIFEST", f"{path}.anyOf must be a non-empty list of schemas.")
        for index, alternative in enumerate(alternatives):
            _validate_schema(alternative, f"{path}.anyOf[{index}]")
        return
    schema_type = schema.get("type")
    if schema_type not in _SCHEMA_KEYS:
        raise RequestRegistryError("INVALID_MANIFEST", f"{path}.type is unsupported.")
    unknown = set(schema) - _SCHEMA_KEYS[schema_type]
    if unknown:
        raise RequestRegistryError("INVALID_MANIFEST", f"{path} has unsupported keys: {sorted(unknown)}.")

    if schema_type == "object":
        for key in ("minProperties", "maxProperties"):
            if key in schema and (
                not isinstance(schema[key], int) or isinstance(schema[key], bool) or schema[key] < 0
            ):
                raise RequestRegistryError("INVALID_MANIFEST", f"{path}.{key} must be a non-negative integer.")
        if (
            "minProperties" in schema and "maxProperties" in schema
            and schema["minProperties"] > schema["maxProperties"]
        ):
            raise RequestRegistryError(
                "INVALID_MANIFEST", f"{path}.minProperties cannot exceed maxProperties."
            )
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        if not isinstance(properties, dict) or not all(isinstance(key, str) for key in properties):
            raise RequestRegistryError("INVALID_MANIFEST", f"{path}.properties must be an object.")
        if not isinstance(required, list) or not all(isinstance(key, str) for key in required):
            raise RequestRegistryError("INVALID_MANIFEST", f"{path}.required must be a list of strings.")
        if len(required) != len(set(required)) or not set(required).issubset(properties):
            raise RequestRegistryError("INVALID_MANIFEST", f"{path}.required must uniquely name declared properties.")
        additional_properties = schema.get("additionalProperties")
        # `true` is an intentional, narrow escape hatch for a field whose
        # value is an opaque external payload with no practically finite
        # shape to enumerate here (e.g. a whole Gravity Forms form object,
        # which nests fields/choices/conditionalLogic arbitrarily deep and
        # has no $ref/recursion support in this schema vocabulary) - the
        # schema still gates everything AROUND it (capability name, caller,
        # target instance, sibling fields, required keys), and the target's
        # own request_handler.py independently validates the payload itself
        # before acting on it (see CONVENTIONS.md's "coordination plumbing,
        # not an authentication boundary"). It is not a general bypass: a
        # capability should still enumerate real structure whenever that
        # structure is actually finite (see tables.create_item/update_item's
        # own bounded-scalar `fields` shape for the common case).
        if additional_properties not in (False, True) and not isinstance(additional_properties, dict):
            raise RequestRegistryError(
                "INVALID_MANIFEST",
                f"{path}.additionalProperties must be false, true, or a schema object.",
            )
        for key, child_schema in properties.items():
            _validate_schema(child_schema, f"{path}.properties.{key}")
        if isinstance(additional_properties, dict):
            _validate_schema(additional_properties, f"{path}.additionalProperties")
    elif schema_type == "array":
        for key in ("minItems", "maxItems"):
            if key in schema and (
                not isinstance(schema[key], int) or isinstance(schema[key], bool) or schema[key] < 0
            ):
                raise RequestRegistryError("INVALID_MANIFEST", f"{path}.{key} must be a non-negative integer.")
        if "minItems" in schema and "maxItems" in schema and schema["minItems"] > schema["maxItems"]:
            raise RequestRegistryError("INVALID_MANIFEST", f"{path}.minItems cannot exceed maxItems.")
        if "items" in schema:
            _validate_schema(schema["items"], f"{path}.items")
    elif schema_type == "string":
        if "enum" in schema and (
            not isinstance(schema["enum"], list)
            or not schema["enum"]
            or any(not isinstance(value, str) for value in schema["enum"])
            or len(schema["enum"]) != len(set(schema["enum"]))
        ):
            raise RequestRegistryError(
                "INVALID_MANIFEST",
                f"{path}.enum must be a non-empty list of unique strings.",
            )
        for key in ("minLength", "maxLength"):
            if key in schema and (
                not isinstance(schema[key], int) or isinstance(schema[key], bool) or schema[key] < 0
            ):
                raise RequestRegistryError("INVALID_MANIFEST", f"{path}.{key} must be a non-negative integer.")
        if "minLength" in schema and "maxLength" in schema and schema["minLength"] > schema["maxLength"]:
            raise RequestRegistryError("INVALID_MANIFEST", f"{path}.minLength cannot exceed maxLength.")
    elif schema_type == "integer":
        for key in ("minimum", "maximum"):
            if key in schema and (not isinstance(schema[key], int) or isinstance(schema[key], bool)):
                raise RequestRegistryError("INVALID_MANIFEST", f"{path}.{key} must be an integer.")
        if "minimum" in schema and "maximum" in schema and schema["minimum"] > schema["maximum"]:
            raise RequestRegistryError("INVALID_MANIFEST", f"{path}.minimum cannot exceed maximum.")
    elif schema_type == "number":
        for key in ("minimum", "maximum"):
            if key in schema and (
                not _finite_number(schema[key])
            ):
                raise RequestRegistryError("INVALID_MANIFEST", f"{path}.{key} must be a finite number.")
        if "minimum" in schema and "maximum" in schema and schema["minimum"] > schema["maximum"]:
            raise RequestRegistryError("INVALID_MANIFEST", f"{path}.minimum cannot exceed maximum.")


# The validated manifest, kept per process with the exact bytes it was
# validated from: the broker reads the manifest on every hub call, and
# validating its schemas costs more than the call's own routing. The file
# is read again every time and validated again whenever its bytes differ.
# The #hub worker validates it once before forking (hub_worker._preload),
# so each request's process starts with it.
_VALIDATED: dict = {}


def load_registry(manifest_path: Optional[Path] = None) -> dict:
    """Return the validated ``jems.request.v1`` capability registry (a fresh
    copy each call, so a caller may change it)."""
    path = manifest_path or REQUEST_MANIFEST
    _registry(path)
    return pickle.loads(_VALIDATED[str(path)][2])


def shared_registry(manifest_path: Optional[Path] = None) -> dict:
    """The same registry as `load_registry`, shared within this process
    rather than copied: for the broker's own read-only use (routing, the
    gates, and secret scoping never change it). Callers must not change it."""
    return _registry(manifest_path or REQUEST_MANIFEST)


def _registry(path: Path) -> dict:
    if not path.is_file():
        raise RequestRegistryError("REGISTRY_UNAVAILABLE", "The request capability manifest is missing.")
    raw = path.read_bytes()
    kept = _VALIDATED.get(str(path))
    if kept is not None and kept[0] == raw:
        return kept[1]
    manifest = _validated(raw)
    _VALIDATED[str(path)] = (raw, manifest, pickle.dumps(manifest, protocol=pickle.HIGHEST_PROTOCOL))
    return manifest


def _validated(raw: bytes) -> dict:
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as e:
        raise RequestRegistryError("INVALID_MANIFEST", "Request capability manifest contains invalid JSON.") from e
    if not isinstance(manifest, dict):
        raise RequestRegistryError("INVALID_MANIFEST", "Request capability manifest must be a JSON object.")
    if manifest.get("protocol") != "jems.request.v1":
        raise RequestRegistryError("INVALID_MANIFEST", "Request capability manifest has an unsupported protocol.")
    capabilities = manifest.get("capabilities")
    if not isinstance(capabilities, list):
        raise RequestRegistryError("INVALID_MANIFEST", "Request capability manifest must contain a capabilities list.")

    names = set()
    for capability in capabilities:
        if not isinstance(capability, dict):
            raise RequestRegistryError("INVALID_MANIFEST", "Each capability definition must be an object.")
        name = capability.get("name")
        target_tool = capability.get("target_tool")
        if not isinstance(name, str) or not _CAPABILITY_RE.fullmatch(name):
            raise RequestRegistryError("INVALID_MANIFEST", "Each capability needs a qualified name.")
        if name in names:
            raise RequestRegistryError("INVALID_MANIFEST", f"Duplicate capability name {name!r}.")
        names.add(name)
        if not isinstance(target_tool, str) or not _IDENTIFIER_RE.fullmatch(target_tool):
            raise RequestRegistryError("INVALID_MANIFEST", f"Capability {name!r} needs a valid target_tool.")
        if not {"name", "target_tool", "input_schema"} <= set(capability) <= _CAPABILITY_KEYS:
            raise RequestRegistryError(
                "INVALID_MANIFEST",
                f"Capability {name!r} must declare name, target_tool, and input_schema, plus an optional effect, requires, stream, and batch.",
            )
        requires = capability.get("requires")
        if requires is not None and requires not in REQUIRES_DECLARATIONS and (
                not isinstance(requires, list) or not requires
                or not all(isinstance(k, str) and re.fullmatch(r"[a-z][a-z_]*\.[a-z][a-z_]*", k) for k in requires)):
            raise RequestRegistryError(
                "INVALID_MANIFEST",
                f"Capability {name!r} requires must be a non-empty list of permission keys, \"tool\", or \"caller\".")
        if "stream" in capability and not isinstance(capability["stream"], bool):
            raise RequestRegistryError("INVALID_MANIFEST", f"Capability {name!r} stream must be true or false.")
        if "effect" in capability and capability["effect"] not in EFFECTS:
            raise RequestRegistryError(
                "INVALID_MANIFEST", f"Capability {name!r} effect must be one of {sorted(EFFECTS)}.")
        _validate_schema(capability["input_schema"], f"capabilities[{name!r}].input_schema")
    _validate_aliases(manifest.get("aliases", {}), {c["name"]: c["target_tool"] for c in capabilities})
    by_name = {c["name"]: c for c in capabilities}
    for capability in capabilities:
        if "batch" in capability:
            _validate_batch(capability, by_name)
    return manifest


_BATCH_KEYS = {"items", "shared", "key", "with_key", "without_key"}


def _validate_batch(capability: dict, by_name: dict) -> None:
    """`batch`: the capability writes many rows that each stand for one
    call of a single-row write capability, e.g. `tables.upsert_items` for
    `tables.update_item` (a row with `key`) and `tables.create_item` (one
    without). `items` names the input's list of rows, and `shared` the input
    fields every row's single call also takes. The broker checks the
    caller's route for each single write it stands for and records one
    audit event per row, as the single call would (`batch_rows`)."""
    name, batch = capability["name"], capability["batch"]
    properties = capability["input_schema"].get("properties", {})
    if (not isinstance(batch, dict) or set(batch) != _BATCH_KEYS
            or not isinstance(batch["items"], str) or batch["items"] not in properties
            or not isinstance(batch["shared"], list)
            or not all(isinstance(k, str) and k in properties and k != batch["items"] for k in batch["shared"])
            or not isinstance(batch["key"], str) or not batch["key"]):
        raise RequestRegistryError(
            "INVALID_MANIFEST", f"Capability {name!r} batch must name its items, shared fields, and key.")
    if capability.get("effect", "write") != "write":
        raise RequestRegistryError("INVALID_MANIFEST", f"Capability {name!r} batch must be a write.")
    for role in ("with_key", "without_key"):
        single = by_name.get(batch[role])
        if (single is None or single["name"] == name or "batch" in single
                or single["target_tool"] != capability["target_tool"] or single.get("effect", "write") != "write"):
            raise RequestRegistryError(
                "INVALID_MANIFEST",
                f"Capability {name!r} batch {role} must name a single-row write of the same target tool.")


def batch_rows(capability: dict, input_data: object) -> Optional[list]:
    """For a `batch` capability, each row as the single call it stands for:
    `[(capability name, input), ...]` in order (the row's own fields plus
    the shared ones). None for any other capability or an input that is not
    a list of rows."""
    batch = capability.get("batch")
    if not isinstance(batch, dict) or not isinstance(input_data, dict):
        return None
    items = input_data.get(batch["items"])
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        return None
    shared = {k: input_data[k] for k in batch["shared"] if k in input_data}
    rows = []
    for item in items:
        single = batch["with_key"] if batch["key"] in item else batch["without_key"]
        rows.append((single, {**shared, **item}))
    return rows


def _validate_aliases(aliases: object, targets: dict) -> None:
    """`aliases` keeps old names working for one release after a rename:
    `tools` maps an old tool name to its new one, `capabilities` an old
    capability name to the new capability it stands for. Both capability
    names must be declared, for the same (new) target tool."""
    if not isinstance(aliases, dict) or set(aliases) - {"_README", "tools", "capabilities"}:
        raise RequestRegistryError("INVALID_MANIFEST", "aliases accepts only tools and capabilities.")
    tools = aliases.get("tools", {})
    if not isinstance(tools, dict) or not all(
        isinstance(old, str) and _IDENTIFIER_RE.fullmatch(old)
        and isinstance(new, str) and _IDENTIFIER_RE.fullmatch(new) and old != new and new not in tools
        for old, new in tools.items()
    ):
        raise RequestRegistryError("INVALID_MANIFEST", "aliases.tools must map old tool names to new ones.")
    capabilities = aliases.get("capabilities", {})
    if not isinstance(capabilities, dict):
        raise RequestRegistryError("INVALID_MANIFEST", "aliases.capabilities must be an object.")
    for old, new in capabilities.items():
        if old not in targets or new not in targets or old == new or new in capabilities:
            raise RequestRegistryError(
                "INVALID_MANIFEST", f"Capability alias {old!r} must name another declared capability.")
        if targets[old] != targets[new]:
            raise RequestRegistryError(
                "INVALID_MANIFEST", f"Capability alias {old!r} must target the same tool as {new!r}.")


def _aliases(registry: Optional[dict]) -> tuple[dict, dict]:
    aliases = (registry if registry is not None else shared_registry()).get("aliases", {})
    return aliases.get("tools", {}), aliases.get("capabilities", {})


def canonical_tool(name: str, registry: Optional[dict] = None) -> str:
    """A tool or caller name with a renamed tool's old name read as its new one."""
    return _aliases(registry)[0].get(name, name)


def tool_names(name: str, registry: Optional[dict] = None) -> list:
    """Every name a tool goes by: its current name first, then old names."""
    tools = _aliases(registry)[0]
    current = tools.get(name, name)
    return [current] + sorted(old for old, new in tools.items() if new == current)


def capability_names(name: str, registry: Optional[dict] = None) -> list:
    """Every name one capability goes by: `name` itself first, then the
    capability it is an old name for, then that capability's other old names."""
    capabilities = _aliases(registry)[1]
    current = capabilities.get(name, name)
    names = [name, current] + sorted(old for old, new in capabilities.items() if new == current)
    return list(dict.fromkeys(names))


def client_route_entry(tool_requests: object, name: str, registry: Optional[dict] = None):
    """A client's `tool_requests` entry for a capability: the one under its
    own name, else the one under another name it goes by (an old alias, or
    the new name for an old alias). Returns (key, entry), or (None, None)."""
    if not isinstance(tool_requests, dict):
        return None, None
    for key in capability_names(name, registry):
        if key in tool_requests:
            return key, tool_requests[key]
    return None, None


def capability_effect(capability: dict) -> str:
    """`read` or `write`; an unclassified capability counts as a write."""
    return capability.get("effect", "write")


def capability_streams(capability: dict) -> bool:
    """Whether a capability may stream its reply (`"stream": true`): a
    caller that asks gets its text in chunks before the final response
    (stream_protocol.py). Off unless declared."""
    return capability.get("stream") is True


def find_capability(name: str, registry: Optional[dict] = None) -> dict:
    """Return a declared capability or raise a stable unknown-capability error."""
    active_registry = registry if registry is not None else shared_registry()
    for capability in active_registry["capabilities"]:
        if capability["name"] == name:
            return capability
    raise RequestRegistryError("UNKNOWN_CAPABILITY", f"Unknown request capability {name!r}.")


def _validate_value(value: object, schema: dict, path: str) -> None:
    if "anyOf" in schema:
        for alternative in schema["anyOf"]:
            try:
                _validate_value(value, alternative, path)
                return
            except RequestRegistryError as error:
                if error.code != "INVALID_INPUT":
                    raise
        raise RequestRegistryError("INVALID_INPUT", f"{path} does not match any supported shape.")
    if "enum" in schema and value not in schema["enum"]:
        raise RequestRegistryError("INVALID_INPUT", f"{path} must be one of {schema['enum']!r}.")
    schema_type = schema["type"]
    if schema_type == "object":
        if not isinstance(value, dict):
            raise RequestRegistryError("INVALID_INPUT", f"{path} must be an object.")
        if len(value) < schema.get("minProperties", 0):
            raise RequestRegistryError("INVALID_INPUT", f"{path} has too few properties.")
        if len(value) > schema.get("maxProperties", float("inf")):
            raise RequestRegistryError("INVALID_INPUT", f"{path} has too many properties.")
        properties = schema.get("properties", {})
        for required in schema.get("required", []):
            if required not in value:
                raise RequestRegistryError("INVALID_INPUT", f"{path}.{required} is required.")
        extras = set(value) - set(properties)
        additional_properties = schema["additionalProperties"]
        if extras and additional_properties is False:
            raise RequestRegistryError("INVALID_INPUT", f"{path} contains unsupported field(s): {sorted(extras)}.")
        for key, child in value.items():
            child_schema = properties.get(key, additional_properties)
            if child_schema is True:
                continue
            _validate_value(child, child_schema, f"{path}.{key}")
    elif schema_type == "array":
        if not isinstance(value, list):
            raise RequestRegistryError("INVALID_INPUT", f"{path} must be an array.")
        if len(value) < schema.get("minItems", 0):
            raise RequestRegistryError("INVALID_INPUT", f"{path} has too few items.")
        if len(value) > schema.get("maxItems", float("inf")):
            raise RequestRegistryError("INVALID_INPUT", f"{path} has too many items.")
        if "items" in schema:
            for index, item in enumerate(value):
                _validate_value(item, schema["items"], f"{path}[{index}]")
    elif schema_type == "string":
        if not isinstance(value, str):
            raise RequestRegistryError("INVALID_INPUT", f"{path} must be a string.")
        if len(value) < schema.get("minLength", 0):
            raise RequestRegistryError("INVALID_INPUT", f"{path} is too short.")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise RequestRegistryError("INVALID_INPUT", f"{path} is too long.")
    elif schema_type == "boolean":
        if not isinstance(value, bool):
            raise RequestRegistryError("INVALID_INPUT", f"{path} must be a boolean.")
    elif schema_type == "integer":
        if not isinstance(value, int) or isinstance(value, bool):
            raise RequestRegistryError("INVALID_INPUT", f"{path} must be an integer.")
        if "minimum" in schema and value < schema["minimum"]:
            raise RequestRegistryError("INVALID_INPUT", f"{path} is below its minimum.")
        if "maximum" in schema and value > schema["maximum"]:
            raise RequestRegistryError("INVALID_INPUT", f"{path} exceeds its maximum.")
    elif schema_type == "number":
        if (
            not _finite_number(value)
        ):
            raise RequestRegistryError("INVALID_INPUT", f"{path} must be a finite number.")
        if "minimum" in schema and value < schema["minimum"]:
            raise RequestRegistryError("INVALID_INPUT", f"{path} is below its minimum.")
        if "maximum" in schema and value > schema["maximum"]:
            raise RequestRegistryError("INVALID_INPUT", f"{path} exceeds its maximum.")
    elif schema_type == "null":
        if value is not None:
            raise RequestRegistryError("INVALID_INPUT", f"{path} must be null.")


def validate_input(capability: dict, value: object) -> None:
    """Validate a request's input object against its declared schema."""
    _validate_value(value, capability["input_schema"], "input")


def resolve_client_route(
    client: str,
    capability: dict,
    caller: str,
    clients_root: Optional[Path] = None,
    route_alias: Optional[str] = None,
    registry: Optional[dict] = None,
) -> dict:
    """Resolve an enabled, caller-allowlisted route to an existing instance.

    The client route can select only an instance of the target tool declared
    by the hub manifest; no connector configuration is copied into the route.
    The manifest's `aliases` apply: a route under a capability's old (or new)
    name serves it, and a renamed tool's old name is accepted as the route's
    target_tool, as a caller in allowed_callers, and as its `tools` block.
    """
    active_registry = registry if registry is not None else shared_registry()
    if not isinstance(client, str) or not _IDENTIFIER_RE.fullmatch(client):
        raise RequestRegistryError("INVALID_CLIENT", "Client name is invalid.")
    if not isinstance(caller, str) or not _IDENTIFIER_RE.fullmatch(caller):
        raise RequestRegistryError("INVALID_CALLER", "Caller name is invalid.")

    config_path = (clients_root or CLIENTS_ROOT) / client / "jems.json"
    if not config_path.is_file():
        raise RequestRegistryError("CAPABILITY_DISABLED", "No client route is configured for this capability.")
    config = _client_config(config_path, client)
    requests = config.get("tool_requests", {})
    if not isinstance(requests, dict):
        raise RequestRegistryError("INVALID_CLIENT_CONFIG", "tool_requests must be an object.")
    _key, route = client_route_entry(requests, capability["name"], active_registry)
    if route is None:
        raise RequestRegistryError("CAPABILITY_DISABLED", "No client route is configured for this capability.")
    if not isinstance(route, dict) or frozenset(route) not in _ROUTE_KEYS:
        raise RequestRegistryError("INVALID_ROUTE", "Client capability route has an invalid shape.")
    if not isinstance(route["enabled"], bool):
        raise RequestRegistryError("INVALID_ROUTE", "Client route enabled must be a boolean.")
    if not route["enabled"]:
        raise RequestRegistryError("CAPABILITY_DISABLED", "Client capability route is disabled.")
    target_tool = route["target_tool"]
    allowed_callers = route["allowed_callers"]
    if not isinstance(target_tool, str) or not _IDENTIFIER_RE.fullmatch(target_tool):
        raise RequestRegistryError("INVALID_ROUTE", "Client route target_tool is invalid.")
    if canonical_tool(target_tool, active_registry) != canonical_tool(capability["target_tool"], active_registry):
        raise RequestRegistryError("TARGET_TOOL_MISMATCH", "Client route target_tool does not match the capability.")
    if (
        not isinstance(allowed_callers, list)
        or not all(isinstance(allowed, str) and _IDENTIFIER_RE.fullmatch(allowed) for allowed in allowed_callers)
        or len(allowed_callers) != len(set(allowed_callers))
    ):
        raise RequestRegistryError("INVALID_ROUTE", "Client route allowed_callers must be unique tool names.")
    if canonical_tool(caller, active_registry) not in {
        canonical_tool(allowed, active_registry) for allowed in allowed_callers
    }:
        raise RequestRegistryError("CALLER_NOT_ALLOWED", "The caller is not allowed to use this capability.")

    if "target_instance" in route and not (route_alias is not None and "target_routes" in route):
        if route_alias is not None:
            raise RequestRegistryError("INVALID_ROUTE", "A direct target route does not accept a route alias.")
        target_instance = route["target_instance"]
        if not isinstance(target_instance, str) or not _IDENTIFIER_RE.fullmatch(target_instance):
            raise RequestRegistryError("INVALID_ROUTE", "Client route target_instance is invalid.")
    else:
        if route_alias is None:
            raise RequestRegistryError("ROUTE_REQUIRED", "A configured logical route alias is required.")
        if not isinstance(route_alias, str) or not _IDENTIFIER_RE.fullmatch(route_alias):
            raise RequestRegistryError("INVALID_ROUTE", "Logical route alias is invalid.")
        target_routes = route["target_routes"]
        if not isinstance(target_routes, dict) or not target_routes:
            raise RequestRegistryError("INVALID_ROUTE", "Client target_routes must be a non-empty object.")
        for alias, instance in target_routes.items():
            if (
                not isinstance(alias, str) or not _IDENTIFIER_RE.fullmatch(alias)
                or not isinstance(instance, str) or not _IDENTIFIER_RE.fullmatch(instance)
            ):
                raise RequestRegistryError("INVALID_ROUTE", "Client target_routes must map valid aliases to instance names.")
        target_instance = target_routes.get(route_alias)
        if target_instance is None:
            raise RequestRegistryError("ROUTE_NOT_CONFIGURED", "The requested logical route is not configured.")

    tools = config.get("tools", {})
    if not isinstance(tools, dict):
        raise RequestRegistryError("INVALID_CLIENT_CONFIG", "tools must be an object.")
    target_tool = canonical_tool(capability["target_tool"], active_registry)
    target_instances = None
    for tool_name in tool_names(target_tool, active_registry):
        target_tool_config = tools.get(tool_name, {})
        if not isinstance(target_tool_config, dict):
            raise RequestRegistryError("INVALID_CLIENT_CONFIG", "Configured target tool must be an object.")
        instances = target_tool_config.get("instances", {})
        if isinstance(instances, dict) and target_instance in instances:
            target_instances = instances
            break
    if target_instances is None:
        raise RequestRegistryError("TARGET_INSTANCE_NOT_CONFIGURED", "The configured target instance does not exist.")
    if not isinstance(target_instances[target_instance], dict):
        raise RequestRegistryError("INVALID_CLIENT_CONFIG", "Configured target instance must be an object.")
    _check_instance_callers(target_instances[target_instance], caller, active_registry)
    return {"target_tool": target_tool, "target_instance": target_instance}


def _check_instance_callers(instance: dict, caller: str, active_registry: Optional[dict]) -> None:
    """A target instance may narrow who reaches it: its own `allowed_callers`
    list is checked on top of the capability route's, for every capability
    routed to it. #iam's own #tables instance lists only `iam`, so no other
    tool can read or write the identities through a shared tables route."""
    if "allowed_callers" not in instance:
        return
    narrowed = instance["allowed_callers"]
    if (not isinstance(narrowed, list) or not narrowed
            or not all(isinstance(allowed, str) and _IDENTIFIER_RE.fullmatch(allowed) for allowed in narrowed)):
        raise RequestRegistryError("INVALID_CLIENT_CONFIG",
                                   "A target instance's allowed_callers must be a non-empty list of tool names.")
    if canonical_tool(caller, active_registry) not in {canonical_tool(allowed, active_registry) for allowed in narrowed}:
        raise RequestRegistryError("CALLER_NOT_ALLOWED", "The caller is not allowed to use this target instance.")
