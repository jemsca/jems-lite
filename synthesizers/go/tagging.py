"""tagging.py - deterministic, config-driven tag assignment for a task created from a message."""

from __future__ import annotations

from typing import Any, Dict, List, Optional


def _addresses(message: Dict[str, Any], field: str) -> List[str]:
    return [a.strip().lower() for a in (message.get(field) or []) if isinstance(a, str) and a.strip()]


def _any_matches_domain(addresses: List[str], domain: str) -> bool:
    return any(a.endswith("@" + domain) for a in addresses)


def _any_matches_address(addresses: List[str], address: str) -> bool:
    return address in addresses


def _match_rule(message: Dict[str, Any], tag_rules: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """First matching rule wins. A rule is `{"tag": "#foo", ...}` plus
    exactly one match key: `from_domain`/`from_address` (sender, exact or
    suffix match, case-insensitive), `to_domain`/`to_address`/`cc_domain`/
    `cc_address` (same matching, checked against every address in the
    message's own `to`/`cc` lists - see this module's own docstring for
    why), or `subject_contains` (case-insensitive substring). Returns the
    whole matched rule (so a caller can read any of its fields - `tag`, and
    optionally `task_route` for cross-context routing, see `resolve_route`)
    or None."""
    from_address = (message.get("from_address") or "").strip().lower()
    to_addresses = _addresses(message, "to")
    cc_addresses = _addresses(message, "cc")
    subject = (message.get("subject") or "").lower()

    for rule in tag_rules:
        tag = rule.get("tag")
        if not tag:
            continue
        domain = rule.get("from_domain")
        if domain and from_address.endswith("@" + domain.strip().lower()):
            return rule
        address = rule.get("from_address")
        if address and from_address == address.strip().lower():
            return rule
        to_domain = rule.get("to_domain")
        if to_domain and _any_matches_domain(to_addresses, to_domain.strip().lower()):
            return rule
        to_address = rule.get("to_address")
        if to_address and _any_matches_address(to_addresses, to_address.strip().lower()):
            return rule
        cc_domain = rule.get("cc_domain")
        if cc_domain and _any_matches_domain(cc_addresses, cc_domain.strip().lower()):
            return rule
        cc_address = rule.get("cc_address")
        if cc_address and _any_matches_address(cc_addresses, cc_address.strip().lower()):
            return rule
        needle = rule.get("subject_contains")
        if needle and needle.lower() in subject:
            return rule
    return None


def resolve_tag(message: Dict[str, Any], tag_rules: List[Dict[str, Any]],
                 default_tag: Optional[str] = None) -> Optional[str]:
    """Falls back to `default_tag` (which may itself be None, meaning "no
    tag") when nothing matches."""
    rule = _match_rule(message, tag_rules)
    return rule["tag"] if rule is not None else default_tag


def resolve_route(message: Dict[str, Any], tag_rules: List[Dict[str, Any]],
                   default_route: Optional[str] = None) -> Optional[str]:
    """A rule may optionally carry its own `task_route`, redirecting a
    message that matches it to a DIFFERENT board than the instance's own
    default - the mechanism behind cross-context routing: one mailbox can
    receive mail for either context (e.g. a business client occasionally
    emailing a predominantly-personal inbox), so the BOARD a message files
    to is chosen by which rule matches it, not fixed per mailbox. Falls
    back to `default_route` (typically the instance's own configured
    `task_route`) when nothing matches, or when the matching rule names no
    override of its own."""
    rule = _match_rule(message, tag_rules)
    if rule is None:
        return default_route
    return rule.get("task_route", default_route)


def _match_label_rule(labels: List[str], label_rules: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """First matching rule wins, same convention as `_match_rule`. A rule
    is `{"tag": "#foo", "label": "Family", ...}`, matched case-
    insensitively against a Google Contacts label name (the People API's
    own `contactGroup` display name - see sweep.py's own contacts-lookup
    step, which is the only place these labels come from; this function
    itself does no I/O, same as every other function in this module)."""
    normalized = {label.strip().lower() for label in labels}
    for rule in label_rules:
        tag = rule.get("tag")
        label = rule.get("label")
        if tag and label and label.strip().lower() in normalized:
            return rule
    return None


def resolve_label_tag(labels: List[str], label_rules: List[Dict[str, Any]],
                       default_tag: Optional[str] = None) -> Optional[str]:
    """Same shape as `resolve_tag`, matched against a sender's Google
    Contacts labels instead of their domain/address/subject - the real
    mechanism for routing personal mail by Family/Friends/Services (a
    Contacts label, not anything a plain sender rule can express). Falls
    back to `default_tag` when no label matches."""
    rule = _match_label_rule(labels, label_rules)
    return rule["tag"] if rule is not None else default_tag


def resolve_label_route(labels: List[str], label_rules: List[Dict[str, Any]],
                         default_route: Optional[str] = None) -> Optional[str]:
    """Same shape as `resolve_route`, for a label rule's own optional
    `task_route` override (cross-context routing still applies - a
    Friends-labelled sender can email either mailbox and still file to
    the right board)."""
    rule = _match_label_rule(labels, label_rules)
    if rule is None:
        return default_route
    return rule.get("task_route", default_route)
