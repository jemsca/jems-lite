"""Resolve the configured #tables source for one client and instance."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

from shared.config import connector_loader
from configured_table_provider import ConfiguredTableProvider
from hub_files_provider import HubFilesProvider

CLIENTS_ROOT = Path(os.environ.get("JEMS_CLIENTS_ROOT", "C:/clients"))


def build_tables_provider(
    client: str,
    instance_name: str,
    clients_root: Optional[Path] = None,
) -> Any:
    root = clients_root or CLIENTS_ROOT
    config_path = root / client / "jems.json"
    try:
        with config_path.open(encoding="utf-8") as config_file:
            config = json.load(config_file)
    except json.JSONDecodeError as error:
        raise ValueError("Client configuration contains invalid JSON.") from error
    if not isinstance(config, dict):
        raise ValueError("Client configuration must be an object.")

    tools = config.get("tools", {})
    tables = tools.get("tables", {}) if isinstance(tools, dict) else None
    instances = tables.get("instances", {}) if isinstance(tables, dict) else None
    instance = instances.get(instance_name) if isinstance(instances, dict) else None
    if not isinstance(instance, dict):
        raise LookupError(f"Configured tables instance {instance_name!r} was not found.")

    connector = instance.get("connector")
    if connector == "local":
        # Touches base_dir directly (no #files hop) - same "cheapest to
        # prove the contract" tradeoff #files'/#locations' own local
        # providers already accept, not routed through #files the way
        # "json"/"csv"/"excel" below are. base_dir resolves relative to
        # this CLIENT's own directory, same convention files_factory.py's
        # local_drive base_path already established.
        from providers.local.json_provider import LocalJsonProvider

        base_dir = Path(instance.get("base_dir", "data"))
        if not base_dir.is_absolute():
            base_dir = root / client / base_dir
        provider = LocalJsonProvider(str(base_dir), records_key=instance.get("records_key", "rows"))
        return ConfiguredTableProvider(
            provider,
            instance.get("tables", {}),
            writable_tables=instance.get("writable_tables", []),
        )
    if connector == "google-sheets":
        from providers.sheets.google_sheets_provider import build_client_for_instance as build_sheets

        return build_sheets(instance, auth_profiles=config.get("auth_profiles"))
    if connector in {"json", "csv", "excel"}:
        files_route = instance.get("files_route")
        files_provider = HubFilesProvider(client, files_route)
        if connector == "json":
            from providers.json.json_table_provider import JsonTableProvider

            provider = JsonTableProvider(
                files_provider,
                base_folder=instance.get("base_folder", ""),
                records_key=instance.get("records_key", "rows"),
            )
        elif connector == "csv":
            from providers.csv.csv_table_provider import CsvTableProvider

            provider = CsvTableProvider(files_provider, base_folder=instance.get("base_folder", ""))
        else:
            from providers.excel.excel_table_provider import ExcelTableProvider

            provider = ExcelTableProvider(
                files_provider, workbook_path=instance.get("workbook_path", "tables.xlsx"),
            )
        return ConfiguredTableProvider(
            provider,
            instance.get("tables", {}),
            writable_tables=instance.get("writable_tables", []),
        )
    if connector == "database":
        # SQL databases (sqlite, postgres, mysql, sqlserver): a database is
        # not a file, so no #files hop. Secrets come from the environment
        # variables the instance names; the driver loads on first use.
        from providers.database.sql_provider import build_client_for_instance as build_database

        return build_database(instance, client_dir=root / client)
    if connector == "sharepoint-lists":
        provider, _ = connector_loader.build_client(
            connector, instance, auth_profiles=config.get("auth_profiles"),
        )
        return provider
    raise ValueError(f"Unsupported #tables connector {connector!r}.")
