"""Provider-agnostic composition/parsing for a task's own fields - shared by cli.py and (indirectly, since they just receive already-composed content/note strings) both providers."""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

PRIORITY_EMOJI = {
    "highest": "\U0001F53A",  # 🔺
    "high": "⏫",         # ⏫
    "medium": "\U0001F53C",   # 🔼
    "low": "\U0001F53D",      # 🔽
    "lowest": "⏬",       # ⏬
}
_EMOJI_PRIORITY = {v: k for k, v in PRIORITY_EMOJI.items()}

_PRIORITY_RE = re.compile(
    "\\s*(" + "|".join(re.escape(e) for e in PRIORITY_EMOJI.values()) + ")"
)
_DUE_LINE_RE = re.compile(r"^\U0001F4C5\s*(\d{4}-\d{2}-\d{2})$")
_TASK_ID_RE = re.compile(r"^#(\d+)\s+(.*)$", re.DOTALL)


def validate_due(due: str) -> str:
    """Raises ValueError (via date.fromisoformat) for anything not a real
    YYYY-MM-DD date - cli.py's existing exception handling already turns
    that into a clean CLI error, not a traceback."""
    date.fromisoformat(due)
    return due


def compose_task_line(title: str, priority: Optional[str] = None) -> str:
    """title -> "title PRIORITY_EMOJI" (priority may be omitted). Raises
    ValueError for an unknown priority name - fail loud rather than
    silently drop a field the caller asked for."""
    line = title.strip()
    if priority:
        if priority not in PRIORITY_EMOJI:
            raise ValueError(f"unknown priority {priority!r} - known: {list(PRIORITY_EMOJI)}")
        line += f" {PRIORITY_EMOJI[priority]}"
    return line


def parse_task_line(text: str) -> Tuple[str, Optional[str]]:
    """Inverse of compose_task_line - (title, priority), priority None if
    absent."""
    title = text
    priority = None

    m = _PRIORITY_RE.search(title)
    if m:
        priority = _EMOJI_PRIORITY[m.group(1)]
        title = title[: m.start()] + title[m.end():]

    return title.strip(), priority


def compose_task_id(title: str, task_id: Optional[int] = None) -> str:
    """title -> "#N title" if task_id is given, else title unchanged."""
    title = title.strip()
    if task_id is None:
        return title
    return f"#{task_id} {title}"


def parse_task_id(text: str) -> Tuple[Optional[int], str]:
    """Inverse of compose_task_id - (task_id, rest_of_title). task_id is
    None if there's no leading "#N " prefix. This module doesn't try to
    disambiguate a title that happens to start with "#" for some other
    reason (a literal hashtag) - same as parse_task_line() not
    disambiguating real emoji text from priority markup."""
    m = _TASK_ID_RE.match(text.strip())
    if not m:
        return None, text.strip()
    return int(m.group(1)), m.group(2).strip()


def next_task_id(existing_ids) -> int:
    """The next id to assign, given every id already in use in one
    context (from parse_task_id() applied across a whole document,
    including its Done bucket - never reused once assigned, per this
    module's own docstring on why gaps are fine). Starts at 1 for a
    context with no ids yet."""
    ids = list(existing_ids)
    return max(ids) + 1 if ids else 1


def compose_note_with_due(due: Optional[str], note: str = "") -> str:
    """note, with a due-date-only paragraph prepended if `due` is given -
    the first paragraph in the note, ahead of anything in `note` itself.
    Falsy `due` ('' or None) leaves `note` untouched, so a caller clearing
    a due date (`--due ""`) doesn't need special-case handling."""
    note = note or ""
    if not due:
        return note
    due_line = f"\U0001F4C5 {validate_due(due)}"
    return f"{due_line}\n\n{note}" if note else due_line


def split_due_from_note(note: str) -> Tuple[Optional[str], str]:
    """Inverse of compose_note_with_due - (due, rest_of_note)."""
    note = note or ""
    first, _, rest = note.partition("\n\n")
    m = _DUE_LINE_RE.match(first.strip())
    if not m:
        return None, note
    return m.group(1), rest


_START_LINE_RE = re.compile(r"^\U0001F550\s*start:\s*(.+)$")
_END_LINE_RE = re.compile(r"^\U0001F3C1\s*end:\s*(.+)$")
_CUSTOM_FIELD_LINE_RE = re.compile(r"^\U0001F3F7\s*([^:]+):\s*(.*)$")
_ATTACHMENT_LINE_RE = re.compile(r"^\U0001F4CE\s*(.+)$")


def compose_note_with_fields(
    note: str = "", *, due: Optional[str] = None, start: Optional[str] = None,
    end: Optional[str] = None, custom_fields: Optional[Dict[str, Any]] = None,
    attachments: Optional[List[str]] = None,
) -> str:
    """Generalizes compose_note_with_due() to the full set of structured
    header fields - due (existing marker), start/end (ISO datetime),
    custom_fields (an open dict of scalar values, each its own marked
    line - keys sorted for determinism), attachments (a list of file
    references, each its own marked line, in the given order). Falsy/
    empty/None leaves that field out entirely, same "clearing is just
    omitting" convention compose_note_with_due() already uses. Returns
    `note` completely untouched if every structured field is absent."""
    headers: List[str] = []
    if due:
        headers.append(f"\U0001F4C5 {validate_due(due)}")
    if start:
        headers.append(f"\U0001F550 start: {start}")
    if end:
        headers.append(f"\U0001F3C1 end: {end}")
    for key in sorted(custom_fields or {}):
        headers.append(f"\U0001F3F7 {key}: {custom_fields[key]}")
    for reference in attachments or []:
        headers.append(f"\U0001F4CE {reference}")
    note = note or ""
    if not headers:
        return note
    return "\n\n".join(headers + ([note] if note else []))


def split_structured_fields(note: str) -> Tuple[
    Optional[str], Optional[str], Optional[str], Dict[str, str], List[str], str,
]:
    """Inverse of compose_note_with_fields() - (due, start, end,
    custom_fields, attachments, rest_of_note). Consumes a leading run of
    marker-prefixed paragraphs in ANY order (each self-identifies via its
    own emoji, so this isn't positional) and stops at the first paragraph
    that matches no recognized marker - that paragraph and everything
    after it is the free-text note, untouched. custom_fields values come
    back as strings (the note itself is text; a caller wanting a typed
    value converts it, same as every other plain-text-backed field in
    this family)."""
    note = note or ""
    paragraphs = note.split("\n\n")
    due = start = end = None
    custom_fields: Dict[str, str] = {}
    attachments: List[str] = []
    consumed = 0
    for paragraph in paragraphs:
        stripped = paragraph.strip()
        if due is None and (m := _DUE_LINE_RE.match(stripped)):
            due = m.group(1)
        elif start is None and (m := _START_LINE_RE.match(stripped)):
            start = m.group(1)
        elif end is None and (m := _END_LINE_RE.match(stripped)):
            end = m.group(1)
        elif (m := _CUSTOM_FIELD_LINE_RE.match(stripped)):
            custom_fields[m.group(1).strip()] = m.group(2)
        elif (m := _ATTACHMENT_LINE_RE.match(stripped)):
            attachments.append(m.group(1))
        else:
            break
        consumed += 1
    rest = "\n\n".join(paragraphs[consumed:])
    return due, start, end, custom_fields, attachments, rest
