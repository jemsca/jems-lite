"""Thin wrapper around the Dynalist API v1 (https://apidocs.dynalist.io/)."""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional

import requests

BASE_URL = "https://dynalist.io/api/v1"

# Marker characters this repo's other docs use for checklist state (TODO.md's
# own convention: [ ] todo, [~] in progress, [x] done, [HELD], [?] open question).
# Not used by this module directly, but documented here since sync_to_dynalist.py
# imports MARKER_OPEN/MARKER_DONE-style constants from here for a single shared
# source of truth about what "open" means when deciding what to sync.
OPEN_MARKERS = {" ", "~", "?"}
DONE_MARKERS = {"x", "X"}
HELD_MARKER = "HELD"


class DynalistError(Exception):
    """Raised for any non-OK response from the Dynalist API.

    Carries the API's own `_code`/`_msg` so a caller can distinguish e.g.
    InvalidToken (a real setup problem) from LockFail (transient, worth a retry)
    without re-parsing the exception message.
    """

    def __init__(self, code: str, msg: str, endpoint: str):
        self.code = code
        self.msg = msg
        self.endpoint = endpoint
        super().__init__(f"Dynalist API error at {endpoint}: {code} — {msg}")


@dataclass
class DynalistNode:
    """One item (node) from a doc/read response.

    Dynalist's own response is a flat list of these per document, with each
    node's `children` field holding *ids*, not nested objects — resolving that
    into a tree is the caller's job (see DynalistClient.index_nodes below),
    matching the API's own actual shape rather than pretending it's nested.
    """

    id: str
    content: str
    note: str = ""
    checked: bool = False
    checkbox: bool = False
    color: int = 0
    heading: int = 0
    children: List[str] = field(default_factory=list)
    created: int = 0
    modified: int = 0

    @classmethod
    def from_api(cls, raw: Dict[str, Any]) -> "DynalistNode":
        return cls(
            id=raw["id"],
            content=raw.get("content", ""),
            note=raw.get("note", ""),
            checked=bool(raw.get("checked", False)),
            checkbox=bool(raw.get("checkbox", False)),
            color=int(raw.get("color", 0)),
            heading=int(raw.get("heading", 0)),
            children=list(raw.get("children", [])),
            created=int(raw.get("created", 0)),
            modified=int(raw.get("modified", 0)),
        )


