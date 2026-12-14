# Working from a task board

Read when: a request names a task ("Do #34"), or you are writing notes, colouring steps, or running `run-auto`.

A task board (#tasks) is where people and agents share multi-step work across sessions. The rules below let anyone reading the board tell who wrote what, what is done, and what needs a person.

## Notes and signatures

- **Sign every note.** Start it with `AI:` and end it with `— <signature>`, for example `AI: Completed - the reply is drafted. — Claude/AB`. `AI:` marks it as written by an agent, the way `AB:` marks a note by the person with those initials.
- **The signature names the agent and the person who asked**: `<agent name>/<initials>`, set in `JEMS_AI_SIGNATURE`. A personal agent sets it once; a shared agent sets it per request. `tasks session-sweep --note` adds the prefix and signature for you; with `add`, `update`, or a provider call, write them yourself.
- **Add, don't overwrite.** Append to a note rather than replacing it. On a board with comments, such as GitHub Issues, add a new comment and never edit someone else's. Change a task's body only when its steps or its definition change, and say in a comment what changed and why.
- **Steps go in subtasks; notes hold detail.** A plan is a list of subtasks, not a paragraph in the parent's note.

## "Do #34": the AI task sweep

Read the task's whole subtree: the task, its parent, its descendants, and the siblings that matter. Walk depth-first to the first incomplete step, skipping any branch already marked `AI: Completed`. Then do one thing: write one status note (`AI: In Progress`, `AI: Blocked`, or `AI: Completed`), or split the step into subtasks.

## Colours

The kanban task system (`tools/tasks/task_systems/kanban.json`) gives colours a meaning:

- **Orange**: the step is vetted to run unattended. Its note is a command that `run-auto` runs exactly as written. Never colour a step orange if its note is prose.
- **Yellow**: blocked on a question only a person can answer. Mark the blocked step and its parent tasks, and clear it once answered.
- **Red**: needs attention, such as a new item from a sweep or a step that failed.
- **The session tag** (`#agent` by default, or `session_tag` in `tasks.json`) is title text, not a colour: it marks an item for an agent's session to pick up. `run-auto` never runs it.

Markdown boards show colours as a leading emoji (`🔴` red, `🟠` orange, `🟡` yellow).

## run-auto

- A command note runs exactly as written. Spell out the interpreter (`python script.py`, `pwsh -NoProfile -File "script.ps1"`), and never leave a trailing `# comment`, which becomes an argument.
- Exit code 0 marks the step done; it doesn't prove the work succeeded. Check the result of anything that reports problems but still exits 0.

## Reporting back

When a session ends, start the report with **For you**: a numbered list of what needs the person's action or decision, and leave it out when nothing does. Put each item on the board as a task for them too, so it outlives the chat.
