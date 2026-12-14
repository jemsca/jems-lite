"""Markdown task provider: raw file access around the task-grammar module."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from markdown_grammar import MarkdownTaskGrammar, Node
from raw_file import RawFile


class MarkdownClient:
    """Provider adapter that persists text while grammar stays storage-agnostic."""

    supports_non_checkbox_children = False
    # edit_node renames a section heading, so the sweep can stamp bucket
    # counts ("## Inbox (3)"); ids ignore the count (markdown_grammar.py).
    supports_bucket_rename = True
    # Item ids are positions (item::<Section>::<i>), so a move shifts its
    # siblings' ids; engine.reconcile re-reads the board after each move.
    ids_shift_on_move = True
    # doc_ref is a file path. Without a files_instance, a relative path is
    # resolved against the clients root (cli.resolve_local_doc_ref), so one
    # jems.json works on every host.
    doc_ref_is_local_path = True

    def __init__(self, file_client=None):
        self.file_client = file_client

    def configure_file_client(self, file_client) -> None:
        self.file_client = file_client

    def _raw_file(self, file_path: str) -> RawFile:
        return RawFile(file_path, self.file_client)

    def _grammar(self, file_path: str) -> Tuple[RawFile, MarkdownTaskGrammar]:
        raw_file = self._raw_file(file_path)
        return raw_file, MarkdownTaskGrammar(raw_file.read())

    def read_doc(self, file_path: str) -> Dict[str, Any]:
        return MarkdownTaskGrammar(self._raw_file(file_path).read()).read_doc()

    @staticmethod
    def index_nodes(nodes_raw: List[Dict[str, Any]]) -> Dict[str, Node]:
        return MarkdownTaskGrammar.index_nodes(nodes_raw)

    @staticmethod
    def find_child_by_content(
        by_id: Dict[str, Node], parent_id: str, content: str, exact: bool = True
    ) -> Optional[Node]:
        return MarkdownTaskGrammar.find_child_by_content(by_id, parent_id, content, exact)

    @staticmethod
    def walk_descendants(by_id: Dict[str, Node], root_id: str) -> List[Node]:
        return MarkdownTaskGrammar.walk_descendants(by_id, root_id)

    @staticmethod
    def child_contents(by_id: Dict[str, Node], parent_id: str) -> List[str]:
        return MarkdownTaskGrammar.child_contents(by_id, parent_id)

    def insert_node(
        self,
        file_path: str,
        parent_id: str,
        content: str,
        note: str = "",
        index: int = -1,
        checkbox: bool = True,
        checked: bool = False,
        color: int = 0,
    ) -> str:
        raw_file, grammar = self._grammar(file_path)
        node_id = grammar.insert_node(
            parent_id,
            content,
            note=note,
            index=index,
            checkbox=checkbox,
            checked=checked,
            color=color,
        )
        raw_file.write(grammar.text)
        return node_id

    def edit_node(
        self,
        file_path: str,
        node_id: str,
        content: Optional[str] = None,
        note: Optional[str] = None,
        checked: Optional[bool] = None,
        color: Optional[int] = None,
    ) -> None:
        raw_file, grammar = self._grammar(file_path)
        grammar.edit_node(node_id, content=content, note=note, checked=checked, color=color)
        raw_file.write(grammar.text)

    def move_node(self, file_path: str, node_id: str, new_parent_id: str, index: int = -1) -> None:
        raw_file, grammar = self._grammar(file_path)
        grammar.move_node(node_id, new_parent_id, index=index)
        raw_file.write(grammar.text)

    def delete_node(self, file_path: str, node_id: str) -> None:
        raw_file, grammar = self._grammar(file_path)
        grammar.delete_node(node_id)
        raw_file.write(grammar.text)
