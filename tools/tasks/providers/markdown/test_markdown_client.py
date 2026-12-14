"""Offline tests for markdown_client.py - operates entirely on temp
markdown files, never touches a real AUTOMATE.md."""

import tempfile
import unittest
from pathlib import Path

from markdown_client import MarkdownClient
from markdown_grammar import MarkdownTaskGrammar
from raw_file import RawFile


SAMPLE_DOC = """# AUTOMATE.md - open automation backlog

Intro prose, ignored by the parser.

## Color legend

- orange - seen, not processed
- yellow - blocked

## Inbox

New, untriaged notes land here via `cli.py add`.

- [ ] an existing inbox note

## Live items

### 1. orange Move X to Y

> quote line

Body prose for item 1.

### 2. yellow Do Z

Body prose for item 2.

## Reviewed, EXAMPLE-only

- one-liner A
- one-liner B
"""

EMPTY_INBOX_DOC = """# AUTOMATE.md

## Inbox

New, untriaged notes land here via `cli.py add`.

## Live items

### 1. orange Existing entry

Some body text.
"""

NESTED_DOC = (
    "# AUTOMATE.md\n"
    "\n"
    "## Inbox\n"
    "\n"
    "- [ ] Task one \U0001F53A  \n"
    "  \U0001F4C5 2026-09-17  \n"
    "  A second note paragraph.\n"
    "    - [ ] Subtask A  \n"
    "      Subtask A's own note\n"
    "    - [ ] Subtask B\n"
    "- [ ] Task two\n"
    "\n"
    "## Reviewed, EXAMPLE-only\n"
    "\n"
    "- one-liner A\n"
)


def _write(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "AUTOMATE.md"
    p.write_text(text, encoding="utf-8")
    return p


class TestReadDoc(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = MarkdownClient()

    def test_root_is_first_node_with_every_section_as_a_child(self):
        path = _write(Path(self.tmp.name), SAMPLE_DOC)
        doc = self.client.read_doc(str(path))
        root = doc["nodes"][0]
        self.assertEqual(root["id"], "root")
        self.assertEqual(
            root["children"],
            ["section::Color legend", "section::Inbox", "section::Live items", "section::Reviewed, EXAMPLE-only"],
        )

    def test_inbox_bullets_become_children(self):
        path = _write(Path(self.tmp.name), SAMPLE_DOC)
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        inbox = by_id["section::Inbox"]
        self.assertEqual(len(inbox.children), 1)
        item = by_id[inbox.children[0]]
        self.assertEqual(item.content, "an existing inbox note")
        self.assertFalse(item.checked)

    def test_live_items_are_parsed_from_h3_headings_not_bullets(self):
        path = _write(Path(self.tmp.name), SAMPLE_DOC)
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        live = by_id["section::Live items"]
        self.assertEqual(len(live.children), 2)
        first = by_id[live.children[0]]
        self.assertEqual(first.content, "1. orange Move X to Y")
        self.assertIn("Body prose for item 1.", first.note)
        self.assertIn("quote line", first.note)

    def test_checkbox_and_checked_state_parsed(self):
        doc_text = SAMPLE_DOC.replace(
            "- [ ] an existing inbox note", "- [x] a done note\n- [ ] an open note"
        )
        path = _write(Path(self.tmp.name), doc_text)
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        inbox = by_id["section::Inbox"]
        items = [by_id[c] for c in inbox.children]
        self.assertTrue(items[0].checked)
        self.assertTrue(items[0].checkbox)
        self.assertFalse(items[1].checked)
        self.assertTrue(items[1].checkbox)

    def test_nested_notes_and_subtasks_parsed(self):
        path = _write(Path(self.tmp.name), NESTED_DOC)
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        inbox = by_id["section::Inbox"]
        self.assertEqual(len(inbox.children), 2)

        task_one = by_id[inbox.children[0]]
        self.assertEqual(task_one.id, "item::Inbox::0")
        self.assertIn("Task one", task_one.content)
        self.assertEqual(
            task_one.note, "\U0001F4C5 2026-09-17\n\nA second note paragraph."
        )
        self.assertEqual(len(task_one.children), 2)

        subtask_a = by_id[task_one.children[0]]
        self.assertEqual(subtask_a.id, "item::Inbox::0.0")
        self.assertEqual(subtask_a.content, "Subtask A")
        self.assertEqual(subtask_a.note, "Subtask A's own note")
        self.assertEqual(subtask_a.children, [])

        subtask_b = by_id[task_one.children[1]]
        self.assertEqual(subtask_b.id, "item::Inbox::0.1")
        self.assertEqual(subtask_b.content, "Subtask B")

        task_two = by_id[inbox.children[1]]
        self.assertEqual(task_two.id, "item::Inbox::1")
        self.assertEqual(task_two.content, "Task two")
        self.assertEqual(task_two.note, "")

    def test_non_checkbox_grouping_node_keeps_nested_tasks(self):
        path = _write(
            Path(self.tmp.name),
            "# Tasks\n\n## Inbox\n\n"
            "- [ ] Parent task\n"
            "    - Grouping node\n"
            "        - [x] Completed child\n",
        )
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])

        parent = by_id["item::Inbox::0"]
        grouping = by_id[parent.children[0]]
        child = by_id[grouping.children[0]]

        self.assertEqual(grouping.content, "Grouping node")
        self.assertFalse(grouping.checkbox)
        self.assertEqual(child.content, "Completed child")
        self.assertTrue(child.checked)


