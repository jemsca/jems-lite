"""Offline tests for template_store.py. JSON round-trip tests use a temp
CLIENTS_ROOT (never touches real C:/clients, same convention as
test_action_loader.py). The one real-IO test at the bottom instantiates a
template into a real markdown doc via engine.copy_subtree(), to
prove template_to_node_tree()'s own adapter shape is actually accepted by
that function, not just plausible."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import engine
import template_store

MarkdownClient, _ = engine.connector_loader.load_connector("markdown", engine._PROVIDERS_ROOT)


class TestTemplateStoreCRUD(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clients_root = Path(self.tmp.name)
        patcher = patch.object(template_store, "CLIENTS_ROOT", self.clients_root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_load_missing_template_raises(self):
        with self.assertRaises(FileNotFoundError):
            template_store.load_template("example", "no-such-template")

    def test_save_then_load_round_trips(self):
        data = {"title": "Process withdrawal #register", "note": "", "children": [
            {"title": "Confirm with member", "note": ""},
        ]}
        template_store.save_template("example", "withdrawal", data)
        loaded = template_store.load_template("example", "withdrawal")
        self.assertEqual(loaded, data)

    def test_list_templates_empty_when_no_folder(self):
        self.assertEqual(template_store.list_templates("example"), [])

    def test_list_templates_returns_saved_ids_sorted(self):
        template_store.save_template("example", "zeta", {"title": "Z"})
        template_store.save_template("example", "alpha", {"title": "A"})
        self.assertEqual(template_store.list_templates("example"), ["alpha", "zeta"])

    def test_delete_removes_it(self):
        template_store.save_template("example", "withdrawal", {"title": "W"})
        template_store.delete_template("example", "withdrawal")
        self.assertEqual(template_store.list_templates("example"), [])

    def test_delete_missing_is_a_noop(self):
        template_store.delete_template("example", "no-such-template")  # must not raise


class TestTemplateToNodeTree(unittest.TestCase):
    def test_single_node_no_children(self):
        by_id, root = template_store.template_to_node_tree({"title": "Solo step", "note": "a note"})
        self.assertEqual(root.content, "Solo step")
        self.assertEqual(root.note, "a note")
        self.assertEqual(root.children, [])
        self.assertEqual(by_id[root.id], root)

    def test_nested_children_get_unique_ids(self):
        template = {
            "title": "Process withdrawal #register", "note": "",
            "children": [
                {"title": "Confirm with member", "note": ""},
                {"title": "Add the refund entry", "note": "[action:bookkeeping.create_refund_entry]"},
            ],
        }
        by_id, root = template_store.template_to_node_tree(template)
        self.assertEqual(root.content, "Process withdrawal #register")
        self.assertEqual(len(root.children), 2)
        ids = [root.id] + root.children
        self.assertEqual(len(ids), len(set(ids)))  # all unique
        child1 = by_id[root.children[0]]
        child2 = by_id[root.children[1]]
        self.assertEqual(child1.content, "Confirm with member")
        self.assertEqual(child2.note, "[action:bookkeeping.create_refund_entry]")

    def test_missing_note_defaults_to_empty_string(self):
        _by_id, root = template_store.template_to_node_tree({"title": "No note field"})
        self.assertEqual(root.note, "")

    def test_default_fields_are_neutral(self):
        """checked/color/heading default so a fresh instantiation never
        accidentally looks already-done, colored, or headed - a plain,
        ordinary new step. checkbox defaults to True (not False) - a real
        design constraint found via this module's own real-IO test:
        markdown deliberately drops a nested non-checkbox bullet
        rather than filing it as a child - see template_to_node_tree's
        own docstring."""
        _by_id, root = template_store.template_to_node_tree({"title": "Step"})
        self.assertFalse(root.checked)
        self.assertTrue(root.checkbox)
        self.assertEqual(root.color, 0)
        self.assertEqual(root.heading, 0)


class TestTemplateInstantiationRealIO(unittest.TestCase):
    """template_to_node_tree()'s own by_id/root really is accepted by
    engine.copy_subtree() unchanged - real IO against a markdown
    doc, no mocking."""

    def test_instantiate_via_copy_subtree(self):
        with tempfile.TemporaryDirectory() as tmp:
            doc_path = Path(tmp) / "jems.md"
            doc_path.write_text("# Doc\n\n## Doing\n\n", encoding="utf-8")
            provider = MarkdownClient()

            template = {
                "title": "Process withdrawal #register", "note": "",
                "children": [
                    {"title": "Confirm with member", "note": ""},
                    {"title": "Add the refund entry", "note": "[action:bookkeeping.create_refund_entry]"},
                ],
            }
            by_id, root = template_store.template_to_node_tree(template)
            new_id = engine.copy_subtree(provider, str(doc_path), by_id, root, "section::Doing", index=0)

            doc_by_id = provider.index_nodes(provider.read_doc(str(doc_path))["nodes"])
            new_task = doc_by_id[new_id]
            self.assertEqual(new_task.content, "Process withdrawal #register")
            self.assertEqual(len(new_task.children), 2)
            step1 = doc_by_id[new_task.children[0]]
            step2 = doc_by_id[new_task.children[1]]
            self.assertEqual(step1.content, "Confirm with member")
            self.assertEqual(step2.note, "[action:bookkeeping.create_refund_entry]")


if __name__ == "__main__":
    unittest.main()
