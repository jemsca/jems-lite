#!/usr/bin/env sh
# start-jems.sh - start an AI CLI in this repository, pointed at a client.
#
# Sets JEMS_CLIENTS_ROOT and JEMS_CLIENT for the session, gives the AI CLI the
# repository and the client's folder, and starts it from the repository root,
# where it reads AGENTS.md. jems-lite has no secrets, so nothing else is loaded.
#
#   ./start-jems.sh                          # Claude, demo client acme
#   ./start-jems.sh --ai gemini
#   ./start-jems.sh --client mine --clients-root ~/my-clients
#   ./start-jems.sh -- --continue            # after --, arguments go to the AI CLI
set -eu

root=$(cd "$(dirname "$0")" && pwd)
ai=claude
client=acme
clients_root="$root/demo"

while [ $# -gt 0 ]; do
  case "$1" in
    --ai) ai=$2; shift 2 ;;
    --client) client=$2; shift 2 ;;
    --clients-root) clients_root=$2; shift 2 ;;
    --) shift; break ;;
    *) break ;;
  esac
done

case "$ai" in
  claude) cmd=claude; flag=--add-dir ;;
  gemini) cmd=gemini; flag=--include-directories ;;
  copilot) cmd=copilot; flag=--add-dir ;;
  chatgpt) cmd=codex; flag=--add-dir ;;
  *) echo "Unknown --ai '$ai': use claude, gemini, copilot, or chatgpt." >&2; exit 2 ;;
esac

agent=$(command -v "$cmd" || true)
if [ -z "$agent" ] && [ "$cmd" = claude ] && [ -x "$HOME/.local/bin/claude" ]; then
  agent="$HOME/.local/bin/claude"
fi
if [ -z "$agent" ]; then
  echo "The $ai CLI ('$cmd') was not found on PATH." >&2
  exit 1
fi

clients_root=$(cd "$clients_root" && pwd)
client_dir="$clients_root/$client"
if [ ! -f "$client_dir/jems.json" ]; then
  echo "No jems.json for client '$client' in $clients_root." >&2
  exit 1
fi

export JEMS_CLIENTS_ROOT="$clients_root"
export JEMS_CLIENT="$client"

cd "$root"
echo "Starting jems-lite with $ai for client '$client' ($clients_root)..."
case "$client_dir" in
  "$root"/*) exec "$agent" "$flag" "$root" "$@" ;;
  *) exec "$agent" "$flag" "$root" "$flag" "$client_dir" "$@" ;;
esac