class TestRawFile(unittest.TestCase):
    def test_round_trips_raw_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = RawFile(str(Path(tmp) / "nested" / "notes.md"))
            file.path.parent.mkdir()
            file.write("# Notes\n\nplain text\n")
            self.assertEqual(file.read(), "# Notes\n\nplain text\n")

    def test_uses_configured_file_provider(self):
        class MemoryFile:
            def __init__(self):
                self.files = {}

            def read_file(self, path):
                return self.files[path]

            def write_file(self, path, content):
                self.files[path] = content

        client = MemoryFile()
        file = RawFile("notes.md", client)
        file.write("# Notes\n")
        self.assertEqual(file.read(), "# Notes\n")
        self.assertEqual(client.files, {"notes.md": "# Notes\n"})


class TestMarkdownTaskGrammar(unittest.TestCase):
    def test_parse_and_mutations_operate_on_in_memory_text(self):
        grammar = MarkdownTaskGrammar(NESTED_DOC)
        new_id = grammar.insert_node("section::Inbox", "Task three", note="first note")
        grammar.edit_node(new_id, content="Task three updated", checked=True)
        grammar.move_node(new_id, "section::Reviewed, EXAMPLE-only")

        parsed = MarkdownTaskGrammar(grammar.text)
        by_id = parsed.index_nodes(parsed.read_doc()["nodes"])
        moved = next(node for node in by_id.values() if node.content == "Task three updated")
        self.assertTrue(moved.checked)
        self.assertEqual(moved.note, "first note")

        grammar.delete_node("item::Inbox::0")
        remaining = MarkdownTaskGrammar(grammar.text).read_doc()
        by_id = MarkdownTaskGrammar.index_nodes(remaining["nodes"])
        self.assertNotIn("Task one", {node.content for node in by_id.values()})


