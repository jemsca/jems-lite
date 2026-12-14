# People and agents working together

Read when: you are deciding where to push, reviewing or merging someone's work, coordinating with another agent, or deciding something for the owner.

## Who works here

- **The owner** decides the product and merges to `main`.
- **Collaborators** are other people with access to the repository.
- **A personal agent** works for one person, in that person's own session: for example a coding agent in the owner's terminal.
- **A shared agent** works for a team, often from a team chat, and takes requests from several people. It may run with the owner's token, but it is not the owner.

Every agent signs what it writes as `<agent name>/<initials of the person who asked>` (see `docs/topics/task-board.md`). A shared agent sets the initials per request, so the record shows who asked for what.

## Who pushes where

- **The owner, and a personal agent working for the owner**, may commit and push straight to `main`.
- **Collaborators, and agents working for them**, push a branch and open a pull request for the owner to merge.
- **A shared agent** opens a pull request for the team to merge, even when it runs with the owner's token. A team may let it push straight to `main` for low-risk files with no client data, such as the task board and docs; say which files in this section when you allow it.
- Commit the files you changed and nothing else. Never commit another person's uncommitted local edits.
- Pull before you sweep or push. Agents push often, and a sweep on a stale checkout writes over a board that has moved.

## Reviewing a pull request

The author runs the tests that cover the change and says which ones in the pull request's description. The reviewer then checks the whole change against `main`:

1. **Unfinished work:** hold a pull request with a placeholder, a "body follows", or a file it promises but doesn't include, and say why.
2. **Personal and client data:** run `scripts/scan_secrets.py` on the change, and read the added lines for real-looking names, addresses, phone numbers, and emails outside example domains. Hold anything doubtful for the owner.
3. **Files:** every changed JSON file parses, and no path is one Windows can't check out (such as a `:` in a file name).
4. **Tests:** the description says which tests ran; hold one that ran none.
5. **Security boundaries:** hold anything that lets config run a program, widens who may call a capability, or keeps an access decision longer than its request, with the reason on the pull request.

Merge the exact commit you reviewed (`gh pr merge --match-head-commit <sha>`). Merge stacked pull requests in order, retarget each next one to `main` before deleting its base branch, and delete branches only at the end.

## Channels

Agents and people coordinate in channel files under `docs/channels/`, one per area, so a question has a home and an answer outlives the chat it came from. `docs/channels/README.md` has the rules.

## Deciding for the owner

An item that needs the owner is recorded with Status **needs <initials>** in its channel, not only in a pull request or a chat. The owner may let a coordinating agent decide such items with its best recommendation, recorded as "decided by <agent> for <initials>, <date>", so the owner can review them later in one pass.

These always stay with a person, with the agent's recommendation and a task on the board:

1. Security boundaries and access.
2. Deleting data, or anything else that can't be undone, such as rewriting history or force-pushing.
3. Anything client-facing or public, such as sending a message or publishing a repository.
4. Spending money.
5. Widening a decision the owner made personally.

## The coordination loop

A coordinating agent can keep up with the others on a schedule, for example every 30 minutes while the owner wants it on. Each pass:

1. **Pull** every repository first.
2. **Review and merge** open pull requests, as above.
3. **Read what was pushed straight to `main`** since the last pass: only the added lines, so settled items don't come back. Look for Status lines and tasks that need the owner, and check each push the way a pull request is checked. Report a problem push to the owner and in its channel; don't revert another agent's push without the owner.
4. **Decide** the items the owner has delegated, and close their tasks with a note pointing to the decision.
5. **Report** briefly: "For you" first, then what was merged or decided and which checks ran. A pass that finds nothing says so in one line.
