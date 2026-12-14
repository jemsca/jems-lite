"""Computes which secrets a client's ENTIRE jems footprint needs - every tool, every instance, from their shared C:/clients/<client>/jems.json - and checks it against their .secrets-map.json."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Optional

JEMS_ROOT = next(
    p for p in Path(__file__).resolve().parents
    if (p / "requests" / "manifest.json").exists()
)
if str(JEMS_ROOT) not in sys.path:
    sys.path.insert(0, str(JEMS_ROOT))

from shared.config.connector_loader import resolve_auth_profile  # noqa: E402

REPO_ROOT = JEMS_ROOT
CONNECTORS_ROOT = JEMS_ROOT / "shared" / "connectors"
TOOL_PROVIDERS_ROOT = JEMS_ROOT / "tools"
CLIENTS_ROOT = Path(os.environ.get("JEMS_CLIENTS_ROOT", "C:/clients"))


def _load_json(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


# Connector manifests as required_secrets reads them, kept per process with
# the exact bytes they were parsed from (read again each time): one walk of
# a client's tools reads the same few manifests once per instance, and the
# #hub broker walks them on every call it makes. Only read, never changed.
_MANIFESTS: dict = {}


def _connector_manifest(path: Path) -> dict:
    with open(path, "rb") as f:
        raw = f.read()
    kept = _MANIFESTS.get(str(path))
    if kept is not None and kept[0] == raw:
        return kept[1]
    manifest = json.loads(raw.decode("utf-8"))
    _MANIFESTS[str(path)] = (raw, manifest)
    return manifest


def required_secrets(
    client: str, tool: Optional[str] = None, instance: Optional[str] = None,
    clients_root: Optional[Path] = None, config: Optional[dict] = None,
) -> list:
    """[{env, purpose, tool, instance}] - tool/instance are None for a
    connector-wide shared secret (needed once regardless of how many
    instances use that connector), otherwise the one instance that
    actually needs this particular env var name.

    `tool`/`instance` scope which parts of jems.json get walked at all -
    a shared secret still comes back (with tool/instance still None in
    the result, since it genuinely isn't instance-specific) whenever ANY
    instance matching the filter uses that connector; only the WALK is
    scoped, not the shape of what's returned. `instance` without `tool`
    is not meaningful (instance names aren't unique across tools) and is
    ignored unless `tool` is also given. `clients_root` defaults to
    `JEMS_CLIENTS_ROOT` (read at import). `config` is the client's
    `jems.json` already read by the caller (it is only read here, never
    changed), so a caller asking for several tools reads it once."""
    jems_cfg = config if config is not None else _load_json((clients_root or CLIENTS_ROOT) / client / "jems.json")

    required = []
    seen_envs = set()  # env NAME already added, regardless of source - dedups both a
                        # connector's own shared_secrets across instances AND a
                        # connection_ref_fields secret two instances happen to reuse
                        # the same value for (e.g. a client's admin/info both pointing
                        # client_secret_env at GRAPH_CLIENT_SECRET) - first occurrence
                        # wins; this computes WHICH env vars are required, not an
                        # audit of every place each one is used.

    for tool_name, tool_cfg in jems_cfg.get("tools", {}).items():
        if tool is not None and tool_name != tool:
            continue
        for instance_name, instance_cfg in tool_cfg.get("instances", {}).items():
            if tool is not None and instance is not None and instance_name != instance:
                continue
            if "connector" not in instance_cfg:
                if "provider_config" in instance_cfg:
                    continue
                for field, value in instance_cfg.items():
                    if not field.endswith("_env"):
                        continue
                    if value in seen_envs:
                        continue
                    seen_envs.add(value)
                    required.append({
                        "env": value,
                        "purpose": (f"{field} (tool: {tool_name}, instance: {instance_name} - "
                                    "no connector; tool-owned instance shape, e.g. #portal)"),
                        "tool": tool_name, "instance": instance_name,
                    })
                continue
            # An instance may list the external systems it draws on under
            # `sources` (#reports' reporting sources), each with its own
            # auth_profile and *_env names.
            for source_name, source_cfg in (instance_cfg.get("sources") or {}).items():
                if not isinstance(source_cfg, dict):
                    continue
                source_cfg = resolve_auth_profile(source_cfg, jems_cfg.get("auth_profiles"))
                for field, value in source_cfg.items():
                    if not field.endswith("_env") or not isinstance(value, str) or not value or value in seen_envs:
                        continue
                    seen_envs.add(value)
                    required.append({
                        "env": value,
                        "purpose": f"{field} (tool: {tool_name}, instance: {instance_name}, source: {source_name})",
                        "tool": tool_name, "instance": instance_name,
                    })
            # An instance with `environments` (connector_loader.
            # resolve_environment) needs every environment's secrets loaded,
            # not only the selected one's, so switching environment is a
            # config change alone.
            for env_name, env_cfg in (instance_cfg.get("environments") or {}).items():
                if not isinstance(env_cfg, dict):
                    continue
                for field, value in env_cfg.items():
                    if not field.endswith("_env") or not isinstance(value, str) or not value or value in seen_envs:
                        continue
                    seen_envs.add(value)
                    required.append({
                        "env": value,
                        "purpose": f"{field} (tool: {tool_name}, instance: {instance_name}, environment: {env_name})",
                        "tool": tool_name, "instance": instance_name,
                    })
            # A nested provider block (for example #iam's `microsoft_login`)
            # may name its own auth_profile and *_env fields; those secrets
            # belong to this instance too.
            for block_name, block_cfg in instance_cfg.items():
                if block_name in ("sources", "environments") or not isinstance(block_cfg, dict):
                    continue
                if "auth_profile" not in block_cfg and not any(k.endswith("_env") for k in block_cfg):
                    continue
                block_cfg = resolve_auth_profile(block_cfg, jems_cfg.get("auth_profiles"))
                for field, value in block_cfg.items():
                    if not field.endswith("_env") or not isinstance(value, str) or not value or value in seen_envs:
                        continue
                    seen_envs.add(value)
                    required.append({
                        "env": value,
                        "purpose": f"{field} (tool: {tool_name}, instance: {instance_name}, block: {block_name})",
                        "tool": tool_name, "instance": instance_name,
                    })
            instance_cfg = resolve_auth_profile(
                instance_cfg, jems_cfg.get("auth_profiles"),
            )
            for id_field in ("tenant_id_env", "client_id_env"):
                id_env = instance_cfg.get(id_field)
                if isinstance(id_env, str) and id_env and id_env not in seen_envs:
                    seen_envs.add(id_env)
                    required.append({
                        "env": id_env,
                        "purpose": f"{id_field} (tool: {tool_name}, instance: {instance_name})",
                        "tool": tool_name, "instance": instance_name,
                    })
            connector_name = instance_cfg["connector"]
            manifest_path = CONNECTORS_ROOT / connector_name / "manifest.json"
            if not manifest_path.exists():
                tool_manifest_path = TOOL_PROVIDERS_ROOT / tool_name / "providers" / connector_name / "manifest.json"
                if tool_manifest_path.exists():
                    manifest_path = tool_manifest_path

            if not manifest_path.exists():
                # Some tool-owned providers have a manifest alongside their
                # implementation; others wrap a shared hub connector and
                # declare no manifest of their own. For the latter, use this
                # family's established naming convention: each instance_cfg
                # key ending in "_env" names a required secret.
                for field, value in instance_cfg.items():
                    if not field.endswith("_env"):
                        continue
                    if value in seen_envs:
                        continue
                    seen_envs.add(value)
                    required.append({
                        "env": value,
                        "purpose": (f"{field} (tool: {tool_name}, instance: {instance_name}, "
                                    f"connector: {connector_name!r} - tool-owned, not jems-engine-centralized)"),
                        "tool": tool_name, "instance": instance_name,
                    })
                continue

            manifest = _connector_manifest(manifest_path)

            for secret in manifest.get("shared_secrets", []):
                if secret["env"] in seen_envs:
                    continue
                seen_envs.add(secret["env"])
                required.append({
                    "env": secret["env"], "purpose": secret["purpose"], "tool": None, "instance": None,
                })

            for field_cfg in manifest.get("connection_ref_fields", []):
                if field_cfg["kind"] != "secret_env_name":
                    continue
                field = field_cfg["field"]
                if field not in instance_cfg:
                    continue  # a missing field is a config-shape problem, not this function's job
                env_name = instance_cfg[field]
                if env_name in seen_envs:
                    continue
                seen_envs.add(env_name)
                required.append({
                    "env": env_name,
                    "purpose": f"{field_cfg.get('purpose', field)} (tool: {tool_name}, instance: {instance_name})",
                    "tool": tool_name, "instance": instance_name,
                })
    return required


def check(
    client: str, tool: Optional[str] = None, instance: Optional[str] = None, write_stub: bool = False
) -> int:
    secrets_map_path = CLIENTS_ROOT / client / ".secrets-map.json"
    secrets_map = {"provider": "bitwarden", "items": []}
    if secrets_map_path.exists():
        secrets_map = _load_json(secrets_map_path)

    existing_envs = {item["env"] for item in secrets_map.get("items", [])}
    missing = [r for r in required_secrets(client, tool=tool, instance=instance) if r["env"] not in existing_envs]

    if not missing:
        print(f"All required secrets for client {client!r} are present in {secrets_map_path}.")
        return 0

    print(f"Missing {len(missing)} secret(s) for client {client!r}:")
    for m in missing:
        print(f"  {m['env']} - {m['purpose']}")

    if write_stub:
        secrets_map.setdefault("items", [])
        for m in missing:
            secrets_map["items"].append({"env": m["env"], "item": "TODO - vault item name", "field": "TODO"})
        with open(secrets_map_path, "w", encoding="utf-8") as f:
            json.dump(secrets_map, f, indent=2)
            f.write("\n")
        print(f"Wrote {len(missing)} stub entries to {secrets_map_path} - fill in real item/field names.")

    return 1


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--client", required=True)
    parser.add_argument("--tool", help="scope to one tool (e.g. tasks) instead of this client's entire footprint")
    parser.add_argument("--context", help="scope further to one instance within --tool (ignored without --tool)")
    parser.add_argument("--write-stub", action="store_true")
    parser.add_argument(
        "--list-env-names", action="store_true",
        help="print just the required env var names, one per line, no other output - for scripting "
             "(e.g. Load-jemsSecrets.ps1's own -Tool/-Context partial load)",
    )
    args = parser.parse_args(argv)
    if args.list_env_names:
        for r in required_secrets(args.client, tool=args.tool, instance=args.context):
            print(r["env"])
        return 0
    return check(args.client, tool=args.tool, instance=args.context, write_stub=args.write_stub)


if __name__ == "__main__":
    sys.exit(main())
