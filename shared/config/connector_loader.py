"""Centralizes what every tool used to hand-roll for itself: given a connector NAME (from a client's jems.json), import its implementation and build a real, ready-to-use client instance from one instance's own config block."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Optional, Tuple

CONNECTORS_ROOT = Path(__file__).resolve().parent.parent / "connectors"


def _env_lookup(name: str) -> Optional[str]:
    """Resolve a secret env var NAME, preferring a client-namespaced override over the bare name when one is active."""
    active_client = os.environ.get("JEMS_ACTIVE_CLIENT")
    if active_client:
        for namespaced in namespaced_env_names(active_client, name):
            if namespaced in os.environ:
                return os.environ[namespaced]
    return os.environ.get(name)


NAMESPACE_ROOT = "JEMSC"


def namespaced_env_names(client: str, name: str) -> list:
    """The client-namespaced copies of secret `name`, preferred first: `JEMSC_<CLIENT>_<name>`, then the old `<CLIENT>_<name>`, read for one release so values persisted before the change keep working."""
    upper = client.upper()
    return [f"{NAMESPACE_ROOT}_{re.sub(r'[^A-Z0-9]', '_', upper)}_{name}", f"{upper}_{name}"]


def resolve_secret(name: str) -> Optional[str]:
    """Public entry point for a caller that needs a secret's VALUE directly (not through `build_client()`'s own `connection_ref_fields` resolution) - same client-namespaced-override behaviour as every other secret read in this module gets from `_env_lookup()`."""
    return _env_lookup(name)


def require_env(name: str) -> str:
    """Like `resolve_secret()` but for a non-secret identifier a script cannot
    run without (a tenant id, client id, or SharePoint site id): exits with a
    message naming the missing variable instead of falling back to a
    client-specific literal baked into engine code."""
    value = _env_lookup(name)
    if not value:
        raise SystemExit(
            f"ERROR: {name} is not set. Set it in the environment "
            f"(see the client's env.json, exported by Load-jemsSecrets.ps1)."
        )
    return value


class ConnectorError(Exception):
    """A connector/manifest/config problem - never a network/API error
    (those stay whatever exception the connector's own module raises)."""


def resolve_identifier_envs(config: dict) -> dict:
    """Fill a literal `tenant_id`/`client_id` from `tenant_id_env`/`client_id_env`.

    Lets a client keep its Microsoft tenant/client identifiers in env vars
    (e.g. MICROSOFT_TENANT_ID/MICROSOFT_CLIENT_ID) instead of literals in
    jems.json, while every consumer that reads the literal field keeps
    working. An unset env var leaves the `_env` key in place and the literal
    absent, so a secrets scan (which never needs the values) never fails
    here; the consumer reports the missing field when it actually needs it.
    The `_env` keys are kept so required_secrets() still discovers them."""
    resolved = dict(config)
    for field in ("tenant_id", "client_id"):
        env_name = resolved.get(f"{field}_env")
        if field not in resolved and isinstance(env_name, str) and env_name:
            value = _env_lookup(env_name)
            if value:
                resolved[field] = value.strip()
    return resolved


def resolve_environment(instance_config: dict) -> dict:
    """Merge the selected `environments[environment]` fields into the instance.

    An instance without `environments` comes back unchanged. One with
    `environments` must name a configured `environment`; the chosen
    environment's fields must not repeat a field the instance sets itself."""
    environments = instance_config.get("environments")
    if environments is None:
        return dict(instance_config)
    if not isinstance(environments, dict) or not environments:
        raise ConnectorError("instance environments must be a non-empty mapping")
    selected = instance_config.get("environment")
    if not isinstance(selected, str) or selected not in environments:
        raise ConnectorError(
            f"instance environment must be one of {sorted(environments)}, not {selected!r}"
        )
    chosen = environments[selected]
    if not isinstance(chosen, dict) or not chosen:
        raise ConnectorError(f"environment {selected!r} must be a non-empty mapping of fields")
    config = {k: v for k, v in instance_config.items() if k not in ("environments", "environment")}
    collisions = sorted(set(chosen).intersection(config))
    if collisions:
        raise ConnectorError(
            f"environment {selected!r} conflicts with instance fields {collisions!r}"
        )
    return {**config, **chosen}


def resolve_auth_profile(instance_config: dict, auth_profiles: Optional[dict] = None) -> dict:
    """Expand an optional client-level auth profile into connector fields."""
    config = resolve_environment(instance_config)
    profile_name = config.pop("auth_profile", None)
    if profile_name is None:
        return resolve_identifier_envs(config)
    if not isinstance(profile_name, str) or not profile_name.strip():
        raise ConnectorError("instance auth_profile must be a non-empty string")
    if not isinstance(auth_profiles, dict):
        raise ConnectorError(
            f"auth_profile {profile_name!r} requires the client's auth_profiles mapping"
        )
    profile = auth_profiles.get(profile_name)
    if not isinstance(profile, dict) or not profile:
        raise ConnectorError(f"unknown or empty auth_profile {profile_name!r}")
    collisions = sorted(set(profile).intersection(config))
    if collisions:
        raise ConnectorError(
            f"auth_profile {profile_name!r} conflicts with instance fields {collisions!r}"
        )
    return resolve_identifier_envs({**profile, **config})


def _module_key(name: str, root: Path, suffix: str = "") -> str:
    """Make a connector module name unique per directory as well as per name.

    A tool-owned provider directory can reuse the same connector names as the
    hub root, and both may import a module of the same basename; without a
    root-scoped key the later import silently reuses the earlier module from
    sys.modules.
    """
    root_id = str(root.resolve())
    digest = hashlib.sha256(root_id.encode("utf-8")).hexdigest()[:12]
    return f"jems_connector_{name.replace('-', '_')}{suffix}_{digest}"


def _load_manifest(name: str, connectors_root: Path) -> dict:
    manifest_path = connectors_root / name / "manifest.json"
    if not manifest_path.exists():
        known = sorted(p.name for p in connectors_root.iterdir() if p.is_dir())
        raise ConnectorError(f"unknown connector {name!r} - known: {known}")
    with open(manifest_path, encoding="utf-8") as f:
        return json.load(f)


def load_connector_colors(name: str, connectors_root: Optional[Path] = None) -> dict:
    """A connector's own COLOR_CODES table (abstract color name -> that
    backend's wire format), from its sibling colors.py - same unique-
    module-name treatment as load_connector(), so two connectors' own
    colors.py files (same filename, different folders) never collide in
    sys.modules. Returns {} if the connector has no colors.py (fine -
    not every connector deals in colors, e.g. outlook/gravity-forms)."""
    root = connectors_root or CONNECTORS_ROOT
    module_name = _module_key(name, root, "_colors")
    connector_dir = root / name
    colors_path = connector_dir / "colors.py"
    if not colors_path.exists():
        return {}
    if module_name not in sys.modules:
        spec = importlib.util.spec_from_file_location(module_name, colors_path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
    return dict(sys.modules[module_name].COLOR_CODES)


def load_connector(name: str, connectors_root: Optional[Path] = None) -> Tuple[Any, dict]:
    """Imports <connectors_root>/<name>/<module>.py under a NAME UNIQUE to
    this connector (not a bare "import <module>"), so loading several
    connectors in one process never collides via sys.modules - real risk,
    since e.g. dynalist_client.py and markdown_client.py could in
    principle share an import name if this weren't namespaced."""
    root = connectors_root or CONNECTORS_ROOT
    manifest = _load_manifest(name, root)
    impl = manifest["implementation"]
    module_name = _module_key(name, root, f"_{impl['module']}")

    if module_name not in sys.modules:
        connector_dir = root / name
        sys.path.insert(0, str(connector_dir))
        spec = importlib.util.spec_from_file_location(module_name, connector_dir / f"{impl['module']}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)

    module = sys.modules[module_name]
    if "factory" in impl:
        target = getattr(module, impl["factory"])
    else:
        target = getattr(module, impl["class"])
    return target, manifest


def _resolve_field(field_cfg: dict, instance_config: dict) -> Any:
    """Only ever called once `build_client()` has already confirmed
    `field_cfg["field"]` is present in `instance_config` (required-or-not,
    both checked there) - no presence check here."""
    field = field_cfg["field"]
    raw = instance_config[field]

    if field_cfg["kind"] == "literal":
        return raw

    # kind == "secret_env_name": `raw` is an ENV VAR NAME, not the secret.
    pass_as = field_cfg.get("pass_as", "value")
    if pass_as == "name":
        return raw
    value = _env_lookup(raw)
    if value is None:
        raise ConnectorError(
            f"{raw!r} not set - dot-source Load-jemsSecrets.ps1 for this client first "
            f"(field {field!r} needs it)."
        )
    return value


def build_client(
    name: str,
    instance_config: dict,
    connectors_root: Optional[Path] = None,
    *,
    auth_profiles: Optional[dict] = None,
) -> Tuple[Any, Optional[str]]:
    target, manifest = load_connector(name, connectors_root)
    resolved_config = resolve_auth_profile(instance_config, auth_profiles)

    for secret in manifest.get("shared_secrets", []):
        value = _env_lookup(secret["env"])
        if value is None:
            raise ConnectorError(
                f"{secret['env']} not set - dot-source Load-jemsSecrets.ps1 for this client first."
            )
        # A shared secret isn't passed as an explicit ctor kwarg - the
        # connector's own implementation reads it directly via a bare
        # os.environ/os.getenv call (see this module's own docstring on
        # connection_ref_fields vs shared_secrets). Write the
        # active-client-resolved value back under the BARE name,
        # process-scope only, so that internal read sees the right value
        # too - otherwise only the presence check above would be namespace-
        # aware, not the value the connector actually ends up using.
        os.environ[secret["env"]] = value

    ctor_kwargs: dict = {}
    call_time_ref = None
    call_time_fields = 0

    for field_cfg in manifest.get("connection_ref_fields", []):
        if field_cfg["field"] not in resolved_config:
            if field_cfg.get("required", True):
                raise ConnectorError(f"instance config is missing required field {field_cfg['field']!r}")
            continue  # optional field, not set for THIS instance - just skip it, not an error
        value = _resolve_field(field_cfg, resolved_config)
        if field_cfg["binding"] == "constructor":
            ctor_kwargs[field_cfg.get("ctor_param", field_cfg["field"])] = value
        elif field_cfg["binding"] == "call":
            call_time_fields += 1
            call_time_ref = value
        else:
            raise ConnectorError(f"unknown binding {field_cfg['binding']!r} for field {field_cfg['field']!r}")

    if call_time_fields > 1:
        raise ConnectorError(
            f"connector {name!r} has {call_time_fields} call-bound fields - "
            f"build_client() only supports at most one (see this module's own docstring)."
        )

    return target(**ctor_kwargs), call_time_ref