class TestFindChildByContent(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = MarkdownClient()

    def test_finds_section_by_exact_title(self):
        path = _write(Path(self.tmp.name), SAMPLE_DOC)
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        found = MarkdownClient.find_child_by_content(by_id, "root", "Inbox")
        self.assertIsNotNone(found)
        self.assertEqual(found.id, "section::Inbox")

    def test_returns_none_for_unknown_title(self):
        path = _write(Path(self.tmp.name), SAMPLE_DOC)
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        self.assertIsNone(MarkdownClient.find_child_by_content(by_id, "root", "Nope"))


class TestWalkDescendantsAndChildContents(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = MarkdownClient()

    def test_walk_descendants_includes_subtasks(self):
        path = _write(Path(self.tmp.name), NESTED_DOC)
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        descendants = {n.content for n in MarkdownClient.walk_descendants(by_id, "section::Inbox")}
        self.assertIn("Subtask A", descendants)
        self.assertIn("Subtask B", descendants)
        self.assertIn("Task two", descendants)

    def test_child_contents(self):
        path = _write(Path(self.tmp.name), SAMPLE_DOC)
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        contents = MarkdownClient.child_contents(by_id, "section::Reviewed, EXAMPLE-only")
        self.assertEqual(contents, ["one-liner A", "one-liner B"])


class TestInsertNode(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = MarkdownClient()

    def test_top_insert_lands_above_existing_bullets(self):
        path = _write(Path(self.tmp.name), SAMPLE_DOC)
        self.client.insert_node(str(path), "section::Inbox", "brand new idea", index=0, color=1)
        text = path.read_text(encoding="utf-8")
        inbox_body = text.split("## Inbox")[1].split("## Live items")[0]
        lines = [l for l in inbox_body.splitlines() if l.startswith("- ")]
        self.assertEqual(lines[0], "- [ ] \U0001F534 brand new idea")
        self.assertIn("an existing inbox note", lines[1])

    def test_bottom_insert_lands_after_existing_bullets(self):
        path = _write(Path(self.tmp.name), SAMPLE_DOC)
        self.client.insert_node(str(path), "section::Inbox", "goes last", index=-1)
        text = path.read_text(encoding="utf-8")
        inbox_body = text.split("## Inbox")[1].split("## Live items")[0]
        lines = [l for l in inbox_body.splitlines() if l.startswith("- ")]
        self.assertIn("an existing inbox note", lines[0])
        self.assertIn("goes last", lines[-1])

    def test_insert_into_empty_section_keeps_framing_prose(self):
        path = _write(Path(self.tmp.name), EMPTY_INBOX_DOC)
        self.client.insert_node(str(path), "section::Inbox", "first ever note", index=0)
        text = path.read_text(encoding="utf-8")
        self.assertIn("New, untriaged notes land here via `cli.py add`.", text)
        self.assertIn("first ever note", text)
        self.assertLess(text.index("New, untriaged"), text.index("first ever note"))

    def test_insert_preserves_every_other_section_byte_for_byte(self):
        path = _write(Path(self.tmp.name), SAMPLE_DOC)
        self.client.insert_node(str(path), "section::Inbox", "x")
        text = path.read_text(encoding="utf-8")
        self.assertIn("### 1. orange Move X to Y", text)
        self.assertIn("> quote line", text)
        self.assertIn("- one-liner A", text)
        self.assertIn("- one-liner B", text)

    def test_note_becomes_a_plain_continuation_line_not_a_bullet(self):
        path = _write(Path(self.tmp.name), SAMPLE_DOC)
        self.client.insert_node(str(path), "section::Inbox", "idea", note="extra detail")
        text = path.read_text(encoding="utf-8")
        self.assertIn("- [ ] idea  \n", text)  # trailing hard break - a note follows
        self.assertIn("  extra detail\n", text)
        self.assertNotIn("- extra detail", text)
        self.assertNotIn("idea — extra detail", text)

    def test_note_with_no_continuation_has_no_trailing_hard_break(self):
        path = _write(Path(self.tmp.name), SAMPLE_DOC)
        self.client.insert_node(str(path), "section::Inbox", "idea")
        text = path.read_text(encoding="utf-8")
        self.assertIn("- [ ] idea\n", text)
        self.assertNotIn("- [ ] idea  \n", text)

    def test_multi_paragraph_note_becomes_multiple_continuation_lines(self):
        path = _write(Path(self.tmp.name), SAMPLE_DOC)
        new_id = self.client.insert_node(
            str(path), "section::Inbox", "idea", note="paragraph one\n\nparagraph two"
        )
        text = path.read_text(encoding="utf-8")
        self.assertIn("  paragraph one  \n", text)  # hard break - another paragraph follows
        self.assertIn("  paragraph two\n", text)  # last paragraph - no hard break
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        self.assertEqual(by_id[new_id].note, "paragraph one\n\nparagraph two")

    def test_single_line_breaks_in_a_note_stay_indented(self):
        path = _write(Path(self.tmp.name), SAMPLE_DOC)
        new_id = self.client.insert_node(
            str(path), "section::Inbox", "idea", note="line one\nline two\r\nline three"
        )
        text = path.read_text(encoding="utf-8")
        self.assertIn("  line one  \n  line two  \n  line three\n", text)
        self.assertNotIn("\nline two", text)
        by_id = self.client.index_nodes(self.client.read_doc(str(path))["nodes"])
        self.assertEqual(by_id[new_id].note, "line one\n\nline two\n\nline three")

    def test_note_lines_starting_with_dash_remain_note_text(self):
        path = _write(Path(self.tmp.name), (
            "# AUTOMATE.md\n\n## Inbox\n\n"
            "- [ ] Parent\n"
            "  - note bullet\n"
            "  - [x] checkbox-like note\n"
            "    - [x] Actual child\n"
        ))
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        parent = by_id["item::Inbox::0"]
        child = by_id[parent.children[0]]

        self.assertEqual(parent.note, "- note bullet\n\n- [x] checkbox-like note")
        self.assertEqual(child.content, "Actual child")
        self.assertTrue(child.checked)

    def test_checked_checkbox_round_trips(self):
        path = _write(Path(self.tmp.name), SAMPLE_DOC)
        self.client.insert_node(str(path), "section::Inbox", "done thing", checkbox=True, checked=True)
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        inbox = by_id["section::Inbox"]
        new_item = next(by_id[c] for c in inbox.children if by_id[c].content == "done thing")
        self.assertTrue(new_item.checked)

    def test_unknown_section_raises(self):
        path = _write(Path(self.tmp.name), SAMPLE_DOC)
        with self.assertRaises(ValueError):
            self.client.insert_node(str(path), "section::Nope", "x")

    def test_invalid_parent_id_shape_raises(self):
        path = _write(Path(self.tmp.name), SAMPLE_DOC)
        with self.assertRaises(ValueError):
            self.client.insert_node(str(path), "bogus::Inbox::0", "x")

    def test_insert_subtask_under_existing_item(self):
        path = _write(Path(self.tmp.name), NESTED_DOC)
        new_id = self.client.insert_node(str(path), "item::Inbox::1", "a new subtask", index=0)
        self.assertEqual(new_id, "item::Inbox::1.0")
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        task_two = by_id["item::Inbox::1"]
        self.assertEqual(len(task_two.children), 1)
        self.assertEqual(by_id[task_two.children[0]].content, "a new subtask")

    def test_insert_subtask_top_lands_before_existing_subtasks(self):
        path = _write(Path(self.tmp.name), NESTED_DOC)
        self.client.insert_node(str(path), "item::Inbox::0", "new first subtask", index=0)
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        task_one = by_id["item::Inbox::0"]
        contents = [by_id[c].content for c in task_one.children]
        self.assertEqual(contents, ["new first subtask", "Subtask A", "Subtask B"])
        # The task's own notes (parsed before any subtasks) are untouched.
        self.assertIn("2026-09-17", task_one.note)

    def test_insert_subtask_with_note_deeper_indent(self):
        path = _write(Path(self.tmp.name), NESTED_DOC)
        self.client.insert_node(str(path), "item::Inbox::1", "sub", note="sub's note")
        text = path.read_text(encoding="utf-8")
        self.assertIn("    - [ ] sub  \n", text)  # trailing hard break - its note follows
        self.assertIn("      sub's note\n", text)  # indent+2 relative to the subtask (4+2=6)

    def test_first_subtask_under_a_parent_with_a_note_lands_after_the_note(self):
        doc = (
            "# AUTOMATE.md\n\n## Inbox\n\n"
            "- [ ] Follow up with a leader\n"
            "  A note about the leader.\n"
        )
        path = _write(Path(self.tmp.name), doc)
        self.client.insert_node(str(path), "item::Inbox::0", "A subtask", index=0)
        by_id = self.client.index_nodes(self.client.read_doc(str(path))["nodes"])
        parent = by_id["item::Inbox::0"]
        self.assertEqual(parent.note, "A note about the leader.")
        self.assertEqual([by_id[c].content for c in parent.children], ["A subtask"])


class TestEditNode(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = MarkdownClient()

    def test_edit_content(self):
        path = _write(Path(self.tmp.name), NESTED_DOC)
        self.client.edit_node(str(path), "item::Inbox::1", content="Task two renamed")
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        self.assertEqual(by_id["item::Inbox::1"].content, "Task two renamed")

    def test_edit_checked(self):
        path = _write(Path(self.tmp.name), NESTED_DOC)
        self.client.edit_node(str(path), "item::Inbox::1", checked=True)
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        self.assertTrue(by_id["item::Inbox::1"].checked)

    def test_edit_color(self):
        path = _write(Path(self.tmp.name), NESTED_DOC)
        self.client.edit_node(str(path), "item::Inbox::1", color=4)
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        self.assertEqual(by_id["item::Inbox::1"].color, 4)

    def test_blue_color_round_trips(self):
        path = _write(Path(self.tmp.name), NESTED_DOC)
        node_id = self.client.insert_node(
            str(path), "section::Inbox", "Remove old task", color=5,
        )
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        self.assertEqual(by_id[node_id].color, 5)
        self.assertEqual(by_id[node_id].content, "\U0001F535 Remove old task")

    def test_recoloring_an_already_colored_node_does_not_leave_the_old_emoji(self):
        path = _write(Path(self.tmp.name), NESTED_DOC)
        self.client.edit_node(str(path), "item::Inbox::1", color=2)  # orange first
        self.client.edit_node(str(path), "item::Inbox::1", color=4)  # then green
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        node = by_id["item::Inbox::1"]
        self.assertEqual(node.color, 4)
        self.assertEqual(node.content, "\U0001F7E2 Task two")  # exactly one emoji: the new one
        text = path.read_text(encoding="utf-8")
        self.assertNotIn("\U0001F7E0", text)  # old orange emoji gone from the file

    def test_insert_node_with_already_colored_content_does_not_double_encode(self):
        """Same root cause, the insert_node side - matters for
        engine.copy_subtree (migrate/snapshot_import.py's own copy engine),
        which passes a SOURCE node's already-emoji-embedded `.content`
        straight through alongside an explicit `color=` when the source
        itself is markdown and the node being copied already had a
        color."""
        path = _write(Path(self.tmp.name), NESTED_DOC)
        already_colored_content = "\U0001F7E1 Some copied step"  # yellow emoji pre-baked in, as a source .content would be
        new_id = self.client.insert_node(
            str(path), "section::Inbox", already_colored_content, color=4,  # target color: green
        )
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        node = by_id[new_id]
        self.assertEqual(node.color, 4)
        # exactly one emoji (the new green one) - old yellow one not left behind
        self.assertEqual(node.content, "\U0001F7E2 Some copied step")

    def test_edit_note_replaces_existing_note_but_keeps_subtasks(self):
        path = _write(Path(self.tmp.name), NESTED_DOC)
        self.client.edit_node(str(path), "item::Inbox::0", note="replaced note")
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        task_one = by_id["item::Inbox::0"]
        self.assertEqual(task_one.note, "replaced note")
        self.assertEqual(len(task_one.children), 2)
        self.assertEqual(by_id[task_one.children[0]].content, "Subtask A")

    def test_edit_subtask_leaves_parent_and_sibling_untouched(self):
        path = _write(Path(self.tmp.name), NESTED_DOC)
        self.client.edit_node(str(path), "item::Inbox::0.0", content="Subtask A renamed")
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        self.assertEqual(by_id["item::Inbox::0.0"].content, "Subtask A renamed")
        self.assertEqual(by_id["item::Inbox::0.1"].content, "Subtask B")
        self.assertIn("Task one", by_id["item::Inbox::0"].content)


class TestBucketCounts(unittest.TestCase):
    """A bucket count stamped on a section heading ("## Inbox (2)") renames
    the heading but never changes a section or item id."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = MarkdownClient()

    def test_edit_section_content_rewrites_the_heading(self):
        path = _write(Path(self.tmp.name), NESTED_DOC)
        self.client.edit_node(str(path), "section::Inbox", content="Inbox (2)")
        text = path.read_text(encoding="utf-8")
        self.assertIn("## Inbox (2)\n", text)
        self.assertEqual(text.replace("## Inbox (2)\n", "## Inbox\n"), NESTED_DOC)

    def test_ids_ignore_the_count_suffix(self):
        path = _write(Path(self.tmp.name), NESTED_DOC.replace("## Inbox\n", "## Inbox (2)\n"))
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        self.assertEqual(by_id["section::Inbox"].content, "Inbox (2)")
        self.assertEqual(by_id["item::Inbox::1"].content, "Task two")
        self.assertEqual(by_id["item::Inbox::0.1"].content, "Subtask B")

    def test_find_child_by_bare_title_matches_a_counted_heading(self):
        path = _write(Path(self.tmp.name), NESTED_DOC.replace("## Inbox\n", "## Inbox (2)\n"))
        by_id = self.client.index_nodes(self.client.read_doc(str(path))["nodes"])
        found = MarkdownClient.find_child_by_content(by_id, "root", "Inbox")
        self.assertEqual(found.id, "section::Inbox")

    def test_writes_work_under_a_counted_heading(self):
        path = _write(Path(self.tmp.name), NESTED_DOC.replace("## Inbox\n", "## Inbox (2)\n"))
        new_id = self.client.insert_node(str(path), "section::Inbox", "Task three")
        self.assertEqual(new_id, "item::Inbox::2")
        self.client.edit_node(str(path), "item::Inbox::1", checked=True)
        self.client.move_node(str(path), "item::Inbox::2", "section::Reviewed, EXAMPLE-only")
        by_id = self.client.index_nodes(self.client.read_doc(str(path))["nodes"])
        self.assertTrue(by_id["item::Inbox::1"].checked)
        self.assertEqual(by_id["item::Reviewed, EXAMPLE-only::1"].content, "Task three")

    def test_count_change_keeps_item_ids(self):
        path = _write(Path(self.tmp.name), NESTED_DOC.replace("## Inbox\n", "## Inbox (2)\n"))
        self.client.edit_node(str(path), "section::Inbox", content="Inbox (1)")
        by_id = self.client.index_nodes(self.client.read_doc(str(path))["nodes"])
        self.assertEqual(by_id["section::Inbox"].content, "Inbox (1)")
        self.assertEqual(by_id["item::Inbox::0"].content, "Task one \U0001F53A")

    def test_section_note_checked_or_color_is_rejected(self):
        path = _write(Path(self.tmp.name), NESTED_DOC)
        with self.assertRaises(ValueError):
            self.client.edit_node(str(path), "section::Inbox", note="x")
        self.assertEqual(path.read_text(encoding="utf-8"), NESTED_DOC)


class TestMoveNode(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = MarkdownClient()

    def test_move_task_to_another_section(self):
        path = _write(Path(self.tmp.name), SAMPLE_DOC)
        self.client.move_node(str(path), "item::Inbox::0", "section::Reviewed, EXAMPLE-only")
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        inbox = by_id["section::Inbox"]
        self.assertEqual(len(inbox.children), 0)
        reviewed = by_id["section::Reviewed, EXAMPLE-only"]
        moved_contents = [by_id[c].content for c in reviewed.children]
        self.assertIn("an existing inbox note", moved_contents)

    def test_move_task_under_another_task_reindents_subtree(self):
        path = _write(Path(self.tmp.name), NESTED_DOC)
        self.client.move_node(str(path), "item::Inbox::1", "item::Inbox::0", index=-1)
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        task_one = by_id["item::Inbox::0"]
        contents = [by_id[c].content for c in task_one.children]
        self.assertEqual(contents, ["Subtask A", "Subtask B", "Task two"])

    def test_move_preserves_notes_and_subtasks_of_moved_item(self):
        path = _write(Path(self.tmp.name), NESTED_DOC)
        self.client.move_node(str(path), "item::Inbox::0", "section::Reviewed, EXAMPLE-only")
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        reviewed = by_id["section::Reviewed, EXAMPLE-only"]
        moved = next(by_id[c] for c in reviewed.children if "Task one" in by_id[c].content)
        self.assertEqual(len(moved.children), 2)
        self.assertEqual(moved.note, "\U0001F4C5 2026-09-17\n\nA second note paragraph.")

    def test_move_task_under_parent_with_note_but_no_children_keeps_note_attached(self):
        doc = (
            "# AUTOMATE.md\n\n## Inbox\n\n"
            "- [ ] Parent task\n"
            "  Parent note.\n"
            "- [ ] Child task\n"
        )
        path = _write(Path(self.tmp.name), doc)
        self.client.move_node(str(path), "item::Inbox::1", "item::Inbox::0")
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        parent = by_id["item::Inbox::0"]
        self.assertEqual(parent.note, "Parent note.")
        self.assertEqual([by_id[c].content for c in parent.children], ["Child task"])

    def test_move_reindents_note_continuation_lines_not_just_bullets(self):
        # A note is a plain (non-bullet) continuation line, not a bullet -
        # _reindent_block needs its own handling for it, separate from the
        # bullet-reindent path (see that function's own docstring).
        path = _write(Path(self.tmp.name), NESTED_DOC)
        # Removing item 0 (Task one) shifts Task two down to index 0 in the
        # post-removal text move_node re-parses against - see move_node's
        # own comment on why the target is re-located after removal.
        self.client.move_node(str(path), "item::Inbox::0", "item::Inbox::0", index=-1)
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        task_two = by_id["item::Inbox::0"]
        self.assertEqual(task_two.content, "Task two")
        moved = next(by_id[c] for c in task_two.children if "Task one" in by_id[c].content)
        self.assertEqual(moved.note, "\U0001F4C5 2026-09-17\n\nA second note paragraph.")
        self.assertEqual(len(moved.children), 2)
        text = path.read_text(encoding="utf-8")
        # moved.indent is now 4 (a subtask), so its own note continuation
        # lines must sit at 4+2=6 spaces, not their old 0+2=2.
        self.assertIn("      \U0001F4C5 2026-09-17  \n", text)
        self.assertEqual(text.count("\U0001F4C5 2026-09-17"), 1)


    # Blank-line layout around a moved item. An item's parsed range runs up
    # to the next heading, so the last item in a section used to carry the
    # section's separating blank line with it: the source section ended up
    # glued to the next heading and the target list gained a stray blank.

    def test_moving_last_item_leaves_the_section_separator_behind(self):
        doc = (
            "# Board\n\n## To Do (2)\n\n"
            "- [ ] Open task\n"
            "- [x] Finished task  \n"
            "  Its note.\n\n"
            "## Design (0)\n\n"
            "## Done\n\n"
            "- [x] Old one\n"
            "- [x] Old two\n"
        )
        path = _write(Path(self.tmp.name), doc)
        self.client.move_node(str(path), "item::To Do::1", "section::Done", index=0)
        self.assertEqual(
            path.read_text(encoding="utf-8"),
            "# Board\n\n## To Do (2)\n\n"
            "- [ ] Open task\n\n"
            "## Design (0)\n\n"
            "## Done\n\n"
            "- [x] Finished task  \n"
            "  Its note.\n"
            "- [x] Old one\n"
            "- [x] Old two\n",
        )

    def test_moving_to_the_top_of_a_loose_list_keeps_its_blank_lines(self):
        doc = (
            "# Board\n\n## To Do\n\n"
            "- [x] Finished task\n"
            "- [ ] Open task\n\n"
            "## Done\n\n"
            "- [x] Old one\n\n"
            "- [x] Old two\n"
        )
        path = _write(Path(self.tmp.name), doc)
        self.client.move_node(str(path), "item::To Do::0", "section::Done", index=0)
        self.assertEqual(
            path.read_text(encoding="utf-8"),
            "# Board\n\n## To Do\n\n"
            "- [ ] Open task\n\n"
            "## Done\n\n"
            "- [x] Finished task\n\n"
            "- [x] Old one\n\n"
            "- [x] Old two\n",
        )

    def test_moving_to_the_end_lands_above_the_next_section_separator(self):
        doc = (
            "# Board\n\n## Inbox\n\n"
            "- [x] Finished task\n\n"
            "## Done\n\n"
            "- [x] Old one\n\n"
            "## Archive\n"
        )
        path = _write(Path(self.tmp.name), doc)
        self.client.move_node(str(path), "item::Inbox::0", "section::Done", index=-1)
        self.assertEqual(
            path.read_text(encoding="utf-8"),
            "# Board\n\n## Inbox\n\n"
            "## Done\n\n"
            "- [x] Old one\n"
            "- [x] Finished task\n\n"
            "## Archive\n",
        )

    def test_moving_a_middle_item_of_a_loose_list_leaves_one_blank_line(self):
        doc = (
            "# Board\n\n## To Do\n\n"
            "- [ ] First\n\n"
            "- [x] Middle\n\n"
            "- [ ] Last\n\n"
            "## Done\n\n"
            "- [x] Old\n"
        )
        path = _write(Path(self.tmp.name), doc)
        self.client.move_node(str(path), "item::To Do::1", "section::Done", index=0)
        self.assertEqual(
            path.read_text(encoding="utf-8"),
            "# Board\n\n## To Do\n\n"
            "- [ ] First\n\n"
            "- [ ] Last\n\n"
            "## Done\n\n"
            "- [x] Middle\n"
            "- [x] Old\n",
        )


class TestDeleteNode(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = MarkdownClient()

    def test_delete_task_removes_its_whole_subtree(self):
        path = _write(Path(self.tmp.name), NESTED_DOC)
        self.client.delete_node(str(path), "item::Inbox::0")
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        inbox = by_id["section::Inbox"]
        contents = [by_id[c].content for c in inbox.children]
        self.assertEqual(contents, ["Task two"])
        text = path.read_text(encoding="utf-8")
        self.assertNotIn("Subtask A", text)

    def test_delete_subtask_leaves_parent_and_other_subtask(self):
        path = _write(Path(self.tmp.name), NESTED_DOC)
        self.client.delete_node(str(path), "item::Inbox::0.0")
        doc = self.client.read_doc(str(path))
        by_id = self.client.index_nodes(doc["nodes"])
        task_one = by_id["item::Inbox::0"]
        contents = [by_id[c].content for c in task_one.children]
        self.assertEqual(contents, ["Subtask B"])


if __name__ == "__main__":
    unittest.main()
