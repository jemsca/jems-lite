"""Reference metadata carried by provider-native message links in task notes."""

from __future__ import annotations

import re
from typing import List, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_MESSAGE_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
_MESSAGE_ID_KEY = "jems_message_id"
_CONVERSATION_ID_KEY = "jems_conversation_id"
_TAGGED_AT_KEY = "jems_tagged_at"


def add_message_reference(
    url: str, message_id: str, conversation_id: Optional[str] = None,
    tagged_at: Optional[str] = None,
) -> str:
    """Retain the provider URL and carry stable message/thread ids in its query."""
    parts = urlsplit(url)
    query = [
        (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key not in {_MESSAGE_ID_KEY, _CONVERSATION_ID_KEY, _TAGGED_AT_KEY}
    ]
    query.append((_MESSAGE_ID_KEY, message_id))
    if conversation_id:
        query.append((_CONVERSATION_ID_KEY, conversation_id))
        if tagged_at:
            query.append((_TAGGED_AT_KEY, tagged_at))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def message_references(text: str) -> List[Tuple[str, Optional[str], Optional[str]]]:
    """Extract message/thread ids from linked subjects, including legacy tags."""
    references: List[Tuple[str, Optional[str]]] = []
    for match in _MESSAGE_LINK_RE.finditer(text or ""):
        query = dict(parse_qsl(urlsplit(match.group(1)).query, keep_blank_values=True))
        message_id = query.get(_MESSAGE_ID_KEY)
        if message_id:
            references.append((
                message_id, query.get(_CONVERSATION_ID_KEY) or None,
                query.get(_TAGGED_AT_KEY) or None,
            ))
    return references


def referenced_message_ids(text: str) -> set[str]:
    return {message_id for message_id, _, _ in message_references(text)}


def referenced_conversation_ids(text: str) -> set[str]:
    return {
        conversation_id for _, conversation_id, _ in message_references(text)
        if conversation_id
    }
