"""Offline tests for dynalist_client.py — mocks requests, never touches the
real Dynalist API. Ported alongside dynalist_client.py from EXAMPLE's
Tasks/test_dynalist_client.py — same client, same tests, no EXAMPLE-specific
content in either."""

import unittest
from unittest.mock import MagicMock, patch

import requests

from dynalist_client import DynalistClient, DynalistError


def _fake_response(json_data, status=200):
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = json_data
    resp.raise_for_status = MagicMock()
    return resp


class TestDynalistClient(unittest.TestCase):
    def setUp(self):
        self.client = DynalistClient(token="test-token")
        self._sleep_patcher = patch("dynalist_client.time.sleep")
        self.mock_sleep = self._sleep_patcher.start()
        self.addCleanup(self._sleep_patcher.stop)

    def test_missing_token_raises(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(DynalistError) as ctx:
                DynalistClient(token=None)
            self.assertEqual(ctx.exception.code, "InvalidToken")

    def test_token_from_env_var(self):
        with patch.dict("os.environ", {"DYNALIST_TOKEN": "env-token"}, clear=True):
            c = DynalistClient()
            self.assertEqual(c.token, "env-token")

    def test_post_raises_on_non_ok_code(self):
        self.client._session.post = MagicMock(
            return_value=_fake_response({"_code": "InvalidToken", "_msg": "bad token"})
        )
        with self.assertRaises(DynalistError) as ctx:
            self.client.list_files()
        self.assertEqual(ctx.exception.code, "InvalidToken")
        self.assertEqual(ctx.exception.endpoint, "/file/list")

    def test_post_accepts_real_api_ok_code(self):
        self.client._session.post = MagicMock(
            return_value=_fake_response(
                {"_code": "Ok", "_msg": "", "root_file_id": "root", "files": []}
            )
        )
        result = self.client.list_files()
        self.assertEqual(result["files"], [])

    def test_post_retries_with_backoff_on_too_many_requests(self):
        self.client._session.post = MagicMock(
            side_effect=[
                _fake_response({"_code": "TooManyRequests", "_msg": ""}),
                _fake_response({"_code": "TooManyRequests", "_msg": ""}),
                _fake_response({"_code": "Ok", "_msg": "", "root_file_id": "root", "files": []}),
            ]
        )
        result = self.client.list_files()
        self.assertEqual(result["files"], [])
        self.assertEqual(self.client._session.post.call_count, 3)
        # backoff delays grow, not a flat repeat
        self.assertEqual([c.args[0] for c in self.mock_sleep.call_args_list], [5, 15])

    def test_post_gives_up_after_exhausting_retry_delays(self):
        self.client._session.post = MagicMock(
            return_value=_fake_response({"_code": "TooManyRequests", "_msg": "rate limited"})
        )
        with self.assertRaises(DynalistError) as ctx:
            self.client.list_files()
        self.assertEqual(ctx.exception.code, "TooManyRequests")
        # 1 initial attempt + all 4 backoff retries = 5 calls total
        self.assertEqual(self.client._session.post.call_count, 5)

    def test_post_retries_on_connection_error(self):
        self.client._session.post = MagicMock(
            side_effect=[
                requests.exceptions.ConnectionError("DNS blip"),
                _fake_response({"_code": "Ok", "_msg": "", "root_file_id": "root", "files": []}),
            ]
        )
        result = self.client.list_files()
        self.assertEqual(result["files"], [])
        self.assertEqual(self.client._session.post.call_count, 2)

    def test_post_gives_up_after_exhausting_retries_on_connection_error(self):
        self.client._session.post = MagicMock(
            side_effect=requests.exceptions.ConnectionError("DNS blip")
        )
        with self.assertRaises(DynalistError) as ctx:
            self.client.list_files()
        self.assertEqual(ctx.exception.code, "ConnectionError")
        self.assertEqual(self.client._session.post.call_count, 5)

    def test_list_files_and_find_by_title(self):
        self.client._session.post = MagicMock(
            return_value=_fake_response(
                {
                    "_code": "OK",
                    "_msg": "",
                    "root_file_id": "root",
                    "files": [
                        {"id": "doc1", "title": "TODO", "type": "document", "permission": 2},
                        {"id": "doc2", "title": "Random notes", "type": "document", "permission": 2},
                        {"id": "folder1", "title": "A Folder", "type": "folder", "permission": 2, "children": []},
                    ],
                }
            )
        )
        self.assertEqual(self.client.find_file_id_by_title("TODO"), "doc1")
        self.assertIsNone(self.client.find_file_id_by_title("Nonexistent"))
        # A folder sharing a document's title never matches (type must be document)
        self.assertIsNone(self.client.find_file_id_by_title("A Folder"))

    def test_read_doc_and_index_nodes(self):
        self.client._session.post = MagicMock(
            return_value=_fake_response(
                {
                    "_code": "OK",
                    "_msg": "",
                    "file_id": "doc1",
                    "title": "TODO",
                    "version": 3,
                    "nodes": [
                        {"id": "root", "content": "Root", "children": ["a", "b"]},
                        {"id": "a", "content": "Withdrawals", "children": ["c"]},
                        {
                            "id": "c",
                            "content": "Erma Seekings 1874",
                            "checkbox": True,
                            "checked": False,
                            "children": [],
                        },
                        {"id": "b", "content": "Send welcome emails", "children": []},
                    ],
                }
            )
        )
        doc = self.client.read_doc("doc1")
        by_id = self.client.index_nodes(doc["nodes"])
        self.assertEqual(by_id["a"].content, "Withdrawals")
        self.assertEqual(self.client.child_contents(by_id, "a"), ["Erma Seekings 1874"])
        found = self.client.find_child_by_content(by_id, "root", "Withdrawals")
        self.assertEqual(found.id, "a")
        self.assertIsNone(self.client.find_child_by_content(by_id, "root", "Nope"))
        # substring (exact=False) dedup-style match
        partial = self.client.find_child_by_content(by_id, "a", "Erma", exact=False)
        self.assertEqual(partial.id, "c")

    def test_index_nodes_carries_created_and_modified_timestamps(self):
        by_id = self.client.index_nodes(
            [{"id": "a", "content": "X", "created": 1700000000000, "modified": 1700000005000}]
        )
        self.assertEqual(by_id["a"].created, 1700000000000)
        self.assertEqual(by_id["a"].modified, 1700000005000)

    def test_index_nodes_defaults_missing_timestamps_to_zero(self):
        by_id = self.client.index_nodes([{"id": "a", "content": "X"}])
        self.assertEqual(by_id["a"].created, 0)
        self.assertEqual(by_id["a"].modified, 0)

    def test_find_child_by_content_tolerates_a_bucket_count_suffix(self):
        """update_bucket_counts() stamps top-level buckets like "Doing (3)" -
        every caller still looks a bucket up by its bare title, so an exact
        match must see through that suffix."""
        by_id = self.client.index_nodes(
            [
                {"id": "root", "content": "Root", "children": ["a"]},
                {"id": "a", "content": "Doing (3)", "children": []},
            ]
        )
        found = self.client.find_child_by_content(by_id, "root", "Doing")
        self.assertEqual(found.id, "a")

    def test_insert_node_returns_new_id(self):
        self.client._session.post = MagicMock(
            return_value=_fake_response(
                {"_code": "OK", "_msg": "", "results": [True], "new_node_ids": ["new1"]}
            )
        )
        new_id = self.client.insert_node("doc1", "parent1", "New task", note="a note")
        self.assertEqual(new_id, "new1")
        # confirm the payload shape sent matches the documented insert format
        sent = self.client._session.post.call_args.kwargs["json"]
        change = sent["changes"][0]
        self.assertEqual(change["action"], "insert")
        self.assertEqual(change["parent_id"], "parent1")
        self.assertEqual(change["content"], "New task")
        self.assertTrue(change["checkbox"])  # default True for a task node

    def test_move_node_sends_move_action(self):
        self.client._session.post = MagicMock(
            return_value=_fake_response({"_code": "OK", "_msg": "", "results": [True]})
        )
        self.client.move_node("doc1", "node1", "newparent", index=2)
        sent = self.client._session.post.call_args.kwargs["json"]
        change = sent["changes"][0]
        self.assertEqual(change["action"], "move")
        self.assertEqual(change["node_id"], "node1")
        self.assertEqual(change["parent_id"], "newparent")
        self.assertEqual(change["index"], 2)

    def test_delete_node_sends_delete_action(self):
        self.client._session.post = MagicMock(
            return_value=_fake_response({"_code": "OK", "_msg": "", "results": [True]})
        )
        self.client.delete_node("doc1", "node1")
        sent = self.client._session.post.call_args.kwargs["json"]
        change = sent["changes"][0]
        self.assertEqual(change["action"], "delete")
        self.assertEqual(change["node_id"], "node1")

    def test_insert_node_raises_if_no_new_id_returned(self):
        self.client._session.post = MagicMock(
            return_value=_fake_response({"_code": "OK", "_msg": "", "results": [False], "new_node_ids": []})
        )
        with self.assertRaises(DynalistError):
            self.client.insert_node("doc1", "parent1", "New task")


if __name__ == "__main__":
    unittest.main()
