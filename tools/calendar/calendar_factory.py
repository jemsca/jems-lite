"""Build #calendar's configured provider (Google or Outlook) - same shape
jems-contacts'/jems-photos' own factories are, pointed at
`tools.calendar.instances` in a client's own jems.json."""

from __future__ import annotations

import importlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

REPO_ROOT = Path(__file__).resolve().parent
CLIENTS_ROOT = Path(os.environ.get("JEMS_CLIENTS_ROOT", "C:/clients"))

sys.path.insert(0, str(REPO_ROOT.parent.parent / "shared" / "config"))
from connector_loader import resolve_auth_profile  # noqa: E402

# Maps a connector name to the provider folder and MODULE that builds it.
# Each module is imported the first time its connector is used, so a client
# on one provider never loads the others. A module-level __getattr__ keeps
# `calendar_factory.google_calendar_client` working for tests that patch it,
# and the dispatch looks the module up at call time so such a patch wins.
_PROVIDER_MODULES = {
    "google-calendar": ("google-calendar", "google_calendar_client"),
    "outlook-calendar": ("outlook-calendar", "outlook_calendar_client"),
    "local": ("local", "local_calendar_client"),
}
_MODULE_FOLDERS = {module: folder for folder, module in _PROVIDER_MODULES.values()}


def __getattr__(name: str):
    folder = _MODULE_FOLDERS.get(name)
    if folder is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    path = str(REPO_ROOT / "providers" / folder)
    if path not in sys.path:
        sys.path.insert(0, path)
    module = importlib.import_module(name)
    globals()[name] = module
    return module


def build_calendar_provider(
    client: str, instance: str = "personal",
    clients_root: Optional[Path] = None,
) -> Any:
    root = clients_root or CLIENTS_ROOT
    with open(root / client / "jems.json", encoding="utf-8") as f:
        config = json.load(f)
    instances = config.get("tools", {}).get("calendar", {}).get("instances", {})
    if instance not in instances:
        raise ValueError(
            f"no {instance!r} calendar instance configured for client {client!r} "
            "in jems.json tools.calendar.instances")
    # Expands an optional auth_profile and any tenant_id_env/client_id_env,
    # same as every other connector-backed instance (shared/config/connector_loader.py).
    instance_config = resolve_auth_profile(instances[instance], config.get("auth_profiles"))
    connector = instance_config.get("connector")
    if connector == "local" and "base_dir" in instance_config:
        # Touches base_dir directly (no #files hop) - same tradeoff
        # #tables' own "local" connector just added. Resolves relative to
        # this CLIENT's own directory, same convention files_factory.py's
        # local_drive base_path uses.
        base_dir = Path(instance_config["base_dir"])
        if not base_dir.is_absolute():
            instance_config = {**instance_config, "base_dir": str(root / client / base_dir)}
    spec = _PROVIDER_MODULES.get(connector)
    if spec is None:
        raise ValueError(
            f"calendar instance {client}/{instance} uses connector {connector!r}, "
            f"expected one of {sorted(_PROVIDER_MODULES)}")
    module = getattr(sys.modules[__name__], spec[1])
    return module.build_client_for_instance(instance_config)
