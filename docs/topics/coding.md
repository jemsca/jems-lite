# Writing engine code

Read when: you are writing or changing code.

- **Keep each change at the narrowest layer that owns it.** A tool's bug is fixed in the tool, not worked around in its caller.
- **Validate at every boundary.** A request handler checks its envelope and input even though #hub already did, and a caller checks the shape of every result it reads.
- **Read config when a request runs, not at import.** A warm worker may import a handler once and serve many requests.
- **Load providers only when a client uses them.** A tool imports its Gmail or Outlook provider when an instance names it, so a client on local providers never needs their libraries. The pattern is a module-level `__getattr__` that imports on first use; see `tools/messages/mail_ops.py`.
- **Name providers after the backend** (`gmail`, `markdown`, `local`) and give each its own folder under `providers/` with a `manifest.json`.
- **Dry run first.** A command that writes previews by default and writes only with `--commit` (or `commit: true` in a request). Say so in its help and its output.
- **Credentials come from the environment**, named in the client's secrets manifest, never from code or committed config. A missing credential is reported by name, never by value.
- **Never hardcode a client, a person, or a path.** Read `JEMS_CLIENTS_ROOT` and client config.
- **Handle text as UTF-8** when reading and writing files and subprocess pipes. Windows consoles default to another code page.
- **Retry only what is safe to retry.** Reads may retry on a transient error; a write retries only where the target makes it idempotent.
