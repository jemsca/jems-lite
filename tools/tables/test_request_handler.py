"""Offline tests for the hub-facing SharePoint tables request handler."""

import json
import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import request_handler


def envelope(capability, data, caller="register"):
    return {
        "protocol": "jems.request.v1",
        "request_id": "request-1",
        "client": "example",
        "caller": caller,
        "capability": capability,
        "input": data,
    }


class TestRequestHandler(unittest.TestCase):
    def setUp(self):
        self.provider = unittest.mock.MagicMock()

    def test_provider_build_uses_client_auth_profile(self):
        instance = {"connector": "sharepoint-lists", "auth_profile": "graph"}
        auth_profiles = {"graph": {"tenant_id": "tenant", "client_id": "client"}}
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "example" / "jems.json"
            config_path.parent.mkdir(parents=True)
            config_path.write_text(json.dumps({
                "auth_profiles": auth_profiles,
                "tools": {"tables": {"instances": {"sharepoint": instance}}},
            }), encoding="utf-8")
            with patch.object(request_handler, "CLIENTS_ROOT", Path(tmp)), patch.object(
                request_handler.connector_loader, "build_client",
                return_value=(self.provider, None),
            ) as build:
                self.assertIs(
                    request_handler._build_provider("example", "sharepoint"),
                    self.provider,
                )
        build.assert_called_once_with(
            "sharepoint-lists", instance, auth_profiles=auth_profiles,
        )

    def test_permissions_returns_the_providers_granted_roles(self):
        self.provider.CAPABILITIES = {"permissions"}
        self.provider.permissions.return_value = {"app_name": "app", "app_id": "a1", "roles": ["Mail.Send"]}
        with patch.object(request_handler, "_build_provider", return_value=self.provider):
            response = request_handler.handle_request(envelope("tables.permissions", {}), "sharepoint")
        self.assertEqual(response["status"], "succeeded")
        self.assertEqual(response["result"]["roles"], ["Mail.Send"])

    def test_permissions_is_register_only(self):
        with patch.object(request_handler, "_build_provider", return_value=self.provider) as build:
            response = request_handler.handle_request(
                envelope("tables.permissions", {}, caller="contacts"), "sharepoint")
        self.assertEqual(response["error"]["code"], "INVALID_CALLER")
        build.assert_not_called()

    def test_permissions_rejects_a_provider_without_it(self):
        self.provider.CAPABILITIES = {"read"}
        with patch.object(request_handler, "_build_provider", return_value=self.provider):
            response = request_handler.handle_request(envelope("tables.permissions", {}), "local")
        self.assertEqual(response["error"]["code"], "OPERATION_REJECTED")
        self.provider.permissions.assert_not_called()

    def test_reads_rows_from_configured_provider(self):
        self.provider.read_table.return_value = [{"_id": "1", "Title": "Member"}]
        with patch.object(request_handler, "_build_provider", return_value=self.provider) as build:
            response = request_handler.handle_request(
                envelope("tables.read_table", {"table": "members"}), "sharepoint",
            )
        build.assert_called_once_with("example", "sharepoint")
        self.assertEqual(response["status"], "succeeded")
        self.assertEqual(response["result"]["rows"], [{"_id": "1", "Title": "Member"}])

    def test_forwards_a_bounded_row_limit(self):
        self.provider.read_table.return_value = []
        with patch.object(request_handler, "_build_provider", return_value=self.provider):
            response = request_handler.handle_request(
                envelope("tables.read_table", {"table": "members", "limit": 10}), "sharepoint",
            )
        self.assertEqual(response["status"], "succeeded")
        self.provider.read_table.assert_called_once_with("members", limit=10)

    def test_reads_several_tables_in_one_call(self):
        self.provider.read_table.side_effect = lambda name: [{"table": name}]
        with patch.object(request_handler, "_build_provider", return_value=self.provider) as build:
            response = request_handler.handle_request(
                envelope("tables.read_tables", {"tables": ["departments", "resources"]}), "sharepoint",
            )
        build.assert_called_once_with("example", "sharepoint")
        self.assertEqual(response["status"], "succeeded")
        self.assertEqual(response["result"]["tables"], {
            "departments": [{"table": "departments"}],
            "resources": [{"table": "resources"}],
        })

    def test_rejects_empty_table_list(self):
        with patch.object(request_handler, "_build_provider", return_value=self.provider):
            response = request_handler.handle_request(
                envelope("tables.read_tables", {"tables": []}), "sharepoint",
            )
        self.assertEqual(response["status"], "rejected")

    def test_returns_column_metadata_from_configured_provider(self):
        expected = {"Band List": {"name": "BandList", "kind": "text", "ro": False}}
        self.provider.columns.return_value = expected
        with patch.object(request_handler, "_build_provider", return_value=self.provider) as build:
            response = request_handler.handle_request(
                envelope("tables.columns", {"table": "bands"}), "sharepoint",
            )
        build.assert_called_once_with("example", "sharepoint")
        self.assertEqual(response["result"], {"columns": expected})
        self.provider.columns.assert_called_once_with("bands")

    def test_rejects_invalid_column_metadata(self):
        self.provider.columns.return_value = {
            "Band List": {"name": "BandList", "kind": "text"},
        }
        with patch.object(request_handler, "_build_provider", return_value=self.provider):
            response = request_handler.handle_request(
                envelope("tables.columns", {"table": "bands"}), "sharepoint",
            )
        self.assertEqual(response["error"]["code"], "OPERATION_REJECTED")

    def test_creates_and_updates_scalar_field_maps(self):
        self.provider.create_item.return_value = "42"
        with patch.object(request_handler, "_build_provider", return_value=self.provider):
            created = request_handler.handle_request(
                envelope("tables.create_item", {
                    "table": "members", "fields": {"Title": "Member", "Active": True},
                }), "sharepoint",
            )
            updated = request_handler.handle_request(
                envelope("tables.update_item", {
                    "table": "members", "item_id": "42", "fields": {"Notes": "review"},
                }), "sharepoint",
            )
        self.assertEqual(created["result"], {"item_id": "42"})
        self.assertEqual(updated["result"], {"updated": True})
        self.provider.create_item.assert_called_once_with(
            "members", {"Title": "Member", "Active": True},
        )
        self.provider.update_item.assert_called_once_with(
            "members", "42", {"Notes": "review"},
        )

    def test_bookkeeping_can_attach_file_via_generic_tables_capability(self):
        with patch.object(request_handler, "_build_provider", return_value=self.provider):
            response = request_handler.handle_request(
                envelope("tables.attach_item_file", {
                    "table": "payments",
                    "item_id": "42",
                    "filename": "approval.pdf",
                    "content_base64": base64.b64encode(b"pdf-bytes").decode("ascii"),
                }, caller="bookkeeping"),
                "sharepoint",
            )
        self.assertEqual(response["status"], "succeeded")
        self.provider.attach_item_file.assert_called_once_with(
            "payments", "42", "approval.pdf", b"pdf-bytes",
        )

    def test_file_attachment_rejects_non_bookkeeping_caller(self):
        response = request_handler.handle_request(
            envelope("tables.attach_item_file", {
                "table": "payments",
                "item_id": "42",
                "filename": "approval.pdf",
                "content_base64": "cGRm",
            }, caller="register"),
            "sharepoint",
        )
        self.assertEqual(response["error"]["code"], "INVALID_CALLER")

    def test_update_can_clear_nullable_fields(self):
        with patch.object(request_handler, "_build_provider", return_value=self.provider):
            response = request_handler.handle_request(
                envelope("tables.update_item", {
                    "table": "registration",
                    "item_id": "42",
                    "fields": {"BandLookupLookupId": None},
                }), "sharepoint",
            )
        self.assertEqual(response["status"], "succeeded")
        self.provider.update_item.assert_called_once_with(
            "registration", "42", {"BandLookupLookupId": None},
        )

    def test_create_rejects_null_field_values(self):
        with patch.object(request_handler, "_build_provider", return_value=self.provider):
            response = request_handler.handle_request(
                envelope("tables.create_item", {
                    "table": "members", "fields": {"Title": None},
                }), "sharepoint",
            )
        self.assertEqual(response["error"]["code"], "OPERATION_REJECTED")
        self.provider.create_item.assert_not_called()

    def test_register_and_contacts_may_call_write_rows(self):
        rows = [{"contact_id": "1", "first_name": "Alex"}]
        with patch.object(request_handler, "_build_provider", return_value=self.provider):
            for caller in ("register", "contacts"):
                response = request_handler.handle_request(
                    envelope("tables.write_rows", {"table": "contacts", "rows": rows}, caller=caller),
                    "sharepoint",
                )
                self.assertEqual(response["status"], "succeeded", response)
        self.provider.write_rows.assert_called_with("contacts", rows)

    def test_other_callers_may_not_call_write_rows(self):
        response = request_handler.handle_request(
            envelope("tables.write_rows", {"table": "contacts", "rows": []}, caller="go"), "sharepoint",
        )
        self.assertEqual(response["error"]["code"], "INVALID_CALLER")
        self.provider.write_rows.assert_not_called()

    def test_only_register_may_call_and_unknown_capabilities_are_rejected(self):
        response = request_handler.handle_request(
            envelope("tables.read_table", {"table": "members"}, caller="go"), "sharepoint",
        )
        self.assertEqual(response["error"]["code"], "INVALID_CALLER")

        response = request_handler.handle_request(
            envelope("tables.not_a_real_capability", {"table": "members"}), "sharepoint",
        )
        self.assertEqual(response["error"]["code"], "UNKNOWN_CAPABILITY")

    def test_deletes_an_item(self):
        with patch.object(request_handler, "_build_provider", return_value=self.provider):
            response = request_handler.handle_request(
                envelope("tables.delete_item", {"table": "members", "item_id": "7"}), "sharepoint",
            )
        self.assertEqual(response["result"], {"deleted": True})
        self.provider.delete_item.assert_called_once_with("members", "7")

    def test_only_write_callers_may_delete(self):
        response = request_handler.handle_request(
            envelope("tables.delete_item", {"table": "members", "item_id": "7"}, caller="contacts"),
            "sharepoint",
        )
        self.assertEqual(response["error"]["code"], "INVALID_CALLER")
        self.provider.delete_item.assert_not_called()

    def test_filter_may_write_its_saved_queries_one_row_at_a_time(self):
        self.provider.create_item.return_value = "a" * 32
        with patch.object(request_handler, "_build_provider", return_value=self.provider):
            for capability, data in (
                ("tables.create_item", {"table": "saved_queries", "fields": {"query_id": "a" * 32}}),
                ("tables.update_item", {"table": "saved_queries", "item_id": "a" * 32, "fields": {"name": "x"}}),
                ("tables.delete_item", {"table": "saved_queries", "item_id": "a" * 32}),
            ):
                response = request_handler.handle_request(envelope(capability, data, caller="filter"), "sharepoint")
                self.assertEqual(response["status"], "succeeded", (capability, response))

    def test_tasks_may_write_one_task_row_at_a_time(self):
        self.provider.create_item.return_value = "t2"
        with patch.object(request_handler, "_build_provider", return_value=self.provider):
            for capability, data in (
                ("tables.create_item", {"table": "tasks", "fields": {"task_id": "t2", "title": "Drill"}}),
                ("tables.update_item", {"table": "tasks", "item_id": "t1", "fields": {"title": "Muck", "note": None}}),
            ):
                response = request_handler.handle_request(envelope(capability, data, caller="tasks"), "sharepoint")
                self.assertEqual(response["status"], "succeeded", (capability, response))
        self.provider.update_item.assert_called_once_with("tasks", "t1", {"title": "Muck", "note": None})

    def test_audit_may_only_append_rows(self):
        self.provider.create_item.return_value = "9"
        with patch.object(request_handler, "_build_provider", return_value=self.provider):
            created = request_handler.handle_request(
                envelope("tables.create_item", {"table": "audit_events", "fields": {"seq": 1}}, caller="audit"),
                "sharepoint",
            )
            self.assertEqual(created["status"], "succeeded", created)
            for capability, data in (
                ("tables.update_item", {"table": "audit_events", "item_id": "9", "fields": {"seq": 2}}),
                ("tables.delete_item", {"table": "audit_events", "item_id": "9"}),
                ("tables.write_rows", {"table": "audit_events", "rows": []}),
            ):
                response = request_handler.handle_request(envelope(capability, data, caller="audit"), "sharepoint")
                self.assertEqual(response["error"]["code"], "INVALID_CALLER", capability)
        self.provider.update_item.assert_not_called()
        self.provider.delete_item.assert_not_called()

    def test_delete_requires_an_item_id(self):
        with patch.object(request_handler, "_build_provider", return_value=self.provider):
            response = request_handler.handle_request(
                envelope("tables.delete_item", {"table": "members"}), "sharepoint",
            )
        self.assertEqual(response["error"]["code"], "OPERATION_REJECTED")
        self.provider.delete_item.assert_not_called()

    def test_invalid_fields_do_not_reach_provider(self):
        with patch.object(request_handler, "_build_provider", return_value=self.provider):
            response = request_handler.handle_request(
                envelope("tables.update_item", {
                    "table": "members",
                    "item_id": "1",
                    "fields": {"Notes": {"unexpected": "nested"}},
                }), "sharepoint",
            )
        self.assertEqual(response["error"]["code"], "OPERATION_REJECTED")
        self.provider.update_item.assert_not_called()

    def test_provider_is_built_from_configured_table_instance(self):
        from pathlib import Path
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client_dir = root / "example"
            client_dir.mkdir()
            (client_dir / "jems.json").write_text(json.dumps({
                "tools": {
                    "tables": {
                        "instances": {
                            "sharepoint": {
                                "connector": "sharepoint-lists",
                                "lists": {"members": "Members"},
                            },
                        },
                    },
                },
            }), encoding="utf-8")
            with patch.object(request_handler, "CLIENTS_ROOT", root), patch.object(
                request_handler.connector_loader, "build_client", return_value=(self.provider, None),
            ) as build:
                self.assertIs(request_handler._build_provider("example", "sharepoint"), self.provider)
            build.assert_called_once_with("sharepoint-lists", {
                "connector": "sharepoint-lists",
                "lists": {"members": "Members"},
            }, auth_profiles=None)


if __name__ == "__main__":
    unittest.main()
