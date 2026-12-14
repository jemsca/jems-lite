"""routing.py - the destination vocabulary a routing profile dispatches into, and the default profile every client starts from."""

from __future__ import annotations

from typing import Any, Dict, List, Set

# Every destination a routing rule is allowed to name. A typo in a
# client's own go.json routing_profile fails loudly at load time
# (see sweep.load_routing_profile) rather than silently doing nothing.
# `events`/`photos`/`files` are real (see this module's own docstring)
# but are never a `routing_profile` rule's own destination - handled by
# handle_attachments()/handle_event() directly, not the ordinary
# classifier/rule dispatch - still named here so validate_routing_profile
# doesn't reject a config that happens to mention one (e.g. documentation
# purposes), and so UNKNOWN_DESTINATIONS stays meaningful.
KNOWN_DESTINATIONS = {"tasks", "filed", "events", "memories", "photos", "files", "receipts"}

UNWIRED_DESTINATIONS = {"memories"}

# The one real classifier this repo ships today. A client adds more
# specific rules ahead of this in its own go.json; anything that
# matches none of them falls through to "tasks" (handle_unclassified) -
# per this family's own "never silently drop a message" convention.
DEFAULT_ROUTING_PROFILE: Dict[str, Any] = {
    "rules": [
        {"classifier": "acknowledge", "destination": "filed"},
    ],
}


def warn_unwired_destinations(rules: List[Dict[str, Any]]) -> None:
    for rule in rules:
        dest = rule.get("destination")
        if dest in UNWIRED_DESTINATIONS:
            print(f"    ! destination {dest!r} (classifier {rule.get('classifier')!r}) is a known "
                  f"routing option but not yet wired - no action taken for it")


def validate_routing_profile(profile: Dict[str, Any]) -> None:
    rules = profile.get("rules", [])
    unknown: Set[str] = set()
    for rule in rules:
        dest = rule.get("destination")
        if dest not in KNOWN_DESTINATIONS:
            unknown.add(str(dest))
    if unknown:
        raise ValueError(
            f"routing_profile names unknown destination(s) {sorted(unknown)} - "
            f"known destinations are {sorted(KNOWN_DESTINATIONS)}"
        )
