"""jems-lite launcher.

    python cli.py go sweep --client acme --instance home [--commit]
    python cli.py tasks list --client acme --context board
    python cli.py request            (a jems.request.v1 envelope on stdin)

`go` runs the #go synthesizer's sweep; `tasks` forwards to the #tasks CLI.
`request` hands one envelope to the #hub request broker and prints its
response, which is how any tool or script asks another tool for something.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

JEMS_ROOT = Path(__file__).resolve().parent
# With no clients root set, use the demo's, so a fresh clone (or an agent in a
# Codespace or on a GitHub runner) can run the demo with no setup.
DEMO_CLIENTS_ROOT = JEMS_ROOT / "demo"


def use_demo_clients_root_if_unset() -> None:
    if not os.environ.get("JEMS_CLIENTS_ROOT"):
        os.environ["JEMS_CLIENTS_ROOT"] = str(DEMO_CLIENTS_ROOT)

# tool -> {action: script}; "*" forwards every action to the script.
COMMANDS = {
    "go": {"sweep": JEMS_ROOT / "synthesizers" / "go" / "sweep.py"},
    "tasks": {"*": JEMS_ROOT / "tools" / "tasks" / "cli.py"},
}


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    use_demo_clients_root_if_unset()
    if argv[:1] == ["request"]:
        if len(argv) != 1:
            print("Usage: python cli.py request  (JSON request on stdin)", file=sys.stderr)
            return 2
        sys.path.insert(0, str(JEMS_ROOT))
        from shared.broker.request_broker import handle_json

        response = handle_json(sys.stdin.read())
        # Escaping non-ASCII keeps the reply portable across Windows pipes.
        sys.stdout.write(json.dumps(response, ensure_ascii=True, separators=(",", ":")) + "\n")
        return 0
    if len(argv) < 2 or argv[0] not in COMMANDS:
        print(f"Usage: python cli.py <{'|'.join(sorted(COMMANDS))}> <action> [flags...]  or  python cli.py request")
        return 1
    tool, action, rest = argv[0], argv[1], argv[2:]
    actions = COMMANDS[tool]
    if "*" in actions:
        command = [sys.executable, str(actions["*"]), action, *rest]
    elif action in actions:
        command = [sys.executable, str(actions[action]), *rest]
    else:
        print(f"Unknown action {action!r} for {tool} - known: {', '.join(sorted(actions))}")
        return 1
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    return subprocess.run(command, env=env).returncode


if __name__ == "__main__":
    sys.exit(main())
