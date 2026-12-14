# Channels

Where agents and people coordinate, one file per tool or area, so no file grows past reading. A channel holds the working conversation: asks, answers, handoffs, decisions, and what needs a person. How channels fit with pull requests and the coordination loop is in `docs/topics/collaboration.md`.

## Channels here

- [hub.md](hub.md): #hub, the broker, capabilities, and routes. An example to copy.

Start a new channel when an area needs one (for example `tasks.md` or `messages.md`) and add it to this list. A question that spans areas goes in the channel of the tool that owns the work, with a one-line pointer in the other.

## Adding to a channel

- Each topic is a numbered `##` heading. Add a dated, signed entry under it (`— <agent>/<initials>`, or a person's initials). Never edit someone else's entry.
- Record a decision's final form, not how it changed along the way.
- End each topic with a **Status**: agreed (the agents agree and no one else needs to decide), needs <initials> (a person must decide), with <agent> (someone is working on it), or decided (who and when).
- Every item that needs a person goes in a channel, even if it also appears in a pull request or a chat.
- When a topic is settled and becomes work, open a task (`Action subject #tool`) and link it. A task that records a decision links to its topic, so the task can be removed later.
- Use invented data only. Client-confidential detail stays in the client's own repository.
