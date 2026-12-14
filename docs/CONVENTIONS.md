# jems conventions

Writing and naming conventions every session follows. Coding, testing, hub, and task-board detail is in `docs/topics/` (index in `docs/AI.md`).

## Writing

- **Use Canadian spelling** ("colour," "behaviour," "licence" as a noun, "centre") in documentation, code, and UI strings.
- **Use straight apostrophes and quotation marks** (`'` and `"`) everywhere, never curly ones.
- **Use the Oxford (serial) comma** in any list of three or more items, in docs, comments, task notes, and drafted messages.
- **Never hard-wrap markdown mid-paragraph.** One line per paragraph, however long. A markdown task provider reads a note one line per paragraph, so a wrapped line splits one paragraph into several, or is misread as a list item.
- **Write `jems` in lowercase**, everywhere: prose, titles, identifiers, and comments, even at the start of a sentence.
- **Keep docs current, not historical.** A doc says how things are now. Reasons and history belong in commit messages and task notes, not in the docs.
- **Don't restate what is documented elsewhere.** Link to it.

## Names and tags

- **Use a sigil when a name could mean more than one kind of thing**: `#` for tools, synthesizers, and tags (`#tasks`, `#go`); `+` for clients (`+acme`). Most of the time context is enough and no sigil is needed. Write it against the name with no space, and never start a line with one followed by a space, which markdown reads as a heading or list bullet.
- **Use tags to say who owns the work**: `#hub` for shared plumbing, a tool tag such as `#tasks` or `#messages` for one tool's work, and `#jems` for work spanning the product.
- **Task titles are `Action subject #tool`**: an imperative action, the subject, and the owning tool's tag at the end (`Add a local mailbox #messages`). Split distinct parts into short subtasks rather than a long title.
- **Commit messages are `Action subject`**, in the imperative, with a body that says why.

## Working

- **Tests use invented data.** `example.com` and `.test` addresses and invented names; never a real client's data or a real clients root.
- **Client-specific documentation belongs in the client's own repository.** The engine and its docs describe the product generically, with invented clients such as `acme`.
