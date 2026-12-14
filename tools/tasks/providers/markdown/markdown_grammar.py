"""Markdown task grammar, independent of file storage and transport."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

_EMOJI_COLOR = {
    "\U0001F534": 1,
    "\U0001F7E0": 2,
    "\U0001F7E1": 3,
    "\U0001F7E2": 4,
    "\U0001F535": 5,
}  # red/orange/yellow/green/blue
_COLOR_EMOJI = {v: k + " " for k, v in _EMOJI_COLOR.items()}

_H2_RE = re.compile(r"^## (.+?)\s*$")
# A bucket count the sweep stamps onto a heading ("## Inbox (3)"). Ids and
# lookups use the heading without it, so a count change never changes an id.
_COUNT_SUFFIX_RE = re.compile(r"\s*\(\d+\)\s*$")
_H3_RE = re.compile(r"(?m)^### (.+?)\s*$")
_LIST_LINE_RE = re.compile(r"^( *)- (?:\[([ xX])\] )?(.*)$")

LIVE_ITEMS_SECTION = "Live items"
INDENT_STEP = 4
CONTINUATION_INDENT_STEP = 2
_PATH_SEP = "."


def _color_from_text(text: str) -> int:
    for emoji, code in _EMOJI_COLOR.items():
        if emoji in text:
            return code
    return 0


def _strip_color_emoji(text: str) -> str:
    """Removes a LEADING color emoji (the only position _render_item_lines ever puts one) from `text`, if present."""
    for emoji in _EMOJI_COLOR:
        if text.startswith(emoji):
            return text[len(emoji):].strip()
    return text


def section_base_title(title: str) -> str:
    """A section heading without its bucket-count suffix: "Inbox (3)" ->
    "Inbox". Section and item ids are built from this, so stamping or
    changing a count does not change any id."""
    return _COUNT_SUFFIX_RE.sub("", title).strip()


def path_to_str(path: List[int]) -> str:
    return _PATH_SEP.join(str(p) for p in path)


@dataclass
class Node:
    """Same shape as providers/dynalist/dynalist_client.py's DynalistNode -
    not imported from there on purpose, so the two providers stay
    independent (see colors.py's own docstring for the same reasoning)."""

    id: str
    content: str
    note: str = ""
    checked: bool = False
    checkbox: bool = False
    color: int = 0
    heading: int = 0
    children: List[str] = field(default_factory=list)


# -- line-level helpers -----------------------------------------------------

def _line_info(line: str) -> Optional[Tuple[int, bool, bool, str]]:
    """(indent, has_checkbox, checked, text) for a list-item line, else
    None (blank line, prose, a heading, ...)."""
    m = _LIST_LINE_RE.match(line.rstrip("\n"))
    if not m:
        return None
    indent = len(m.group(1))
    has_checkbox = m.group(2) is not None
    checked = (m.group(2) or "").lower() == "x"
    return indent, has_checkbox, checked, m.group(3).strip()


def _subtree_end(lines: List[str], i: int, indent: int, end: int) -> int:
    """First line index >= i+1, < end, that is itself a bullet at indent
    <= `indent` (i.e. a sibling or shallower) - or `end` if none. Blank/
    prose lines in between are treated as still part of the subtree."""
    j = i + 1
    while j < end:
        info = _line_info(lines[j])
        if info is not None and info[0] <= indent:
            break
        j += 1
    return j


def _content_end(lines: List[str], start: int, end: int) -> int:
    """`end` with any trailing blank lines dropped (never before start+1).
    An item's parsed range (`_subtree_end`) runs up to the next sibling or
    heading, so it includes the blank line that separates the list from the
    next section; that blank belongs to the layout around the item, not to
    the item."""
    j = end
    while j > start + 1 and not lines[j - 1].strip():
        j -= 1
    return j


def _is_loose_list(lines: List[str], items: List[dict]) -> bool:
    """True when a list's items are separated by blank lines, judged from the
    first two items (a one-item list counts as tight)."""
    if len(items) < 2:
        return False
    first = items[0]
    return _content_end(lines, first["line"], first["end"]) < first["end"]


def _splice_into_list(lines: List[str], items: List[dict], index: int, new_lines: List[str]) -> Tuple[List[str], int]:
    """Inserts `new_lines` (an item block with no trailing blank lines) first
    (`index == 0`) or last in a non-empty list, keeping the list's own
    spacing: a blank line between items only when the list already has one,
    and the blank line before the next section left where it is. Returns the
    new lines and the new item's index."""
    loose = _is_loose_list(lines, items)
    if index == 0:
        anchor = items[0]["line"]
        block = list(new_lines) + (["\n"] if loose else [])
        return lines[:anchor] + block + lines[anchor:], 0
    last = items[-1]
    anchor = _content_end(lines, last["line"], last["end"])
    block = (["\n"] if loose else []) + list(new_lines)
    return lines[:anchor] + block + lines[anchor:], len(items)


def _scan_continuation(lines: List[str], start: int, end: int, indent: int) -> Tuple[List[str], int]:
    """Plain (non-bullet) lines at indent+2, immediately following a task's own bullet line - its note, one paragraph per line."""
    cont_indent = indent + CONTINUATION_INDENT_STEP
    paragraphs: List[str] = []
    i = start
    while i < end:
        raw = lines[i].rstrip("\n")
        if not raw.strip():
            break
        content_only = raw.lstrip(" ")
        line_indent = len(raw) - len(content_only)
        if line_indent != cont_indent:
            break
        paragraphs.append(content_only.rstrip())
        i += 1
    return paragraphs, i


def _parse_items_at_level(lines: List[str], start: int, end: int, indent: int) -> List[dict]:
    """Every bullet line at exactly `indent` within [start, end), each with
    its own note_lines (plain continuation lines at indent+2 - see
    _scan_continuation) and children (nested bullets at indent+4, parsed
    recursively). Non-checkbox bullets remain nodes with checkbox=False;
    this preserves grouping items that contain checkboxed descendants."""
    items: List[dict] = []
    i = start
    while i < end:
        info = _line_info(lines[i])
        if info is None or info[0] != indent:
            i += 1
            continue
        _, has_checkbox, checked, text = info
        subtree_end = _subtree_end(lines, i, indent, end)

        note_lines, cont_end = _scan_continuation(lines, i + 1, subtree_end, indent)

        children: List[dict] = []
        children.extend(_parse_items_at_level(lines, cont_end, subtree_end, indent + INDENT_STEP))

        items.append({
            "line": i, "end": subtree_end, "cont_end": cont_end, "indent": indent,
            "has_checkbox": has_checkbox, "checked": checked, "text": text,
            "note_lines": note_lines, "children": children,
        })
        i = subtree_end
    return items


def _flatten_items(
    items: List[dict], section_title: str, path_prefix: List[int], nodes_out: List[Dict[str, Any]]
) -> List[str]:
    """Converts the dict-tree from _parse_items_at_level into flat Node
    dicts (appended to nodes_out), returning the ids of `items` themselves
    (for their parent's own `children` list - top-level items' "parent" is
    the section node, handled by the caller). `path_prefix` is this level's
    own path so far (e.g. [0] when flattening item 0's own children)."""
    ids = []
    for i, item in enumerate(items):
        own_path = path_prefix + [i]
        item_id = f"item::{section_title}::{path_to_str(own_path)}"
        child_ids = _flatten_items(item["children"], section_title, own_path, nodes_out)
        nodes_out.append({
            "id": item_id, "content": item["text"],
            "note": "\n\n".join(item["note_lines"]),
            "checked": item["checked"], "checkbox": item["has_checkbox"],
            "color": _color_from_text(item["text"]), "heading": 0,
            "children": child_ids,
        })
        ids.append(item_id)
    return ids


class MarkdownTaskGrammar:
    """Task grammar over one Markdown document's text."""

    def __init__(self, text: str):
        self.text = text

    # -- reading -----------------------------------------------------------

    def read_doc(self) -> Dict[str, Any]:
        lines = self.text.splitlines(keepends=True)

        h2_at: List[Tuple[int, str]] = []
        for i, line in enumerate(lines):
            m = _H2_RE.match(line.rstrip("\n"))
            if m:
                h2_at.append((i, m.group(1).strip()))

        nodes: List[Dict[str, Any]] = []
        root_children: List[str] = []

        for idx, (heading_line, heading) in enumerate(h2_at):
            body_start = heading_line + 1
            body_end = h2_at[idx + 1][0] if idx + 1 < len(h2_at) else len(lines)
            title = section_base_title(heading)
            section_id = f"section::{title}"
            root_children.append(section_id)

            if title == LIVE_ITEMS_SECTION:
                item_ids = self._parse_live_items(lines, body_start, body_end, title, nodes)
            else:
                items = _parse_items_at_level(lines, body_start, body_end, indent=0)
                item_ids = _flatten_items(items, title, [], nodes)

            nodes.append({
                "id": section_id, "content": heading, "note": "", "checked": False,
                "checkbox": False, "color": 0, "heading": 2, "children": item_ids,
            })

        root = {
            "id": "root", "content": "root", "note": "", "checked": False,
            "checkbox": False, "color": 0, "heading": 0, "children": root_children,
        }
        return {"nodes": [root] + nodes}

    @staticmethod
    def _parse_live_items(
        lines: List[str], start: int, end: int, title: str, nodes_out: List[Dict[str, Any]]
    ) -> List[str]:
        body = "".join(lines[start:end])
        h3_matches = list(_H3_RE.finditer(body))
        ids: List[str] = []
        for j, hm in enumerate(h3_matches):
            item_title = hm.group(1).strip()
            item_body_start = hm.end()
            item_body_end = h3_matches[j + 1].start() if j + 1 < len(h3_matches) else len(body)
            item_id = f"item::{title}::{j}"
            ids.append(item_id)
            nodes_out.append({
                "id": item_id, "content": item_title,
                "note": body[item_body_start:item_body_end].strip(),
                "checked": False, "checkbox": False,
                "color": _color_from_text(item_title), "heading": 3, "children": [],
            })
        return ids

    @staticmethod
    def index_nodes(nodes_raw: List[Dict[str, Any]]) -> Dict[str, Node]:
        return {n["id"]: Node(**n) for n in nodes_raw}

    @staticmethod
    def find_child_by_content(
        by_id: Dict[str, Node], parent_id: str, content: str, exact: bool = True
    ) -> Optional[Node]:
        parent = by_id.get(parent_id)
        if parent is None:
            return None
        for child_id in parent.children:
            child = by_id.get(child_id)
            if child is None:
                continue
            # An exact match tolerates a bucket-count suffix on the child
            # ("Doing (3)"), as DynalistClient does: callers look a bucket
            # up by its bare title.
            if exact and (child.content == content or section_base_title(child.content) == content):
                return child
            if not exact and content in child.content:
                return child
        return None

    @staticmethod
    def walk_descendants(by_id: Dict[str, Node], root_id: str) -> List[Node]:
        """Every node under root_id (not including root_id itself), depth-
        first - same contract as DynalistClient's own version, operating
        purely on the in-memory tree (no file I/O), so it works identically
        regardless of provider."""
        result: List[Node] = []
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
    def child_contents(by_id: Dict[str, Node], parent_id: str) -> List[str]:
        parent = by_id.get(parent_id)
        if parent is None:
            return []
        return [by_id[c].content for c in parent.children if c in by_id]

    # -- locating a target for a write --------------------------------------

    @staticmethod
    def _section_body(lines: List[str], title: str) -> Tuple[int, int, int]:
        """(heading_line, body_start, body_end) for a `## <title>` section,
        matched without any bucket-count suffix on either side."""
        base = section_base_title(title)
        for i, line in enumerate(lines):
            m = _H2_RE.match(line.rstrip("\n"))
            if m and section_base_title(m.group(1)) == base:
                body_start = i + 1
                body_end = len(lines)
                for j in range(body_start, len(lines)):
                    if _H2_RE.match(lines[j].rstrip("\n")):
                        body_end = j
                        break
                return i, body_start, body_end
        raise ValueError(f"section {title!r} not found")

    @staticmethod
    def _locate_item(lines: List[str], body_start: int, body_end: int, path: List[int]) -> dict:
        """Walks `path` (child-index sequence, e.g. [0, 1] = first item's
        second subtask) down from a section body, returning that item's own
        dict (line/end/indent/...) as parsed fresh from the CURRENT file
        text (never a cached/stale tree)."""
        items = _parse_items_at_level(lines, body_start, body_end, indent=0)
        item = None
        for depth, i in enumerate(path):
            if i >= len(items):
                raise ValueError(f"no item at path {path!r} (ran out at depth {depth})")
            item = items[i]
            items = item["children"]
        if item is None:
            raise ValueError("empty path")
        return item

    @staticmethod
    def _parse_item_id(item_id: str) -> Tuple[str, List[int]]:
        if not item_id.startswith("item::"):
            raise ValueError(f"not an item id: {item_id!r}")
        _, title, path_str = item_id.split("::", 2)
        title = section_base_title(title)
        path = [int(p) for p in path_str.split(_PATH_SEP)] if path_str else []
        return title, path

    # -- writing -------------------------------------------------------------

    def insert_node(
        self,
        parent_id: str,
        content: str,
        note: str = "",
        index: int = -1,
        checkbox: bool = True,
        checked: bool = False,
        color: int = 0,
    ) -> str:
        lines = self.text.splitlines(keepends=True)

        if parent_id.startswith("section::"):
            title = section_base_title(parent_id[len("section::"):])
            _, body_start, body_end = self._section_body(lines, title)
            target_indent = 0
            target_start, target_end = body_start, body_end
            existing_items = _parse_items_at_level(lines, body_start, body_end, indent=0)
            empty_section_prose_ok = True
        elif parent_id.startswith("item::"):
            title, item_path = self._parse_item_id(parent_id)
            _, body_start, body_end = self._section_body(lines, title)
            parent_item = self._locate_item(lines, body_start, body_end, item_path)
            target_indent = parent_item["indent"] + INDENT_STEP
            target_start, target_end = parent_item["cont_end"], parent_item["end"]
            existing_items = parent_item["children"]
            empty_section_prose_ok = False
        else:
            raise ValueError(
                f"markdown grammar can only insert under a 'section::' "
                f"or an existing 'item::' id, got parent_id={parent_id!r}"
            )

        new_lines = self._render_item_lines(target_indent, checkbox, checked, color, content, note)

        if existing_items:
            new_body, new_idx = _splice_into_list(lines, existing_items, index, new_lines)
        elif empty_section_prose_ok:
            new_body = self._splice_into_empty_section(lines, target_start, target_end, new_lines)
            new_idx = 0
        else:
            new_body = lines[:target_start] + new_lines + lines[target_start:]
            new_idx = 0

        self.text = "".join(new_body)

        if parent_id.startswith("section::"):
            return f"item::{title}::{new_idx}"
        return f"item::{title}::{path_to_str(item_path + [new_idx])}"

    @staticmethod
    def _render_item_lines(
        indent: int, checkbox: bool, checked: bool, color: int, content: str, note: str
    ) -> List[str]:
        """Title line, then (if `note` is non-empty) one plain continuation
        line per paragraph at indent+2 - no bullet, a trailing markdown
        hard break (two spaces) on every line that's followed by another
        (see module docstring's "Note rendering")."""
        checkbox_mark = f"[{'x' if checked else ' '}] " if checkbox else ""
        emoji = _COLOR_EMOJI.get(color, "")
        pad = " " * indent
        title = f"{pad}- {checkbox_mark}{emoji}{_strip_color_emoji(content.strip())}"

        # One source line per paragraph: a single line break inside a
        # paragraph also starts a new continuation line, so no line of the
        # note can fall back to column 0 and leave the list item.
        paragraphs = [p.strip() for p in note.splitlines() if p.strip()] if note else []
        if not paragraphs:
            return [title + "\n"]

        cont_pad = " " * (indent + CONTINUATION_INDENT_STEP)
        out = [title + "  \n"]
        for i, paragraph in enumerate(paragraphs):
            suffix = "\n" if i == len(paragraphs) - 1 else "  \n"
            out.append(f"{cont_pad}{paragraph}{suffix}")
        return out

    @staticmethod
    def _splice_into_empty_section(lines: List[str], body_start: int, body_end: int, new_lines: List[str]) -> List[str]:
        """A section with no items yet - either brand new or genuinely
        empty. Its own framing prose (if any) is kept, rebuilt with a
        blank-line separator before the new item, same spirit as the
        original add/list-only implementation."""
        prose = "".join(lines[body_start:body_end]).strip("\n")
        rebuilt = (f"\n{prose}\n\n" if prose else "\n") + "".join(new_lines) + "\n"
        return lines[:body_start] + [rebuilt] + lines[body_end:]

    def edit_node(
        self,
        node_id: str,
        content: Optional[str] = None,
        note: Optional[str] = None,
        checked: Optional[bool] = None,
        color: Optional[int] = None,
    ) -> None:
        if node_id.startswith("section::"):
            self._rename_section(node_id, content, note, checked, color)
            return
        title, item_path = self._parse_item_id(node_id)
        lines = self.text.splitlines(keepends=True)
        _, body_start, body_end = self._section_body(lines, title)
        item = self._locate_item(lines, body_start, body_end, item_path)

        new_checked = checked if checked is not None else item["checked"]
        new_content = content if content is not None else item["text"]
        new_color = color if color is not None else _color_from_text(item["text"])
        new_note = note if note is not None else "\n\n".join(item["note_lines"])

        # Rebuilds the title line AND its continuation lines together (not
        # just the note span) - the title line's own trailing hard break
        # depends on whether the note ends up non-empty, so it has to be
        # re-derived here too, not just the lines below it.
        new_lines = self._render_item_lines(
            item["indent"], item["has_checkbox"], new_checked, new_color, new_content, new_note
        )
        out = lines[: item["line"]] + new_lines + lines[item["cont_end"]:]
        self.text = "".join(out)

    def _rename_section(self, node_id: str, content, note, checked, color) -> None:
        """Rewrites a `## <heading>` line, for example to stamp a bucket
        count ("Inbox" -> "Inbox (3)"). Ids ignore the count, so items keep
        their ids; a new base title is a real rename and changes them."""
        if note is not None or checked is not None or color is not None:
            raise ValueError("a section heading has only a title; note, checked, and color cannot be set")
        if content is None:
            return
        new_heading = content.strip()
        if not new_heading or "\n" in new_heading:
            raise ValueError(f"invalid section heading {content!r}")
        lines = self.text.splitlines(keepends=True)
        heading_line, _, _ = self._section_body(lines, node_id[len("section::"):])
        ending = "\n" if lines[heading_line].endswith("\n") else ""
        lines[heading_line] = f"## {new_heading}{ending}"
        self.text = "".join(lines)

    def move_node(self, node_id: str, new_parent_id: str, index: int = -1) -> None:
        title, item_path = self._parse_item_id(node_id)
        lines = self.text.splitlines(keepends=True)
        _, body_start, body_end = self._section_body(lines, title)
        item = self._locate_item(lines, body_start, body_end, item_path)

        # The item's own lines, without the blank line(s) its parsed range
        # ends with: when it is the last item before the next heading, that
        # blank is the section separator, and moving it with the item left
        # the source section glued to the next heading and a stray blank
        # line in the target list.
        content_end = _content_end(lines, item["line"], item["end"])
        block = lines[item["line"]: content_end]
        trailing = lines[content_end: item["end"]]
        old_indent = item["indent"]

        if new_parent_id.startswith("section::"):
            new_title = section_base_title(new_parent_id[len("section::"):])
        elif new_parent_id.startswith("item::"):
            new_title, new_item_path = self._parse_item_id(new_parent_id)
        else:
            raise ValueError(f"unknown move target {new_parent_id!r}")

        # Remove the block first - re-locating the target below always
        # re-parses the CURRENT (post-removal) text, so a target elsewhere
        # in the same section sees correct, un-shifted line numbers.
        # Its trailing blank stays behind unless a blank line already sits
        # above the item (a loose list, or the first item under a heading),
        # where keeping both would leave two blank lines in a row.
        prev_blank = item["line"] > 0 and not lines[item["line"] - 1].strip()
        kept = [] if prev_blank else trailing
        remaining = lines[: item["line"]] + kept + lines[item["end"]:]

        if new_parent_id.startswith("section::"):
            _, nb_start, nb_end = self._section_body(remaining, new_title)
            target_indent = 0
            existing = _parse_items_at_level(remaining, nb_start, nb_end, indent=0)
            reindented = _reindent_block(block, target_indent - old_indent)
            if not existing:
                remaining = self._splice_into_empty_section(remaining, nb_start, nb_end, reindented)
            else:
                remaining, _ = _splice_into_list(remaining, existing, index, reindented)
        else:
            _, nb_start, nb_end = self._section_body(remaining, new_title)
            parent_item = self._locate_item(remaining, nb_start, nb_end, new_item_path)
            target_indent = parent_item["indent"] + INDENT_STEP
            existing = parent_item["children"]
            delta = target_indent - old_indent
            reindented = _reindent_block(block, delta)
            if existing:
                remaining, _ = _splice_into_list(remaining, existing, index, reindented)
            else:
                # A parent with a note but zero existing subtasks still has a
                # note span (`cont_end`) after its title line - the new child must
                # land after that span, not immediately after the title itself.
                # Otherwise the note gets displaced below the inserted child and is
                # no longer associated with the parent (a real markdown/parse bug,
                # not just a cosmetic reorder).
                anchor = parent_item["cont_end"]
                remaining = remaining[:anchor] + reindented + remaining[anchor:]

        self.text = "".join(remaining)

    def delete_node(self, node_id: str) -> None:
        title, item_path = self._parse_item_id(node_id)
        lines = self.text.splitlines(keepends=True)
        _, body_start, body_end = self._section_body(lines, title)
        item = self._locate_item(lines, body_start, body_end, item_path)
        remaining = lines[: item["line"]] + lines[item["end"]:]
        self.text = "".join(remaining)


def _reindent_block(block: List[str], delta: int) -> List[str]:
    """Re-indents every bullet AND every plain continuation/note line in a moved subtree by `delta`."""
    if delta == 0:
        return list(block)
    out = []
    for line in block:
        info = _line_info(line)
        stripped_nl = line.rstrip("\n")
        hard_break = stripped_nl.endswith("  ")
        suffix = "  \n" if hard_break else "\n"
        if info is not None:
            indent, has_checkbox, checked, text = info
            new_indent = max(0, indent + delta)
            checkbox_mark = f"[{'x' if checked else ' '}] " if has_checkbox else ""
            out.append(f"{' ' * new_indent}- {checkbox_mark}{text}{suffix}")
            continue
        if not stripped_nl.strip():
            out.append(line)
            continue
        content_only = stripped_nl.lstrip(" ")
        if hard_break:
            content_only = content_only.rstrip()
        cur_indent = len(stripped_nl) - len(stripped_nl.lstrip(" "))
        new_indent = max(0, cur_indent + delta)
        out.append(f"{' ' * new_indent}{content_only}{suffix}")
    return out
