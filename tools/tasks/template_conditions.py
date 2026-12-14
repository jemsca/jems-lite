
from __future__ import annotations

import re
from typing import List, Optional

_INLINE_QUALIFIER_RE = re.compile(r"^(.*?)\s*\[([^\]]+)\]\s*$")
_BRANCH_FIELD_RE = re.compile(r"^\[([^\]]+)\]$")
_SPLIT_RE = re.compile(r"\s*(?:,|;|\bor\b|\band\b)\s*", re.IGNORECASE)

# Words that can appear in a natural-language qualifier phrase but are
# never themselves a real value - "PayPal or Credit Card ONLY" reads
# naturally to a human but "only" would otherwise become a spurious
# fourth token. Not a general stopword list - just the ones a real,
# already-seen board qualifier ("... only") actually uses; extend if a
# real new qualifier needs another one, don't guess ahead of one.
_FILLER_WORDS = {"only", "the"}

FALLBACK_LABEL = "other"


def tokenize_natural_list(text: str) -> List[str]:
    """Splits a natural-language, human-authored list - "PayPal or Credit
    Card only", "Cheque, E-Transfer" - into normalized (lowercased,
    stripped) value tokens. A filler word is stripped from the END of its
    own segment (not just as a whole standalone token) since it typically
    trails the LAST item in the list, not its own comma/or-separated
    entry - "PayPal or Credit Card only" has no separator before "only",
    so it's part of the "Credit Card" segment, not a segment of its own.
    `"PayPal or Credit Card only"` -> `["paypal", "credit card"]`."""
    tokens = []
    for raw in _SPLIT_RE.split(text or ""):
        words = raw.strip().lower().split()
        while words and words[-1] in _FILLER_WORDS:
            words.pop()
        if words:
            tokens.append(" ".join(words))
    return tokens


def parse_inline_qualifier(content: str):
    """Splits a step's own title into `(base_title, qualifier_tokens)` -
    e.g. `"Add approval PDF to payment [PayPal or Credit Card only]"` ->
    `("Add approval PDF to payment", ["paypal", "credit card"])`.
    `qualifier_tokens` is `None` (not `[]`) when there's no trailing
    bracket at all, so a caller can tell "unconditional" apart from
    "conditional on an empty/unparseable phrase"."""
    m = _INLINE_QUALIFIER_RE.match(content or "")
    if not m:
        return (content or ""), None
    return m.group(1).strip(), tokenize_natural_list(m.group(2))


def parse_branch_field(content: str) -> Optional[str]:
    """The field name, lowercased, if `content` is ENTIRELY one bracketed
    phrase (a branch marker, e.g. `"[Payment Method]"` -> `"payment
    method"`) - `None` otherwise. A WHOLE-content match, deliberately
    stricter than `parse_inline_qualifier`'s trailing-suffix match, so a
    real step whose own title happens to end in a bracket qualifier is
    never mistaken for a branch marker (a branch marker has NOTHING but
    the bracket - no step title text in front of it)."""
    m = _BRANCH_FIELD_RE.match((content or "").strip())
    return m.group(1).strip().lower() if m else None


def is_fallback_case(content: str) -> bool:
    return (content or "").strip().lower() == FALLBACK_LABEL


def case_matches(content: str, value: str) -> bool:
    """True if `value` (a real, resolved case value, e.g. `"PayPal"`) is
    named among a branch child's own comma/or-separated case labels
    (e.g. `"PayPal, Credit Card"`)."""
    return (value or "").strip().lower() in tokenize_natural_list(content)


def qualifier_matches(tokens: Optional[List[str]], known_values: List[str]) -> bool:
    """True when `tokens` is `None` (unconditional - no bracket at all)
    or when any of `known_values` (the real case values relevant to THIS
    instantiation, e.g. `["PayPal"]`) appears among `tokens`."""
    if tokens is None:
        return True
    known = {(v or "").strip().lower() for v in known_values}
    return bool(known & set(tokens))
