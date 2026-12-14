# The tools in jems-lite

Each tool wraps one kind of thing behind one vocabulary. Callers use its #hub capabilities (all listed in `requests/manifest.json`); a client picks its provider in `jems.json`. Only the providers listed here are in this cut.

| Tool | Wraps | Providers here | Capabilities (examples) |
|---|---|---|---|
| #messages | Mailboxes and chat | `local`: `.eml` files in folders, read state in a small JSON file | `sweep_messages`, `get_message_attachments`, `tag_message`, `move_message`, `mark_read`, `create_draft` |
| #tasks | Task boards: buckets, tasks, steps, and notes | `markdown`: one `.md` file, `## Bucket` headings and `- [ ]` tasks | `get_message_link_state`, `add_message_task`, `add_task`, `update_node`, `get_task_buckets_tree`, `sweep_context` |
| #files | File stores | `local_drive`: a folder in the client's directory | `upload_file`, `list_files`, `download_file`, `create_folder`, `move_folder` |
| #calendar | Calendars | `local`: events in a JSON file | `create_event`, `list_events`, `update_event`, `delete_event` |
| #photos | Photo libraries | `local`: media kept in #files | `upload_media_item`, `list_media_items` |
| #tables | Tables and lists | `json`, `csv`, and `local` | `read_table`, `write_rows`, `create_item`, `update_item` |

Each tool's `request_handler.py` is the authority on exactly what it accepts.

## #tasks: a task system on top of a provider

A board's workflow is its **task system** (`tools/tasks/task_systems/kanban.json`): the buckets, what each colour means, and how a task's status follows from its steps. The client's `tasks.json` names the system and each context's buckets. The provider only stores the outline, so the same workflow runs on a markdown file, Dynalist, or a table. `python cli.py tasks --help` lists the CLI, including `sweep` (move tasks by status and update bucket counts), `run-auto`, and `session-sweep`.

## #go: mail in, everything else out

#go is a synthesizer: it owns a workflow and no data. `synthesizers/go/sweep.py` reads each mailbox named in the client's `go.json` and, for every message:

1. Skips it if a task already links to it.
2. Works out a tag and a board from `tag_rules` (by sender address or domain).
3. Adds a reply to the open task for its thread, or files a new task.
4. Saves a receipt's attachments through #files, if the sender's domain is in `receipt_sender_domains` (or the subject reads like a receipt).
5. Adds an attached calendar invitation through #calendar.
6. Tags or files the message in the mailbox.

Then it sweeps each board it touched (`tasks.sweep_context`). Without `--commit` it only prints what it would do.

## Adding a tool

Copy `tools/_template/`, rename it, and add its capabilities to `requests/manifest.json` from the template's `manifest_entries.json`. The template's handler already answers `<tool>.health`, and its test checks that. Then follow `docs/topics/hub-capabilities.md` for each operation another tool will call.
