"""Offline tests for local_drive_client.py - operates entirely on temp
directories, never touches a real network share or cloud-synced folder."""

import tempfile
import os
import unittest
import hashlib
from pathlib import Path

from local_drive_client import LocalDriveClient


class TestReadWriteFile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = LocalDriveClient(self.tmp.name)

    def test_write_then_read_round_trips(self):
        self.client.write_file("hub/README.md", "# Hello\n\nSome content.\n")
        self.assertEqual(self.client.read_file("hub/README.md"), "# Hello\n\nSome content.\n")

    def test_write_creates_parent_directories(self):
        self.client.write_file("hub/docs/DESIGN.md", "# Design\n")
        self.assertTrue((Path(self.tmp.name) / "hub" / "docs" / "DESIGN.md").exists())

    def test_write_overwrites_existing_content(self):
        self.client.write_file("hub/README.md", "first")
        self.client.write_file("hub/README.md", "second")
        self.assertEqual(self.client.read_file("hub/README.md"), "second")

    def test_read_missing_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            self.client.read_file("hub/nonexistent.md")

    def test_refuses_to_resolve_outside_base_path(self):
        with self.assertRaises(ValueError):
            self.client.read_file("../../outside.md")

    @unittest.skipUnless(os.name == "nt", "drive-letter paths are Windows-only")
    def test_root_base_path_allows_absolute_drive_root_children(self):
        client = LocalDriveClient("C:\\")
        self.assertEqual(client._resolve("jems/Share-jemsRepos.ps1"), Path("C:/jems/Share-jemsRepos.ps1"))

    def test_handles_non_text_extensions_the_same_as_any_other_file(self):
        """No domain assumption about file type - unlike ObsidianClient's
        own note-specific shape, this provider's contract is generic."""
        self.client.write_file("data/export.csv", "a,b\n1,2\n")
        self.assertEqual(self.client.read_file("data/export.csv"), "a,b\n1,2\n")


class TestReadWriteBytes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = LocalDriveClient(self.tmp.name)

    def test_write_then_read_round_trips_binary_content(self):
        payload = bytes(range(256))
        self.client.write_bytes("data/table.xlsx", payload)
        self.assertEqual(self.client.read_bytes("data/table.xlsx"), payload)

    def test_write_bytes_creates_parent_directories(self):
        self.client.write_bytes("hub/data/export.xlsx", b"PK\x03\x04")
        self.assertTrue((Path(self.tmp.name) / "hub" / "data" / "export.xlsx").exists())

    def test_write_bytes_accepts_content_type_and_returns_relative_path(self):
        """Matches google_drive_client's/onedrive_client's own write_bytes
        signature - tools/files/request_handler.py's upload_file handler
        calls every provider the same way, content_type included."""
        file_id = self.client.write_bytes("hub/data/export.xlsx", b"PK\x03\x04", "application/vnd.ms-excel")
        self.assertEqual(file_id, "hub/data/export.xlsx")
        self.assertEqual(self.client.read_bytes("hub/data/export.xlsx"), b"PK\x03\x04")

    def test_read_missing_bytes_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            self.client.read_bytes("nonexistent.xlsx")

    def test_write_bytes_refuses_to_resolve_outside_base_path(self):
        with self.assertRaises(ValueError):
            self.client.write_bytes("../../outside.xlsx", b"x")


class TestFileLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = LocalDriveClient(self.tmp.name)

    def test_delete_file_removes_file(self):
        self.client.write_file("source.txt", "content")
        self.client.delete_file("source.txt")
        with self.assertRaises(FileNotFoundError):
            self.client.read_file("source.txt")

    def test_move_file_preserves_content_and_creates_parent(self):
        self.client.write_file("source.txt", "content")
        self.client.move_file("source.txt", "archive/source.txt")
        self.assertEqual(self.client.read_file("archive/source.txt"), "content")
        with self.assertRaises(FileNotFoundError):
            self.client.read_file("source.txt")

    def test_copy_file_preserves_source_and_creates_parent(self):
        self.client.write_file("source.txt", "content")
        self.client.copy_file("source.txt", "archive/source.txt")
        self.assertEqual(self.client.read_file("source.txt"), "content")
        self.assertEqual(self.client.read_file("archive/source.txt"), "content")

    def test_rename_file_keeps_folder_changes_name(self):
        self.client.write_file("archive/old.txt", "content")
        self.client.rename_file("archive/old.txt", "new.txt")
        self.assertEqual(self.client.read_file("archive/new.txt"), "content")
        with self.assertRaises(FileNotFoundError):
            self.client.read_file("archive/old.txt")

    def test_lifecycle_operations_refuse_paths_outside_base_path(self):
        self.client.write_file("source.txt", "content")
        for operation in (
            lambda: self.client.delete_file("../../outside.txt"),
            lambda: self.client.move_file("source.txt", "../../outside.txt"),
            lambda: self.client.copy_file("source.txt", "../../outside.txt"),
        ):
            with self.assertRaises(ValueError):
                operation()

    def test_open_file_supports_managed_text_access(self):
        self.client.write_file("source.txt", "content")
        with self.client.open_file("source.txt") as handle:
            self.assertEqual(handle.read(), "content")

    def test_raw_read_returns_original_bytes(self):
        payload = b"\x00\xff\r\n"
        self.client.write_bytes("data.bin", payload)
        self.assertEqual(self.client.raw_read("data.bin"), payload)

    def test_edit_file_rewrites_editor_result(self):
        self.client.write_file("source.txt", "old")
        self.client.edit_file("source.txt", lambda text: text.replace("old", "new"))
        self.assertEqual(self.client.read_file("source.txt"), "new")

    def test_edit_file_requires_text_result(self):
        self.client.write_file("source.txt", "old")
        with self.assertRaises(TypeError):
            self.client.edit_file("source.txt", lambda _: b"new")

    def test_update_file_rejects_stale_hash(self):
        self.client.write_file("source.txt", "old")
        expected = hashlib.sha256(b"old").hexdigest()
        self.client.write_file("source.txt", "changed")
        with self.assertRaises(ValueError):
            self.client.update_file("source.txt", "new", expected_sha256=expected)

    def test_update_file_accepts_text_and_bytes(self):
        self.client.update_file("text.txt", "text")
        self.client.update_file("data.bin", b"\x00\x01")
        self.assertEqual(self.client.read_file("text.txt"), "text")
        self.assertEqual(self.client.raw_read("data.bin"), b"\x00\x01")

    def test_compare_files_returns_unified_diff(self):
        self.client.write_file("one.txt", "one\n")
        self.client.write_file("two.txt", "two\n")
        diff = self.client.compare_files("one.txt", "two.txt")
        self.assertIn("-one", diff)
        self.assertIn("+two", diff)
        self.assertEqual(self.client.compare_files("one.txt", "one.txt"), "")

    def test_metadata_and_exists(self):
        self.client.write_file("folder/source.txt", "content")
        metadata = self.client.metadata("folder/source.txt")
        self.assertTrue(self.client.exists("folder/source.txt"))
        self.assertFalse(self.client.exists("missing.txt"))
        self.assertEqual(metadata["path"], "folder/source.txt")
        self.assertTrue(metadata["is_file"])
        self.assertEqual(metadata["size"], 7)

    def test_create_folder_creates_nested_directory(self):
        self.client.create_folder("folder/nested")
        self.assertTrue((Path(self.tmp.name) / "folder" / "nested").is_dir())

    def test_move_folder_preserves_contents_and_creates_parent(self):
        self.client.write_file("source/a.txt", "a")
        self.client.write_file("source/sub/b.txt", "b")
        self.client.move_folder("source", "archive/2026/source")
        self.assertEqual(self.client.read_file("archive/2026/source/a.txt"), "a")
        self.assertEqual(self.client.read_file("archive/2026/source/sub/b.txt"), "b")
        self.assertFalse(self.client.exists("source"))

    def test_copy_folder_preserves_source_and_contents(self):
        self.client.write_file("source/a.txt", "a")
        self.client.write_file("source/sub/b.txt", "b")
        self.client.copy_folder("source", "backup/source")
        self.assertEqual(self.client.read_file("source/a.txt"), "a")
        self.assertEqual(self.client.read_file("backup/source/a.txt"), "a")
        self.assertEqual(self.client.read_file("backup/source/sub/b.txt"), "b")

    def test_delete_folder_removes_folder_and_contents(self):
        self.client.write_file("gone/a.txt", "a")
        self.client.write_file("gone/sub/b.txt", "b")
        self.client.delete_folder("gone")
        self.assertFalse(self.client.exists("gone"))

    def test_folder_operations_refuse_paths_outside_base_path(self):
        self.client.create_folder("source")
        for operation in (
            lambda: self.client.move_folder("source", "../../outside"),
            lambda: self.client.copy_folder("source", "../../outside"),
            lambda: self.client.delete_folder("../../outside"),
        ):
            with self.assertRaises(ValueError):
                operation()


