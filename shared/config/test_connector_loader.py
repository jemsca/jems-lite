"""Offline tests for connector_loader.py - builds fake connector folders
under a temp CONNECTORS_ROOT, never touches the real connectors/ (so a
real network client's own import-time side effects can't affect this)."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import connector_loader


def _write_connector(root: Path, name: str, manifest: dict, module_code: str, module_name: str) -> None:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (d / f"{module_name}.py").write_text(module_code, encoding="utf-8")


CALL_BOUND_MODULE = """
class FakeClient:
    def __init__(self):
        self.calls = []
"""

CTOR_BOUND_MODULE = """
class FakeCtorClient:
    def __init__(self, host, api_key):
        self.host = host
        self.api_key = api_key
"""

CTOR_BOUND_OPTIONAL_MODULE = """
class FakeCtorClient:
    def __init__(self, host, api_key=None):
        self.host = host
        self.api_key = api_key
"""

FACTORY_MODULE = """
class FakeFactoryClient:
    def __init__(self, resolved):
        self.resolved = resolved

def build(*, site, secret):
    return FakeFactoryClient(resolved=(site, secret))
"""


class TestEnvLookup(unittest.TestCase):
    def test_no_active_client_returns_bare_value(self):
        with patch.dict(os.environ, {"FOO": "bare"}, clear=True):
            self.assertEqual(connector_loader._env_lookup("FOO"), "bare")

    def test_active_client_prefers_namespaced_value(self):
        env = {"JEMS_ACTIVE_CLIENT": "example", "FOO": "bare", "EXAMPLE_FOO": "namespaced"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(connector_loader._env_lookup("FOO"), "namespaced")

    def test_active_client_falls_back_to_bare_when_namespaced_missing(self):
        env = {"JEMS_ACTIVE_CLIENT": "example", "FOO": "bare"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(connector_loader._env_lookup("FOO"), "bare")

    def test_missing_entirely_returns_none(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(connector_loader._env_lookup("NOPE"))

    def test_active_client_name_is_uppercased(self):
        env = {"JEMS_ACTIVE_CLIENT": "example", "EXAMPLE_FOO": "namespaced"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(connector_loader._env_lookup("FOO"), "namespaced")


    def test_new_prefix_wins_over_legacy_prefix(self):
        env = {"JEMS_ACTIVE_CLIENT": "example", "FOO": "bare",
               "EXAMPLE_FOO": "legacy", "JEMSC_EXAMPLE_FOO": "current"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(connector_loader._env_lookup("FOO"), "current")

    def test_new_prefix_normalizes_client_name(self):
        env = {"JEMS_ACTIVE_CLIENT": "site-gb", "JEMSC_SITE_GB_FOO": "current"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(connector_loader._env_lookup("FOO"), "current")

    def test_client_named_jems_no_longer_needs_jems_settings_namespace(self):
        # A client named "jems" used to write JEMS_<NAME>; the new prefix
        # keeps its copies out of the engine's own JEMS_* settings.
        self.assertEqual(connector_loader.namespaced_env_names("jems", "CLIENT")[0], "JEMSC_JEMS_CLIENT")

class TestResolveSecret(unittest.TestCase):
    """Public wrapper - same namespacing behaviour as _env_lookup(), for a caller that needs a secret's value directly rather than through build_client()'s own field resolution."""

    def test_returns_bare_value_with_no_active_client(self):
        with patch.dict(os.environ, {"CLIENT_SECRET": "shh"}, clear=True):
            self.assertEqual(connector_loader.resolve_secret("CLIENT_SECRET"), "shh")

    def test_prefers_namespaced_value_when_active_client_set(self):
        env = {"JEMS_ACTIVE_CLIENT": "example", "CLIENT_SECRET": "bare", "EXAMPLE_CLIENT_SECRET": "namespaced"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(connector_loader.resolve_secret("CLIENT_SECRET"), "namespaced")

    def test_returns_none_when_unset(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(connector_loader.resolve_secret("NOPE"))


class TestConnectorLoader(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        patcher = patch.object(connector_loader, "CONNECTORS_ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_unknown_connector_raises_with_known_list(self):
        with self.assertRaises(connector_loader.ConnectorError) as ctx:
            connector_loader.load_connector("nope")
        self.assertIn("nope", str(ctx.exception))

    def test_call_bound_literal_field_resolves_and_no_ctor_kwargs(self):
        _write_connector(
            self.root, "call_bound",
            {
                "connector": "call_bound",
                "implementation": {"module": "mod", "class": "FakeClient"},
                "shared_secrets": [],
                "connection_ref_fields": [
                    {"field": "file_path", "kind": "literal", "binding": "call"}
                ],
            },
            CALL_BOUND_MODULE, "mod",
        )
        client, call_ref = connector_loader.build_client("call_bound", {"file_path": "/tmp/x.md"})
        self.assertEqual(client.calls, [])
        self.assertEqual(call_ref, "/tmp/x.md")

    def test_constructor_bound_fields_build_kwargs(self):
        _write_connector(
            self.root, "ctor_bound",
            {
                "connector": "ctor_bound",
                "implementation": {"module": "mod", "class": "FakeCtorClient"},
                "shared_secrets": [],
                "connection_ref_fields": [
                    {"field": "host", "kind": "literal", "binding": "constructor"},
                    {"field": "api_key_env", "kind": "secret_env_name", "binding": "constructor",
                     "ctor_param": "api_key", "pass_as": "value"},
                ],
            },
            CTOR_BOUND_MODULE, "mod",
        )
        with patch.dict(os.environ, {"FAKE_API_KEY": "sekrit"}, clear=False):
            client, call_ref = connector_loader.build_client(
                "ctor_bound", {"host": "example.com", "api_key_env": "FAKE_API_KEY"}
            )
        self.assertEqual(client.host, "example.com")
        self.assertEqual(client.api_key, "sekrit")
        self.assertIsNone(call_ref)

    def test_auth_profile_supplies_shared_connector_fields(self):
        _write_connector(
            self.root, "profiled",
            {
                "connector": "profiled",
                "implementation": {"module": "mod", "class": "FakeCtorClient"},
                "shared_secrets": [],
                "connection_ref_fields": [
                    {"field": "host", "kind": "literal", "binding": "constructor"},
                    {"field": "api_key_env", "kind": "secret_env_name", "binding": "constructor",
                     "ctor_param": "api_key", "pass_as": "value"},
                ],
            },
            CTOR_BOUND_MODULE, "mod",
        )
        with patch.dict(os.environ, {"FAKE_API_KEY": "sekrit"}, clear=False):
            client, call_ref = connector_loader.build_client(
                "profiled",
                {"connector": "profiled", "auth_profile": "graph", "host": "example.com"},
                auth_profiles={"graph": {"api_key_env": "FAKE_API_KEY"}},
            )
        self.assertEqual(client.host, "example.com")
        self.assertEqual(client.api_key, "sekrit")
        self.assertIsNone(call_ref)

    def test_auth_profile_rejects_missing_profiles_and_field_overrides(self):
        config = {"connector": "outlook", "auth_profile": "graph"}
        with self.assertRaisesRegex(connector_loader.ConnectorError, "requires"):
            connector_loader.resolve_auth_profile(config)
        with self.assertRaisesRegex(connector_loader.ConnectorError, "conflicts"):
            connector_loader.resolve_auth_profile(
                {**config, "client_id": "instance-id"},
                {"graph": {"client_id": "profile-id"}},
            )

    def test_environment_selects_its_connection_fields(self):
        _write_connector(
            self.root, "envs",
            {
                "connector": "envs",
                "implementation": {"module": "mod", "class": "FakeCtorClient"},
                "shared_secrets": [],
                "connection_ref_fields": [
                    {"field": "host", "kind": "literal", "binding": "constructor"},
                    {"field": "api_key_env", "kind": "secret_env_name", "binding": "constructor",
                     "ctor_param": "api_key", "pass_as": "value"},
                ],
            },
            CTOR_BOUND_MODULE, "mod",
        )
        config = {"connector": "envs", "environment": "sandbox", "environments": {
            "live": {"host": "live.example.com", "api_key_env": "LIVE_KEY"},
            "sandbox": {"host": "sandbox.example.com", "api_key_env": "SANDBOX_KEY"},
        }}
        with patch.dict(os.environ, {"LIVE_KEY": "live", "SANDBOX_KEY": "test"}, clear=False):
            client, _ = connector_loader.build_client("envs", config)
        self.assertEqual((client.host, client.api_key), ("sandbox.example.com", "test"))

    def test_environment_must_be_configured_and_not_override_instance_fields(self):
        environments = {"live": {"host": "live.example.com"}}
        with self.assertRaisesRegex(connector_loader.ConnectorError, "must be one of"):
            connector_loader.resolve_environment({"environment": "sandbox", "environments": environments})
        with self.assertRaisesRegex(connector_loader.ConnectorError, "conflicts"):
            connector_loader.resolve_environment(
                {"environment": "live", "environments": environments, "host": "other"})
        self.assertEqual(connector_loader.resolve_environment({"host": "plain"}), {"host": "plain"})

    def test_secret_env_name_pass_as_name_hands_through_the_literal_name(self):
        _write_connector(
            self.root, "lazy_secret",
            {
                "connector": "lazy_secret",
                "implementation": {"module": "mod", "class": "FakeCtorClient"},
                "shared_secrets": [],
                "connection_ref_fields": [
                    {"field": "host", "kind": "literal", "binding": "constructor"},
                    {"field": "api_key_env", "kind": "secret_env_name", "binding": "constructor",
                     "ctor_param": "api_key", "pass_as": "name"},
                ],
            },
            CTOR_BOUND_MODULE, "mod",
        )
        # No env var set at all - "pass_as": "name" must NOT require it to exist,
        # since the connector resolves it lazily itself (matches GraphClient's
        # own real client_secret_env behaviour).
        client, _ = connector_loader.build_client(
            "lazy_secret", {"host": "example.com", "api_key_env": "SOME_ENV_NAME_NEVER_SET"}
        )
        self.assertEqual(client.api_key, "SOME_ENV_NAME_NEVER_SET")

    def test_missing_secret_env_raises_actionable_error(self):
        _write_connector(
            self.root, "needs_secret",
            {
                "connector": "needs_secret",
                "implementation": {"module": "mod", "class": "FakeCtorClient"},
                "shared_secrets": [],
                "connection_ref_fields": [
                    {"field": "host", "kind": "literal", "binding": "constructor"},
                    {"field": "api_key_env", "kind": "secret_env_name", "binding": "constructor",
                     "ctor_param": "api_key", "pass_as": "value"},
                ],
            },
            CTOR_BOUND_MODULE, "mod",
        )
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(connector_loader.ConnectorError) as ctx:
                connector_loader.build_client("needs_secret", {"host": "x", "api_key_env": "NOT_SET_ANYWHERE"})
        self.assertIn("Load-jemsSecrets", str(ctx.exception))

    def test_namespaced_secret_wins_when_active_client_matches(self):
        _write_connector(
            self.root, "ctor_bound_ns",
            {
                "connector": "ctor_bound_ns",
                "implementation": {"module": "mod", "class": "FakeCtorClient"},
                "shared_secrets": [],
                "connection_ref_fields": [
                    {"field": "host", "kind": "literal", "binding": "constructor"},
                    {"field": "api_key_env", "kind": "secret_env_name", "binding": "constructor",
                     "ctor_param": "api_key", "pass_as": "value"},
                ],
            },
            CTOR_BOUND_MODULE, "mod",
        )
        env = {
            "JEMS_ACTIVE_CLIENT": "example",
            "FAKE_API_KEY": "wrong-client-value",
            "EXAMPLE_FAKE_API_KEY": "example-value",
        }
        with patch.dict(os.environ, env, clear=False):
            client, _ = connector_loader.build_client(
                "ctor_bound_ns", {"host": "example.com", "api_key_env": "FAKE_API_KEY"}
            )
        self.assertEqual(client.api_key, "example-value")

    def test_bare_secret_used_when_no_namespaced_override_exists(self):
        _write_connector(
            self.root, "ctor_bound_ns2",
            {
                "connector": "ctor_bound_ns2",
                "implementation": {"module": "mod", "class": "FakeCtorClient"},
                "shared_secrets": [],
                "connection_ref_fields": [
                    {"field": "host", "kind": "literal", "binding": "constructor"},
                    {"field": "api_key_env", "kind": "secret_env_name", "binding": "constructor",
                     "ctor_param": "api_key", "pass_as": "value"},
                ],
            },
            CTOR_BOUND_MODULE, "mod",
        )
        # JEMS_ACTIVE_CLIENT is set, but no JEMS_FAKE_API_KEY exists - falls
        # back to the bare name rather than failing.
        env = {"JEMS_ACTIVE_CLIENT": "jems", "FAKE_API_KEY": "bare-value"}
        with patch.dict(os.environ, env, clear=False):
            client, _ = connector_loader.build_client(
                "ctor_bound_ns2", {"host": "example.com", "api_key_env": "FAKE_API_KEY"}
            )
        self.assertEqual(client.api_key, "bare-value")

    def test_no_active_client_matches_todays_bare_only_behavior(self):
        _write_connector(
            self.root, "ctor_bound_ns3",
            {
                "connector": "ctor_bound_ns3",
                "implementation": {"module": "mod", "class": "FakeCtorClient"},
                "shared_secrets": [],
                "connection_ref_fields": [
                    {"field": "host", "kind": "literal", "binding": "constructor"},
                    {"field": "api_key_env", "kind": "secret_env_name", "binding": "constructor",
                     "ctor_param": "api_key", "pass_as": "value"},
                ],
            },
            CTOR_BOUND_MODULE, "mod",
        )
        env = {"FAKE_API_KEY": "bare-value", "EXAMPLE_FAKE_API_KEY": "would-be-ignored"}
        with patch.dict(os.environ, env, clear=True):
            client, _ = connector_loader.build_client(
                "ctor_bound_ns3", {"host": "example.com", "api_key_env": "FAKE_API_KEY"}
            )
        self.assertEqual(client.api_key, "bare-value")

    def test_shared_secret_namespaced_override_also_overwrites_bare_name(self):
        # A shared_secret isn't passed as an explicit ctor kwarg - the real
        # connector implementation reads it directly via its own bare
        # os.environ/os.getenv call, so the active-client-resolved value
        # must land under the BARE name too, not just pass the presence check.
        _write_connector(
            self.root, "shared_secret_ns",
            {
                "connector": "shared_secret_ns",
                "implementation": {"module": "mod", "class": "FakeClient"},
                "shared_secrets": [{"env": "SOME_SHARED_TOKEN", "purpose": "x"}],
                "connection_ref_fields": [],
            },
            CALL_BOUND_MODULE, "mod",
        )
        env = {
            "JEMS_ACTIVE_CLIENT": "example",
            "SOME_SHARED_TOKEN": "wrong-client-value",
            "EXAMPLE_SOME_SHARED_TOKEN": "example-shared-value",
        }
        with patch.dict(os.environ, env, clear=False):
            connector_loader.build_client("shared_secret_ns", {})
            self.assertEqual(os.environ["SOME_SHARED_TOKEN"], "example-shared-value")

    def test_missing_shared_secret_raises(self):
        _write_connector(
            self.root, "shared_secret_conn",
            {
                "connector": "shared_secret_conn",
                "implementation": {"module": "mod", "class": "FakeClient"},
                "shared_secrets": [{"env": "SOME_SHARED_TOKEN", "purpose": "x"}],
                "connection_ref_fields": [],
            },
            CALL_BOUND_MODULE, "mod",
        )
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(connector_loader.ConnectorError):
                connector_loader.build_client("shared_secret_conn", {})

    def test_factory_used_instead_of_bare_class(self):
        _write_connector(
            self.root, "factory_conn",
            {
                "connector": "factory_conn",
                "implementation": {"module": "mod", "factory": "build"},
                "shared_secrets": [],
                "connection_ref_fields": [
                    {"field": "site", "kind": "literal", "binding": "constructor"},
                    {"field": "secret_env", "kind": "secret_env_name", "binding": "constructor",
                     "ctor_param": "secret", "pass_as": "value"},
                ],
            },
            FACTORY_MODULE, "mod",
        )
        with patch.dict(os.environ, {"FACTORY_SECRET": "real-value"}, clear=False):
            client, _ = connector_loader.build_client(
                "factory_conn", {"site": "https://x.example", "secret_env": "FACTORY_SECRET"}
            )
        self.assertEqual(client.resolved, ("https://x.example", "real-value"))

    def test_missing_instance_field_raises(self):
        _write_connector(
            self.root, "strict",
            {
                "connector": "strict",
                "implementation": {"module": "mod", "class": "FakeCtorClient"},
                "shared_secrets": [],
                "connection_ref_fields": [
                    {"field": "host", "kind": "literal", "binding": "constructor"},
                    {"field": "api_key_env", "kind": "secret_env_name", "binding": "constructor",
                     "ctor_param": "api_key", "pass_as": "value"},
                ],
            },
            CTOR_BOUND_MODULE, "mod",
        )
        with self.assertRaises(connector_loader.ConnectorError):
            connector_loader.build_client("strict", {"host": "example.com"})  # api_key_env missing

    def test_optional_field_omitted_entirely_when_instance_does_not_set_it(self):
        _write_connector(
            self.root, "optional_field",
            {
                "connector": "optional_field",
                "implementation": {"module": "mod", "class": "FakeCtorClient"},
                "shared_secrets": [],
                "connection_ref_fields": [
                    {"field": "host", "kind": "literal", "binding": "constructor"},
                    {"field": "api_key_env", "kind": "secret_env_name", "binding": "constructor",
                     "ctor_param": "api_key", "pass_as": "value", "required": False},
                ],
            },
            CTOR_BOUND_OPTIONAL_MODULE, "mod",
        )
        # No api_key_env in this instance's own config, and no matching
        # secret in os.environ either - must NOT raise, since the field is
        # optional; the implementation's own constructor default applies.
        with patch.dict(os.environ, {}, clear=True):
            client, _ = connector_loader.build_client("optional_field", {"host": "example.com"})
        self.assertEqual(client.host, "example.com")
        self.assertIsNone(client.api_key)

    def test_optional_field_still_resolved_when_instance_does_set_it(self):
        _write_connector(
            self.root, "optional_field_set",
            {
                "connector": "optional_field_set",
                "implementation": {"module": "mod", "class": "FakeCtorClient"},
                "shared_secrets": [],
                "connection_ref_fields": [
                    {"field": "host", "kind": "literal", "binding": "constructor"},
                    {"field": "api_key_env", "kind": "secret_env_name", "binding": "constructor",
                     "ctor_param": "api_key", "pass_as": "value", "required": False},
                ],
            },
            CTOR_BOUND_OPTIONAL_MODULE, "mod",
        )
        with patch.dict(os.environ, {"REAL_KEY": "sekrit"}, clear=False):
            client, _ = connector_loader.build_client(
                "optional_field_set", {"host": "example.com", "api_key_env": "REAL_KEY"}
            )
        self.assertEqual(client.api_key, "sekrit")

    def test_two_call_bound_fields_refused(self):
        _write_connector(
            self.root, "too_many_call_refs",
            {
                "connector": "too_many_call_refs",
                "implementation": {"module": "mod", "class": "FakeClient"},
                "shared_secrets": [],
                "connection_ref_fields": [
                    {"field": "a", "kind": "literal", "binding": "call"},
                    {"field": "b", "kind": "literal", "binding": "call"},
                ],
            },
            CALL_BOUND_MODULE, "mod",
        )
        with self.assertRaises(connector_loader.ConnectorError):
            connector_loader.build_client("too_many_call_refs", {"a": "1", "b": "2"})

    def test_load_connector_colors_returns_the_table(self):
        d = self.root / "colored"
        d.mkdir(parents=True, exist_ok=True)
        (d / "colors.py").write_text("COLOR_CODES = {'none': 0, 'red': 1}\n", encoding="utf-8")
        self.assertEqual(connector_loader.load_connector_colors("colored"), {"none": 0, "red": 1})

    def test_load_connector_colors_returns_empty_dict_when_no_colors_py(self):
        d = self.root / "no_colors"
        d.mkdir(parents=True, exist_ok=True)
        self.assertEqual(connector_loader.load_connector_colors("no_colors"), {})

    def test_two_connectors_own_colors_py_do_not_collide(self):
        for name, code in [("colors_a", "COLOR_CODES = {'x': 1}\n"), ("colors_b", "COLOR_CODES = {'x': 2}\n")]:
            d = self.root / name
            d.mkdir(parents=True, exist_ok=True)
            (d / "colors.py").write_text(code, encoding="utf-8")
        self.assertEqual(connector_loader.load_connector_colors("colors_a"), {"x": 1})
        self.assertEqual(connector_loader.load_connector_colors("colors_b"), {"x": 2})

    def test_loading_two_different_connectors_does_not_collide_in_sys_modules(self):
        _write_connector(
            self.root, "conn_a",
            {"connector": "conn_a", "implementation": {"module": "mod", "class": "FakeClient"},
             "shared_secrets": [], "connection_ref_fields": []},
            CALL_BOUND_MODULE, "mod",
        )
        _write_connector(
            self.root, "conn_b",
            {"connector": "conn_b", "implementation": {"module": "mod", "class": "FakeCtorClient"},
             "shared_secrets": [], "connection_ref_fields": [
                 {"field": "host", "kind": "literal", "binding": "constructor"},
                 {"field": "api_key", "kind": "literal", "binding": "constructor"},
             ]},
            CTOR_BOUND_MODULE, "mod",
        )
        cls_a, _ = connector_loader.load_connector("conn_a")
        cls_b, _ = connector_loader.load_connector("conn_b")
        self.assertEqual(cls_a.__name__, "FakeClient")
        self.assertEqual(cls_b.__name__, "FakeCtorClient")
        self.assertIsNot(cls_a, cls_b)

    def test_same_connector_name_in_different_roots_does_not_collide(self):
        root_a = self.root / "root_a"
        root_b = self.root / "root_b"
        _write_connector(
            root_a, "dup",
            {"connector": "dup", "implementation": {"module": "mod", "class": "FakeClient"},
             "shared_secrets": [], "connection_ref_fields": []},
            CALL_BOUND_MODULE, "mod",
        )
        _write_connector(
            root_b, "dup",
            {"connector": "dup", "implementation": {"module": "mod", "class": "FakeCtorClient"},
             "shared_secrets": [], "connection_ref_fields": [
                 {"field": "host", "kind": "literal", "binding": "constructor"},
             ]},
            CTOR_BOUND_MODULE, "mod",
        )

        cls_a, _ = connector_loader.load_connector("dup", connectors_root=root_a)
        cls_b, _ = connector_loader.load_connector("dup", connectors_root=root_b)

        self.assertEqual(cls_a.__name__, "FakeClient")
        self.assertEqual(cls_b.__name__, "FakeCtorClient")
        self.assertIsNot(cls_a, cls_b)


if __name__ == "__main__":
    unittest.main()