class DynalistClient:
    supports_non_checkbox_children = True

    def __init__(self, token: Optional[str] = None, session: Optional[requests.Session] = None):
        self.token = token or os.environ.get("DYNALIST_TOKEN")
        if not self.token:
            raise DynalistError(
                "InvalidToken",
                "No Dynalist API token found — set DYNALIST_TOKEN "
                "(get one from https://dynalist.io/developer).",
                "client-init",
            )
        self._session = session or requests.Session()

    # -- low-level -----------------------------------------------------

    _RATE_LIMIT_RETRY_DELAYS = (5, 15, 30, 60)

    def _post(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        payload = {"token": self.token, **payload}
        for attempt, delay in enumerate((0,) + self._RATE_LIMIT_RETRY_DELAYS):
            if delay:
                time.sleep(delay)
            try:
                resp = self._session.post(f"{BASE_URL}{path}", json=payload, timeout=30)
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                if attempt < len(self._RATE_LIMIT_RETRY_DELAYS):
                    continue
                raise DynalistError("ConnectionError", str(e), path) from e
            resp.raise_for_status()
            data = resp.json()
            code = data.get("_code")
            if (code or "").upper() == "OK":
                return data
            if code == "TooManyRequests" and attempt < len(self._RATE_LIMIT_RETRY_DELAYS):
                continue
            raise DynalistError(code, data.get("_msg", ""), path)

    # -- file-level API --------------------------------------------------

    def list_files(self) -> Dict[str, Any]:
        """GET all documents/folders. Returns the raw response
        (`root_file_id`, `files`) — small enough not to wrap further."""
        return self._post("/file/list", {})

    def find_file_id_by_title(self, title: str) -> Optional[str]:
        """Convenience: the file/list response has no search-by-title endpoint
        of its own, so this does the obvious linear scan. Exact match, case
        sensitive (Dynalist document titles are user-typed free text; silently
        matching the wrong document by a case-insensitive/fuzzy guess is worse
        than requiring an exact title once)."""
        data = self.list_files()
        for f in data.get("files", []):
            if f.get("type") == "document" and f.get("title") == title:
                return f["id"]
        return None

    # -- document-level API ----------------------------------------------

    def read_doc(self, file_id: str) -> Dict[str, Any]:
        """Full content of one document: {title, version, nodes: [...]}."""
        return self._post("/doc/read", {"file_id": file_id})

    def check_for_updates(self, file_ids: Iterable[str]) -> Dict[str, int]:
        """{file_id: version} for each given id still accessible/existing."""
        return self._post("/doc/check_for_updates", {"file_ids": list(file_ids)}).get(
            "versions", {}
        )

    def edit_doc(self, file_id: str, changes: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Apply a batch of node-level changes (insert/edit/move/delete).
        Returns {results: [bool, ...], new_node_ids: [...]} in the same order
        as `changes` — caller matches them back up positionally, same as the
        API's own documented contract."""
        return self._post("/doc/edit", {"file_id": file_id, "changes": changes})

    def insert_node(
        self,
        file_id: str,
        parent_id: str,
        content: str,
        note: str = "",
        index: int = -1,
        checkbox: bool = True,
        checked: bool = False,
        color: int = 0,
    ) -> str:
        """Convenience for the single-insert case (this repo's actual use case
        so far is always "add one task node", never a batch of unrelated
        changes) — wraps edit_doc with a one-item changes list and unpacks the
        resulting new_node_ids[0]. Defaults checkbox=True since every intended
        use here (a task) wants one; pass checkbox=False for a plain bullet."""
        resp = self.edit_doc(
            file_id,
            [
                {
                    "action": "insert",
                    "parent_id": parent_id,
                    "index": index,
                    "content": content,
                    "note": note,
                    "checkbox": checkbox,
                    "checked": checked,
                    "color": color,
                }
            ],
        )
        new_ids = resp.get("new_node_ids", [])
        if not new_ids:
            raise DynalistError(
                "Invalid", f"insert of {content!r} reported no new_node_ids", "/doc/edit"
            )
        return new_ids[0]

    def move_node(
        self,
        file_id: str,
        node_id: str,
        new_parent_id: str,
        index: int = -1,
    ) -> None:
        """Reparent an existing node — its own subtree moves with it intact,
        only the parent pointer changes. Used by archive_done_dynalist_tasks.py
        (relocating a completed task into its Done bucket) and _reconcile_todoc.py
        (relocating a To Doc idea into Backlog)."""
        self.edit_doc(
            file_id,
            [{"action": "move", "node_id": node_id, "parent_id": new_parent_id, "index": index}],
        )

    def delete_node(self, file_id: str, node_id: str) -> None:
        """Permanently delete a node (and its subtree). No undo via this API -
        callers should be confident a node is safe to remove (e.g. it
        represents a closed-out conversation) before calling this, same
        caution as Graph's own delete_message()."""
        self.edit_doc(file_id, [{"action": "delete", "node_id": node_id}])

    def edit_node(
        self,
        file_id: str,
        node_id: str,
        content: Optional[str] = None,
        note: Optional[str] = None,
        checked: Optional[bool] = None,
        color: Optional[int] = None,
    ) -> None:
        """Convenience for the single-edit case, mirroring insert_node's
        shape. Only the fields actually passed get included in the change —
        Dynalist's edit action only touches fields present in the payload,
        so omitting one leaves it as-is rather than clearing it."""
        change: Dict[str, Any] = {"action": "edit", "node_id": node_id}
        if content is not None:
            change["content"] = content
        if note is not None:
            change["note"] = note
        if checked is not None:
            change["checked"] = checked
        if color is not None:
            change["color"] = color
        self.edit_doc(file_id, [change])

    # -- tree helpers ------------------------------------------------------

    @staticmethod
    def walk_descendants(by_id: Dict[str, "DynalistNode"], root_id: str) -> List["DynalistNode"]:
        """Every node under root_id (not including root_id itself), depth-
        first. Needed because a task's "awaiting reply" tag could live on a
        top-level bucket item or on one of its nested sub-checklist items
        (both shapes already exist in this repo's own Dynalist document —
        see the Withdrawals bucket's per-member sub-steps) — callers that
        need to find a tag anywhere under a bucket shouldn't have to assume
        which depth it's at."""
        result: List[DynalistNode] = []
        stack = list(by_id[root_id].children) if root_id in by_id else []
        while stack:
            node_id = stack.pop()
            node = by_id.get(node_id)
            if node is None:
                continue
            result.append(node)
            stack.extend(node.children)
        return result

    @staticmethod
    def index_nodes(nodes_raw: List[Dict[str, Any]]) -> Dict[str, DynalistNode]:
        """doc/read's `nodes` is a flat list; this is just id -> DynalistNode,
        letting a caller walk `children` ids through the same dict rather than
        re-scanning the flat list for every lookup."""
        return {n["id"]: DynalistNode.from_api(n) for n in nodes_raw}

    _TRAILING_COUNT_RE = re.compile(r"\s*\(\d+\)\s*$")

    @staticmethod
    def find_child_by_content(
        by_id: Dict[str, DynalistNode], parent_id: str, content: str, exact: bool = True
    ) -> Optional[DynalistNode]:
        """Find a direct child of parent_id whose content matches. Used both
        to find an existing structural node (e.g. a season-heading bullet) and,
        with exact=False, for the caller's own substring-based dedup check.

        An exact match also tolerates a trailing " (N)" count suffix on the
        CHILD's own content (e.g. "Doing (3)") - sync_inbox_triage.py's
        update_bucket_counts() stamps every top-level bucket with a live
        incomplete-task count, and every caller here still looks a bucket up
        by its bare title ("Doing", "Inbox", ...), never the counted form."""
        parent = by_id.get(parent_id)
        if parent is None:
            return None
        for child_id in parent.children:
            child = by_id.get(child_id)
            if child is None:
                continue
            if exact and (
                child.content == content
                or DynalistClient._TRAILING_COUNT_RE.sub("", child.content).strip() == content
            ):
                return child
            if not exact and content in child.content:
                return child
        return None

    @staticmethod
    def child_contents(by_id: Dict[str, DynalistNode], parent_id: str) -> List[str]:
        """Every direct child's content string under parent_id — the set a
        caller diffs a candidate task's content against before inserting."""
        parent = by_id.get(parent_id)
        if parent is None:
            return []
        return [by_id[c].content for c in parent.children if c in by_id]
