"""Build #files' configured provider for one client/instance."""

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

sys.path.insert(0, str(JEMS_ROOT))
sys.path.insert(0, str(JEMS_ROOT / "shared" / "connectors" / "google-drive"))
from shared.config import connector_loader  # noqa: E402


def build_files_provider(
    client: str, instance: str, clients_root: Optional[Path] = None,
) -> Any:
    root = clients_root or CLIENTS_ROOT
    with open(root / client / "jems.json", encoding="utf-8") as f:
        config = json.load(f)
    instances = config.get("tools", {}).get("files", {}).get("instances", {})
    if instance not in instances:
        raise ValueError(
            f"no {instance!r} files instance configured for client {client!r} "
            "in jems.json tools.files.instances")
    instance_cfg = instances[instance]
    connector = instance_cfg.get("connector")
    if connector == "google-drive":
        import google_drive_client
        return google_drive_client.build_client_for_instance(instance_cfg)
    if connector == "local_drive" and "base_path" in instance_cfg:
        base_path = Path(instance_cfg["base_path"])
        if not base_path.is_absolute():
            instance_cfg = {**instance_cfg, "base_path": str(root / client / base_path)}
    provider, _ = connector_loader.build_client(
        connector, instance_cfg, auth_profiles=config.get("auth_profiles"),
    )
    return provider