class TestListFiles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = LocalDriveClient(self.tmp.name)
        self.client.write_file("hub/README.md", "x")
        self.client.write_file("hub/data.csv", "x")
        self.client.write_file("hub/docs/DESIGN.md", "x")
        self.client.write_file("tasks/README.md", "x")

    def test_lists_every_file_recursively_regardless_of_extension(self):
        files = self.client.list_files()
        self.assertEqual(
            files,
            ["hub/README.md", "hub/data.csv", "hub/docs/DESIGN.md", "tasks/README.md"],
        )

    def test_scopes_to_one_folder(self):
        files = self.client.list_files("hub")
        self.assertEqual(files, ["hub/README.md", "hub/data.csv", "hub/docs/DESIGN.md"])

    def test_prunes_skip_directories_without_descending(self):
        """Not just filtered out of the result - never walked at all.
        Simulates the real shape a repo root has (.git/node_modules/
        __pycache__ alongside real files)."""
        git_dir = Path(self.tmp.name) / "hub" / ".git" / "objects"
        git_dir.mkdir(parents=True)
        (git_dir / "not-a-real-file.txt").write_text("x")
        pycache_dir = Path(self.tmp.name) / "hub" / "__pycache__"
        pycache_dir.mkdir(parents=True)
        (pycache_dir / "also-not-a-file.txt").write_text("x")

        files = self.client.list_files()
        self.assertNotIn("hub/.git/objects/not-a-real-file.txt", files)
        self.assertNotIn("hub/__pycache__/also-not-a-file.txt", files)


class TestSweepNewFiles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = LocalDriveClient(self.tmp.name)

    def test_no_since_returns_every_file(self):
        self.client.write_file("a.txt", "x")
        self.client.write_file("b.txt", "y")
        results = self.client.sweep_new_files()
        self.assertEqual({r["path"] for r in results}, {"a.txt", "b.txt"})

    def test_since_in_the_future_filters_out_every_file(self):
        self.client.write_file("a.txt", "x")
        results = self.client.sweep_new_files(since="2099-01-01T00:00:00Z")
        self.assertEqual(results, [])

    def test_since_in_the_past_keeps_every_file(self):
        self.client.write_file("a.txt", "x")
        results = self.client.sweep_new_files(since="2000-01-01T00:00:00Z")
        self.assertEqual(len(results), 1)

    def test_results_have_an_iso8601_created_at(self):
        self.client.write_file("a.txt", "x")
        results = self.client.sweep_new_files()
        self.assertTrue(results[0]["created_at"].endswith("Z"))


class TestFindDuplicateGroups(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = LocalDriveClient(self.tmp.name)

    def test_groups_files_with_identical_content(self):
        self.client.write_file("a.txt", "same content")
        self.client.write_file("b.txt", "same content")
        self.client.write_file("c.txt", "different content")
        groups = self.client.find_duplicate_groups()
        self.assertEqual(len(groups), 1)
        (paths,) = groups.values()
        self.assertEqual(set(paths), {"a.txt", "b.txt"})

    def test_no_duplicates_returns_empty(self):
        self.client.write_file("a.txt", "unique")
        self.assertEqual(self.client.find_duplicate_groups(), {})

    def test_groups_keyed_by_real_md5_digest(self):
        self.client.write_file("a.txt", "hello")
        self.client.write_file("b.txt", "hello")
        groups = self.client.find_duplicate_groups()
        expected_digest = hashlib.md5(b"hello").hexdigest()
        self.assertIn(expected_digest, groups)


if __name__ == "__main__":
    unittest.main()
