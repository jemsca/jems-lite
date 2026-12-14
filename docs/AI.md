# Working on jems-lite with an AI agent

This is the orientation doc for any AI session working on jems-lite. It holds only what every session needs. Detail lives in topic docs under `docs/topics/`; open the ones the task needs (see "Topic docs" below).

## What this repository is

jems-lite is the engine: tools, one synthesizer, the #hub broker, tests, and these docs. It also carries one invented demo client, `acme`, under `demo/`. A real deployment keeps each client in its own private repository inside a **clients root**, a folder that holds one subfolder per client. `JEMS_CLIENTS_ROOT` names it; for the demo it is `demo/`.

## Standing rules

- **No real personal data in the engine.** Tests and examples use `example.com`, `example.org`, `example.net`, or `.test` addresses and invented names. Real names, addresses, accounts, and mailboxes live only in a client's own repository.
- **Tool-to-tool operations go through #hub capabilities.** Never import a sibling tool's modules, construct its provider, or call its CLI as a substitute. See `docs/topics/hub-capabilities.md`.
- **Tool logic stays in the tool's own folder.** Put code in `shared/` only to remove duplication that already exists.
- **Never hardcode a clients-root path.** Read `JEMS_CLIENTS_ROOT`.
- **Run code without loading secrets** unless a command needs them. A session with no secrets is the normal case, not a fault. When a command fails on a missing secret, say so and let the person run it in their own terminal; never save a secret to a shared or persistent environment.
- **Tests use `unittest`.** Run the smallest relevant test from the changed tool's own folder. See `docs/topics/testing.md`.
- **Push where your role allows.** The owner and the owner's personal agent push to `main`; collaborators and shared (team chat) agents open pull requests. See `docs/topics/collaboration.md`.
- **Confirm before anything hard to undo or outward-facing**: deleting, overwriting, pushing, publishing, or sending a message.
- **Do not edit your own startup instructions file** (`AGENTS.md` or its equivalent). Add orientation to this file or a topic doc.
- **Set your signature before writing to a task board**, as `<agent name>/<initials of the person who asked>` in `JEMS_AI_SIGNATURE` (for example `Claude/AB`). Start every note you write with `AI:` and end it with `— <signature>`. See `docs/topics/task-board.md`.
- **Start every report with a "For you" section** when anything needs the person's action or decision, and leave it out when nothing does. Number the items so they can answer by number.
- Follow the writing and naming conventions in `docs/CONVENTIONS.md`.

## Topic docs

| Task | Open |
|---|---|
| Navigating the code, adding a tool, deciding where logic belongs | `docs/topics/engine-layout.md` |
| One tool needs another tool's operation; capabilities, request handlers, routes | `docs/topics/hub-capabilities.md` |
| Writing or changing code; providers, connectors, config | `docs/topics/coding.md` |
| Running or writing tests | `docs/topics/testing.md` |
| Working from a task board; notes, signatures, colours, `run-auto` | `docs/topics/task-board.md` |
| Where to push, reviewing and merging, deciding for the owner, the coordination loop | `docs/topics/collaboration.md` |
| Asking or answering another agent or person about an area | `docs/channels/README.md` |
| Giving an agent on its own host access; running unattended | `docs/topics/agent-access.md` |
| What each tool and #go do | `docs/tools.md` |
