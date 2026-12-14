"""Offline tests for local_photos_client.py - a fake #files-duck-typed
provider (sweep_new_files/find_duplicate_groups), never a real local
path or a real hub round trip. Mirrors providers/excel/test_excel_
photos_client.py's own FakeFilesProvider shape."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from local_photos_client import LocalPhotosClient, build_client_for_instance  # noqa: E402


class FakeFilesProvider:
    """Duck-types hub_files_provider.HubFilesProvider's own contract -
    sweep_new_files(folder, since=None) / find_duplicate_groups(folder) -
    the only shape LocalPhotosClient needs. Records every call's folder
    so a test can confirm album_id/self.folder scoping."""

    def __init__(self):
        self.entries_by_folder = {}
        self.groups_by_folder = {}
        self.sweep_calls = []
        self.dedup_calls = []

    def sweep_new_files(self, folder="", since=None):
        self.sweep_calls.append((folder, since))
        entries = self.entries_by_folder.get(folder, [])
        if since is None:
            return list(entries)
        return [e for e in entries if e["created_at"] >= since]

    def find_duplicate_groups(self, folder=""):
        self.dedup_calls.append(folder)
        return self.groups_by_folder.get(folder, {})


class TestListMediaItems(unittest.TestCase):
    def test_finds_photo_extensions_only(self):
        files = FakeFilesProvider()
        files.entries_by_folder[""] = [
            {"path": "a.jpg", "created_at": "2026-10-20T00:00:00Z"},
            {"path": "b.png", "created_at": "2026-10-19T00:00:00Z"},
            {"path": "notes.txt", "created_at": "2026-10-21T00:00:00Z"},
        ]
        client = LocalPhotosClient(files)
        filenames = sorted(item.filename for item in client.list_media_items())
        self.assertEqual(filenames, ["a.jpg", "b.png"])

    def test_media_item_fields(self):
        files = FakeFilesProvider()
        files.entries_by_folder[""] = [{"path": "photo.jpg", "created_at": "2026-10-20T00:00:00Z"}]
        client = LocalPhotosClient(files)
        item = client.list_media_items()[0]
        self.assertEqual(item.id, "photo.jpg")
        self.assertEqual(item.mime_type, "image/jpeg")
        self.assertEqual(item.creation_time, "2026-10-20T00:00:00Z")

    def test_album_scopes_to_subfolder(self):
        files = FakeFilesProvider()
        files.entries_by_folder["album1"] = [{"path": "album1/a.jpg", "created_at": "2026-10-20T00:00:00Z"}]
        client = LocalPhotosClient(files)
        items = client.list_media_items(album_id="album1")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].id, "album1/a.jpg")
        self.assertEqual(files.sweep_calls, [("album1", None)])

    def test_folder_and_album_id_combine(self):
        files = FakeFilesProvider()
        files.entries_by_folder["shutterfly/album1"] = [
            {"path": "shutterfly/album1/a.jpg", "created_at": "2026-10-20T00:00:00Z"},
        ]
        client = LocalPhotosClient(files, folder="shutterfly")
        items = client.list_media_items(album_id="album1")
        self.assertEqual(len(items), 1)
        self.assertEqual(files.sweep_calls, [("shutterfly/album1", None)])

    def test_max_results_caps_list(self):
        files = FakeFilesProvider()
        files.entries_by_folder[""] = [
            {"path": "a.jpg", "created_at": "2026-10-20T00:00:00Z"},
            {"path": "b.jpg", "created_at": "2026-10-19T00:00:00Z"},
        ]
        client = LocalPhotosClient(files)
        items = client.list_media_items(max_results=1)
        self.assertEqual(len(items), 1)


class TestSweepNewItems(unittest.TestCase):
    def test_passes_since_through(self):
        files = FakeFilesProvider()
        files.entries_by_folder[""] = [{"path": "new.jpg", "created_at": "2026-10-20T00:00:00Z"}]
        client = LocalPhotosClient(files)
        items = client.sweep_new_items(since="2020-01-01T00:00:00Z")
        self.assertEqual([item.filename for item in items], ["new.jpg"])
        self.assertEqual(files.sweep_calls, [("", "2020-01-01T00:00:00Z")])

    def test_without_since_returns_everything(self):
        files = FakeFilesProvider()
        files.entries_by_folder[""] = [
            {"path": "a.jpg", "created_at": "2026-10-20T00:00:00Z"},
            {"path": "b.jpg", "created_at": "2026-10-19T00:00:00Z"},
        ]
        client = LocalPhotosClient(files)
        items = client.sweep_new_items()
        self.assertEqual(len(items), 2)
        self.assertEqual(files.sweep_calls, [("", None)])


class TestFindDuplicateGroups(unittest.TestCase):
    def test_groups_by_hash(self):
        files = FakeFilesProvider()
        files.groups_by_folder[""] = {"abc123": ["a.jpg", "b.jpg"]}
        client = LocalPhotosClient(files)
        groups = client.find_duplicate_groups()
        self.assertEqual(len(groups), 1)
        group = next(iter(groups.values()))
        self.assertEqual(sorted(item.filename for item in group), ["a.jpg", "b.jpg"])
        self.assertEqual(files.dedup_calls, [""])

    def test_no_duplicates_returns_empty_dict(self):
        files = FakeFilesProvider()
        files.groups_by_folder[""] = {}
        client = LocalPhotosClient(files)
        self.assertEqual(client.find_duplicate_groups(), {})

    def test_non_media_paths_filtered_and_singleton_groups_dropped(self):
        files = FakeFilesProvider()
        files.groups_by_folder[""] = {"abc123": ["a.jpg", "notes.txt"]}
        client = LocalPhotosClient(files)
        self.assertEqual(client.find_duplicate_groups(), {})

    def test_album_scopes_to_subfolder(self):
        files = FakeFilesProvider()
        files.groups_by_folder["album1"] = {"abc123": ["album1/a.jpg", "album1/b.jpg"]}
        client = LocalPhotosClient(files)
        groups = client.find_duplicate_groups(album_id="album1")
        self.assertEqual(len(groups), 1)
        self.assertEqual(files.dedup_calls, ["album1"])


class TestBuildClientForInstance(unittest.TestCase):
    def test_builds_a_client(self):
        files = FakeFilesProvider()
        client = build_client_for_instance({}, files)
        self.assertIsInstance(client, LocalPhotosClient)
        self.assertEqual(client.folder, "")

    def test_passes_through_folder(self):
        files = FakeFilesProvider()
        client = build_client_for_instance({"folder": "shutterfly"}, files)
        self.assertEqual(client.folder, "shutterfly")

    def test_passes_through_base_path_hint(self):
        files = FakeFilesProvider()
        client = build_client_for_instance({}, files, base_path="C:/clients/example/data/shutterfly")
        self.assertEqual(str(client.base_path), "C:\\clients\\example\\data\\shutterfly" if os.name == "nt" else "C:/clients/example/data/shutterfly")

    def test_base_path_defaults_to_none(self):
        files = FakeFilesProvider()
        client = build_client_for_instance({}, files)
        self.assertIsNone(client.base_path)


if __name__ == "__main__":
    unittest.main()
