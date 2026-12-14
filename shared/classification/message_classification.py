"""Pure, deterministic message-classification helpers shared by jems tools."""

from __future__ import annotations

import re


_QUOTE_BOUNDARY_RE = re.compile(
    r"(?:\A|\n)\s*(On .{0,200}? wrote:|_{10,}|From:\s|-{2,}\s*Forwarded message\s*-{2,})", re.I)


def strip_quoted(body: str) -> str:
    """The sender's own NEW text only - everything from the first quoted-
    thread/forwarded-message boundary onward is dropped. Matching on the
    full body means any reply anywhere in a thread can look like it's
    saying whatever the quoted material happens to contain, regardless of
    who actually wrote it or whether it's even new."""
    m = _QUOTE_BOUNDARY_RE.search(body or "")
    return ((body or "")[: m.start()] if m else (body or "")).strip()


_ACK_PHRASES = (
    "thank you", "thanks", "thank u", "thx", "got it", "received", "will do",
    "sounds good", "perfect", "great, thanks", "noted", "much appreciated", "👍",
)


def classify_acknowledge(subject: str, text: str) -> bool:
    """Return whether short, unambiguous message text is a bare acknowledgement.

    Questions and long messages are deliberately rejected: false negatives
    remain visible for review, while false positives could silently drop work.
    This is a conservative first draft, not tuned against a real message corpus.
    """
    text = (text or "").strip()
    if "?" in text or len(text) > 200:
        return False
    lowered = text.lower()
    return any(phrase in lowered for phrase in _ACK_PHRASES)
