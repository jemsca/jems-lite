"""Build #photos' configured provider for one client/instance - generic dispatch by the instance's own `connector` field, same shape `tools/files/files_factory.py` already uses."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

REPO_ROOT = Path(__file__).resolve().parent
JEMS_ROOT = next(
    p for p in REPO_ROOT.parents
    if (p / "requests" / "manifest.json").exists()
)
CLIENTS_ROOT = Path(os.environ.get("JEMS_CLIENTS_ROOT", "C:/clients"))


def build_photos_provider(
    client: str, instance: str, clients_root: Optional[Path] = None,
) -> Any:
    root = clients_root or CLIENTS_ROOT
    with open(root / client / "jems.json", encoding="utf-8") as f:
        config = json.load(f)
    instances = config.get("tools", {}).get("photos", {}).get("instances", {})
    if instance not in instances:
        raise ValueError(
            f"no {instance!r} photos instance configured for client {client!r} "
            "in jems.json tools.photos.instances")
    instance_cfg = instances[instance]
    connector = instance_cfg.get("connector")
    if connector == "google-oauth":
        sys.path.insert(0, str(REPO_ROOT / "providers" / "google-photos"))
        from google_photos_client import build_client_for_instance
        return build_client_for_instance(instance_cfg)
    if connector == "local":
        sys.path.insert(0, str(JEMS_ROOT))
        sys.path.insert(0, str(REPO_ROOT))
        from hub_files_provider import HubFilesProvider
        files_route = instance_cfg.get("files_route")
        files_provider = HubFilesProvider(client, files_route)
        base_path = None
        # files_route is a ROUTE ALIAS (tool_requests.*.target_routes),
        # not necessarily the #files instance's own name - resolving it
        # to the real instance reuses the authoritative resolver
        # (shared.broker.request_registry) rather than hand-rolling a
        # second copy of alias-resolution logic just for this cosmetic
        # local-path hint. A resolution failure (missing route, disabled
        # capability, caller not yet authorized) just means no hint -
        # shutterfly_sync() already refuses cleanly when base_path is None.
        from shared.broker import request_registry
        try:
            registry = request_registry.load_registry()
            capability = request_registry.find_capability("files.sweep_new_files", registry)
            resolved = request_registry.resolve_client_route(
                client, capability, "photos", root, route_alias=files_route,
            )
            files_instance_name = resolved["target_instance"]
        except request_registry.RequestRegistryError:
            files_instance_name = None
        files_instances = config.get("tools", {}).get("files", {}).get("instances", {})
        files_instance_cfg = files_instances.get(files_instance_name)
        if isinstance(files_instance_cfg, dict) and files_instance_cfg.get("connector") == "local_drive":
            raw_base_path = Path(files_instance_cfg.get("base_path", ""))
            base_path = raw_base_path if raw_base_path.is_absolute() else root / client / raw_base_path
        sys.path.insert(0, str(REPO_ROOT / "providers" / "local"))
        from local_photos_client import build_client_for_instance
        return build_client_for_instance(instance_cfg, files_provider, base_path=str(base_path) if base_path else None)
    if connector == "tropy":
        if "project_dir" in instance_cfg:
            project_dir = Path(instance_cfg["project_dir"])
            if not project_dir.is_absolute():
                instance_cfg = {**instance_cfg, "project_dir": str(root / client / project_dir)}
        sys.path.insert(0, str(REPO_ROOT / "providers" / "tropy"))
        from tropy_client import build_client_for_instance
        return build_client_for_instance(instance_cfg)
    if connector == "excel":
        sys.path.insert(0, str(JEMS_ROOT))
        sys.path.insert(0, str(REPO_ROOT))
        from hub_files_provider import HubFilesProvider
        files_provider = HubFilesProvider(client, instance_cfg.get("files_route"))
        sys.path.insert(0, str(REPO_ROOT / "providers" / "excel"))
        from excel_photos_client import build_client_for_instance
        return build_client_for_instance(instance_cfg, files_provider)
    raise ValueError(
        f"photos instance {client}/{instance} uses unsupported connector {connector!r} "
        "(supported: 'google-oauth', 'local', 'tropy', 'excel')")
