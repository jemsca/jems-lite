"""Offline tests for secrets_manifest.py - uses temporary client, shared-
connector, and tool-provider roots, never the real C:/clients or manifests."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import secrets_manifest


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)


class TestSecretsManifest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clients_root = Path(self.tmp.name) / "clients"
        self.connectors_root = Path(self.tmp.name) / "connectors"
        self.tool_providers_root = Path(self.tmp.name) / "tool_providers"

        patcher1 = patch.object(secrets_manifest, "CLIENTS_ROOT", self.clients_root)
        patcher1.start()
        self.addCleanup(patcher1.stop)
        patcher2 = patch.object(secrets_manifest, "CONNECTORS_ROOT", self.connectors_root)
        patcher2.start()
        self.addCleanup(patcher2.stop)
        patcher3 = patch.object(secrets_manifest, "TOOL_PROVIDERS_ROOT", self.tool_providers_root)
        patcher3.start()
        self.addCleanup(patcher3.stop)

        _write_json(self.connectors_root / "dynalist" / "manifest.json", {
            "connector": "dynalist",
            "shared_secrets": [{"env": "DYNALIST_TOKEN", "purpose": "account-wide token"}],
            "connection_ref_fields": [
                {"field": "file_id_env", "kind": "secret_env_name", "binding": "call", "purpose": "doc id"}
            ],
        })
        _write_json(self.connectors_root / "markdown" / "manifest.json", {
            "connector": "markdown",
            "shared_secrets": [],
            "connection_ref_fields": [
                {"field": "file_path", "kind": "literal", "binding": "call"}
            ],
        })

        _write_json(self.connectors_root / "outlook" / "manifest.json", {
            "connector": "outlook",
            "shared_secrets": [],
            "connection_ref_fields": [
                {"field": "client_secret_env", "kind": "secret_env_name", "binding": "constructor",
                 "pass_as": "name", "purpose": "Azure AD app secret"}
            ],
        })

        _write_json(self.clients_root / "acme" / "jems.json", {
            "client": "acme",
            "tools": {
                "tasks": {
                    "instances": {
                        "personal": {"connector": "dynalist", "file_id_env": "DYNALIST_FILE_ID_PERSONAL"},
                        "work": {"connector": "dynalist", "file_id_env": "DYNALIST_FILE_ID_WORK"},
                        "notes": {"connector": "markdown", "file_path": "C:/notes.md"},
                    },
                },
                "messages": {
                    "instances": {
                        "admin": {"connector": "outlook", "client_secret_env": "GRAPH_CLIENT_SECRET"},
                    },
                },
            },
        })

    def test_tool_owned_provider_manifest_includes_shared_secrets(self):
        (self.connectors_root / "dynalist" / "manifest.json").unlink()
        _write_json(self.tool_providers_root / "tasks" / "providers" / "dynalist" / "manifest.json", {
            "connector": "dynalist",
            "shared_secrets": [{"env": "DYNALIST_TOKEN", "purpose": "account-wide token"}],
            "connection_ref_fields": [
                {"field": "file_id_env", "kind": "secret_env_name", "binding": "call", "purpose": "doc id"},
            ],
        })

        required = secrets_manifest.required_secrets("acme", tool="tasks")

        self.assertEqual(
            {item["env"] for item in required},
            {"DYNALIST_TOKEN", "DYNALIST_FILE_ID_PERSONAL", "DYNALIST_FILE_ID_WORK"},
        )

    def test_tool_owned_provider_with_no_manifest_falls_back_to_env_suffix(self):
        _write_json(self.clients_root / "acme" / "jems.json", {
            "client": "acme",
            "tools": {
                "messages": {
                    "instances": {
                        "personal": {
                            "connector": "gmail",
                            "client_id_env": "GMAIL_CLIENT_ID",
                            "client_secret_env": "GMAIL_CLIENT_SECRET",
                            "refresh_token_env": "GMAIL_REFRESH_TOKEN",
                            "account": "someone@example.com",
                        },
                    },
                },
            },
        })
        required = secrets_manifest.required_secrets("acme")
        envs = {r["env"] for r in required}
        self.assertEqual(envs, {"GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN"})

    def test_tool_owned_provider_literal_fields_are_not_required_secrets(self):
        _write_json(self.clients_root / "acme" / "jems.json", {
            "client": "acme",
            "tools": {
                "calendar": {
                    "instances": {
                        "personal": {
                            "connector": "google-calendar",
                            "client_id_env": "CAL_CLIENT_ID",
                            "calendar_id": "abc@calendar.test",
                        },
                    },
                },
            },
        })
        required = secrets_manifest.required_secrets("acme")
        envs = {r["env"] for r in required}
        self.assertEqual(envs, {"CAL_CLIENT_ID"})
        self.assertNotIn("abc@calendar.test", envs)

    def test_tool_owned_provider_dedups_shared_account_secret_across_tools(self):
        _write_json(self.clients_root / "acme" / "jems.json", {
            "client": "acme",
            "tools": {
                "messages": {
                    "instances": {"personal": {"connector": "gmail", "client_id_env": "GOOGLE_CLIENT_ID"}},
                },
                "calendar": {
                    "instances": {"personal": {"connector": "google-calendar", "client_id_env": "GOOGLE_CLIENT_ID"}},
                },
            },
        })
        required = secrets_manifest.required_secrets("acme")
        envs = [r["env"] for r in required]
        self.assertEqual(envs.count("GOOGLE_CLIENT_ID"), 1)

    def test_required_secrets_dedups_shared_secret_across_instances(self):
        required = secrets_manifest.required_secrets("acme")
        envs = [r["env"] for r in required]
        self.assertEqual(envs.count("DYNALIST_TOKEN"), 1)

    def test_required_secrets_includes_each_instances_own_env_name(self):
        required = secrets_manifest.required_secrets("acme")
        envs = {r["env"] for r in required}
        self.assertEqual(
            envs,
            {"DYNALIST_TOKEN", "DYNALIST_FILE_ID_PERSONAL", "DYNALIST_FILE_ID_WORK", "GRAPH_CLIENT_SECRET"},
        )

    def test_literal_field_never_becomes_a_required_secret(self):
        required = secrets_manifest.required_secrets("acme")
        envs = {r["env"] for r in required}
        self.assertNotIn("C:/notes.md", envs)

    def test_purpose_names_the_owning_tool_and_instance(self):
        required = secrets_manifest.required_secrets("acme")
        by_env = {r["env"]: r for r in required}
        self.assertEqual(by_env["DYNALIST_FILE_ID_WORK"]["tool"], "tasks")
        self.assertEqual(by_env["DYNALIST_FILE_ID_WORK"]["instance"], "work")
        self.assertIn("instance: work", by_env["DYNALIST_FILE_ID_WORK"]["purpose"])

    def test_secret_discovery_resolves_client_auth_profiles(self):
        _write_json(self.connectors_root / "outlook" / "manifest.json", {
            "connector": "outlook",
            "shared_secrets": [],
            "connection_ref_fields": [
                {"field": "tenant_id", "kind": "literal", "binding": "constructor"},
                {"field": "client_id", "kind": "literal", "binding": "constructor"},
                {"field": "client_secret_env", "kind": "secret_env_name", "binding": "constructor"},
            ],
        })
        _write_json(self.clients_root / "acme" / "jems.json", {
            "auth_profiles": {
                "graph": {
                    "tenant_id": "public-tenant-id",
                    "client_id": "public-client-id",
                    "client_secret_env": "GRAPH_CLIENT_SECRET",
                },
            },
            "tools": {
                "messages": {
                    "instances": {
                        "admin": {
                            "connector": "outlook",
                            "auth_profile": "graph",
                            "account": "someone@example.org",
                        },
                    },
                },
            },
        })
        required = secrets_manifest.required_secrets("acme")
        self.assertEqual({item["env"] for item in required}, {"GRAPH_CLIENT_SECRET"})

    def test_an_instances_sources_and_their_auth_profiles_are_walked(self):
        _write_json(self.clients_root / "acme" / "jems.json", {
            "auth_profiles": {"microsoft": {"tenant_id_env": "MICROSOFT_TENANT_ID",
                                            "client_id": "public-client-id",
                                            "client_secret_env": "POWERBI_CLIENT_SECRET"}},
            "tools": {"reports": {"instances": {"site_reports": {
                "connector": "local", "config": "reports.json",
                "sources": {"pbi": {"connector": "power-bi", "auth_profile": "microsoft", "workspace_id": "ws-1"}},
            }}}},
        })
        required = secrets_manifest.required_secrets("acme", tool="reports")
        by_env = {item["env"]: item for item in required}
        self.assertEqual(set(by_env), {"MICROSOFT_TENANT_ID", "POWERBI_CLIENT_SECRET"})
        self.assertIn("source: pbi", by_env["POWERBI_CLIENT_SECRET"]["purpose"])

    def test_a_nested_provider_blocks_auth_profile_is_walked(self):
        # #iam's microsoft_login names its own auth profile inside the instance.
        _write_json(self.clients_root / "acme" / "jems.json", {
            "auth_profiles": {"microsoft": {"tenant_id_env": "ACME_MICROSOFT_TENANT_ID",
                                            "client_secret_env": "ACME_MICROSOFT_CLIENT_SECRET",
                                            "redirect_uris_env": "ACME_MICROSOFT_REDIRECT_URIS"}},
            "tools": {"iam": {"instances": {"acme_iam": {
                "connector": "tables", "table": "identities",
                "microsoft_login": {"provider": "azure-ad", "auth_profile": "microsoft"},
                "group_roles": {"map": {"Lead": "supervisor"}},
            }}}},
        })
        required = secrets_manifest.required_secrets("acme", tool="iam", instance="acme_iam")
        by_env = {item["env"]: item for item in required}
        self.assertEqual(set(by_env), {"ACME_MICROSOFT_TENANT_ID", "ACME_MICROSOFT_CLIENT_SECRET",
                                       "ACME_MICROSOFT_REDIRECT_URIS"})
        self.assertIn("block: microsoft_login", by_env["ACME_MICROSOFT_CLIENT_SECRET"]["purpose"])

    def test_every_environments_secrets_are_required(self):
        _write_json(self.connectors_root / "paypal" / "manifest.json", {
            "connector": "paypal", "shared_secrets": [],
            "connection_ref_fields": [
                {"field": "base_url", "kind": "literal", "binding": "constructor"},
                {"field": "api_key_env", "kind": "secret_env_name", "binding": "constructor"},
            ],
        })
        _write_json(self.clients_root / "acme" / "jems.json", {"tools": {"accounts": {"instances": {"paypal": {
            "connector": "paypal", "environment": "live",
            "environments": {"live": {"base_url": "https://live", "api_key_env": "LIVE_KEY"},
                             "sandbox": {"base_url": "https://sandbox", "api_key_env": "SANDBOX_KEY"}},
        }}}}})
        required = secrets_manifest.required_secrets("acme", tool="accounts")
        by_env = {item["env"]: item for item in required}
        self.assertEqual(set(by_env), {"LIVE_KEY", "SANDBOX_KEY"})
        self.assertIn("environment: sandbox", by_env["SANDBOX_KEY"]["purpose"])

    def test_clients_root_argument_overrides_the_default(self):
        other = Path(self.tmp.name) / "other"
        _write_json(other / "acme" / "jems.json", {"tools": {"plain": {"instances": {"one": {
            "provider": "example", "token_env": "PLAIN_TOKEN"}}}}})
        required = secrets_manifest.required_secrets("acme", clients_root=other)
        self.assertEqual([item["env"] for item in required], ["PLAIN_TOKEN"])

    def test_provider_config_only_instances_do_not_require_connector_secrets(self):
        _write_json(self.clients_root / "acme" / "jems.json", {
            "tools": {
                "bookkeeping": {
                    "instances": {
                        "payments": {"provider_config": "bookkeeping.json"},
                    },
                },
            },
        })
        self.assertEqual(secrets_manifest.required_secrets("acme"), [])

    def test_an_instance_with_neither_connector_nor_provider_config_nor_any_env_field_needs_nothing(self):
        _write_json(self.clients_root / "acme" / "jems.json", {
            "tools": {
                "stories": {
                    "instances": {
                        "personal": {"draft_directory": "data/stories/personal"},
                    },
                },
            },
        })
        self.assertEqual(secrets_manifest.required_secrets("acme"), [])

    def test_an_instance_with_neither_connector_nor_provider_config_but_env_fields_reports_them(self):
        # #portal's own real shape: provider + bare *_env fields, no
        # manifest-driven connector ever involved.
        _write_json(self.clients_root / "acme" / "jems.json", {
            "tools": {
                "portal": {
                    "instances": {
                        "gas-utility": {
                            "provider": "gas",
                            "email_env": "GAS_UTILITY_USERNAME",
                            "password_env": "GAS_UTILITY_PASSWORD",
                            "login_url": "https://example.com/login",
                        },
                    },
                },
            },
        })
        required = secrets_manifest.required_secrets("acme")
        self.assertEqual({r["env"] for r in required}, {"GAS_UTILITY_USERNAME", "GAS_UTILITY_PASSWORD"})

    def test_a_connectorless_instance_does_not_block_an_unrelated_tools_own_secret(self):
        _write_json(self.clients_root / "acme" / "jems.json", {
            "tools": {
                "stories": {
                    "instances": {
                        "personal": {"draft_directory": "data/stories/personal"},
                    },
                },
                "tasks": {
                    "instances": {
                        "personal": {"connector": "dynalist", "file_id_env": "DYNALIST_FILE_ID_PERSONAL"},
                    },
                },
            },
        })
        required = {r["env"] for r in secrets_manifest.required_secrets("acme")}
        self.assertIn("DYNALIST_TOKEN", required)
        self.assertIn("DYNALIST_FILE_ID_PERSONAL", required)

    def test_shared_secret_has_no_tool_or_instance(self):
        required = secrets_manifest.required_secrets("acme")
        by_env = {r["env"]: r for r in required}
        self.assertIsNone(by_env["DYNALIST_TOKEN"]["tool"])
        self.assertIsNone(by_env["DYNALIST_TOKEN"]["instance"])

    def test_check_reports_missing_when_no_secrets_map_exists(self):
        result = secrets_manifest.check("acme")
        self.assertEqual(result, 1)

    def test_check_passes_when_all_present(self):
        _write_json(self.clients_root / "acme" / ".secrets-map.json", {
            "provider": "bitwarden",
            "items": [
                {"env": "DYNALIST_TOKEN", "item": "X", "field": "Y"},
                {"env": "DYNALIST_FILE_ID_PERSONAL", "item": "X", "field": "Z"},
                {"env": "DYNALIST_FILE_ID_WORK", "item": "X", "field": "W"},
                {"env": "GRAPH_CLIENT_SECRET", "item": "X", "field": "V"},
            ],
        })
        result = secrets_manifest.check("acme")
        self.assertEqual(result, 0)

    def test_reused_per_instance_secret_across_instances_is_deduped(self):
        _write_json(self.clients_root / "acme" / "jems.json", {
            "client": "acme",
            "tools": {
                "messages": {
                    "instances": {
                        "admin": {"connector": "outlook", "client_secret_env": "GRAPH_CLIENT_SECRET"},
                        "info": {"connector": "outlook", "client_secret_env": "GRAPH_CLIENT_SECRET"},
                    },
                },
            },
        })
        required = secrets_manifest.required_secrets("acme")
        envs = [r["env"] for r in required]
        self.assertEqual(envs.count("GRAPH_CLIENT_SECRET"), 1)

    def test_tool_scope_excludes_other_tools(self):
        required = secrets_manifest.required_secrets("acme", tool="tasks")
        envs = {r["env"] for r in required}
        self.assertEqual(envs, {"DYNALIST_TOKEN", "DYNALIST_FILE_ID_PERSONAL", "DYNALIST_FILE_ID_WORK"})
        self.assertNotIn("GRAPH_CLIENT_SECRET", envs)

    def test_context_scope_within_a_tool(self):
        required = secrets_manifest.required_secrets("acme", tool="tasks", instance="personal")
        envs = {r["env"] for r in required}
        # the shared secret still shows up (personal uses dynalist too) - only
        # the OTHER instance's own per-instance secret drops out.
        self.assertEqual(envs, {"DYNALIST_TOKEN", "DYNALIST_FILE_ID_PERSONAL"})

    def test_context_without_tool_is_ignored(self):
        # instance names aren't unique across tools - a bare --context with no
        # --tool can't mean anything, so it's silently ignored rather than
        # matching nothing or raising.
        scoped = secrets_manifest.required_secrets("acme", instance="personal")
        unscoped = secrets_manifest.required_secrets("acme")
        self.assertEqual({r["env"] for r in scoped}, {r["env"] for r in unscoped})

    def test_check_respects_tool_scope(self):
        _write_json(self.clients_root / "acme" / ".secrets-map.json", {
            "provider": "bitwarden",
            "items": [
                {"env": "DYNALIST_TOKEN", "item": "X", "field": "Y"},
                {"env": "DYNALIST_FILE_ID_PERSONAL", "item": "X", "field": "Z"},
                {"env": "DYNALIST_FILE_ID_WORK", "item": "X", "field": "W"},
                # GRAPH_CLIENT_SECRET deliberately absent - would fail an
                # unscoped check, but a --tool tasks check shouldn't care.
            ],
        })
        result = secrets_manifest.check("acme", tool="tasks")
        self.assertEqual(result, 0)
        result_unscoped = secrets_manifest.check("acme")
        self.assertEqual(result_unscoped, 1)

    def test_list_env_names_prints_scoped_names_only(self):
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            secrets_manifest.main(["--client", "acme", "--tool", "tasks", "--context", "work", "--list-env-names"])
        printed = {line.strip() for line in buf.getvalue().splitlines() if line.strip()}
        self.assertEqual(printed, {"DYNALIST_TOKEN", "DYNALIST_FILE_ID_WORK"})

    def test_write_stub_adds_missing_entries_without_touching_existing(self):
        map_path = self.clients_root / "acme" / ".secrets-map.json"
        _write_json(map_path, {
            "provider": "bitwarden",
            "items": [{"env": "DYNALIST_TOKEN", "item": "Real Item", "field": "API Key"}],
        })
        secrets_manifest.check("acme", write_stub=True)
        updated = json.loads(map_path.read_text(encoding="utf-8"))
        envs = {item["env"]: item for item in updated["items"]}
        self.assertEqual(envs["DYNALIST_TOKEN"]["item"], "Real Item")  # untouched
        self.assertEqual(envs["DYNALIST_FILE_ID_PERSONAL"]["item"], "TODO - vault item name")
        self.assertEqual(envs["DYNALIST_FILE_ID_WORK"]["item"], "TODO - vault item name")


if __name__ == "__main__":
    unittest.main()
