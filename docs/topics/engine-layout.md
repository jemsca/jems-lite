# Engine layout

Read when: you are finding your way around the code, adding a tool, or deciding where logic belongs.

## Layout

| Path | Holds |
|---|---|
| `cli.py` | The launcher: `python cli.py go sweep ...`, `python cli.py tasks <action> ...`, and `python cli.py request` for one #hub envelope on stdin |
| `tools/<name>/` | One folder per tool, each with its `request_handler.py` (what it serves through #hub), its `providers/`, and its tests |
| `tools/_template/` | Not a tool: the starting point for a new one. Copy it and rename |
| `synthesizers/<name>/` | Tools that combine other tools into a workflow and own its grammar. Here only `go` |
| `shared/broker/` | #hub: the request broker, the registry of client routes, and the request client |
| `shared/config/` | Connector loading and the secrets manifest |
| `shared/connectors/<name>/` | Connector code more than one tool uses (`local_drive`, the folder-backed file store) |
| `shared/auth/`, `shared/data/`, `shared/classification/` | Small shared plumbing: auth and retry helpers, file locking, and quoted-reply stripping |
| `requests/manifest.json` | Every #hub capability with its schema |
| `demo/` | The invented `acme` client, its reset script, and the end-to-end test |

## Where logic goes

- **The root is coordination; tools own their logic.** `cli.py` dispatches and `shared/` holds plumbing. Business logic lives in the owning tool.
- **A tool wraps one kind of thing behind one vocabulary.** #tasks speaks buckets, tasks, and notes whether the board is Dynalist, markdown, or a table. A provider translates that vocabulary to one backend; picking a provider is client config (`tools.<tool>.instances.<name>.connector` in `jems.json`).
- **A synthesizer owns a workflow, not data.** #go decides what an email becomes; #tasks, #files, and #calendar store it.
- **No tool owns a private data store.** Structured data goes through a #tables provider, and secrets through the client's secrets store.
- **Move code to `shared/` only for duplication that already exists**, never in case it might.

## Imports

Modules import neighbours by bare name (`import engine`, `import cli`), so run a tool's code and tests from its own folder. Two folders can each have a `cli.py`; `sys.path` order decides which `import cli` finds, so follow the order an existing script in that folder uses.

## A client

A client is a folder in a clients root. Its `jems.json` lists the instances of each tool (which provider, and where its data lives) and the `tool_requests` routes #hub may use. Each tool may also read its own file beside it, such as `tasks.json` (the board's workflow) or `go.json` (#go's mailboxes and tag rules). Paths in client config are relative to the client's folder, or to the clients root where a tool says so.
