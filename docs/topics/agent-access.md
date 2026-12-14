# Giving an agent access

Read when: you are giving an agent that runs on its own host (outside a person's own session) access to the repositories, or running the engine unattended.

Service details below (GitHub token settings and the like) change over time. Check them against the service's current documentation.

## Before sharing: audit the history

Access to a repository is access to its whole history, so audit every commit, not just the current files. Do this before the first grant and again before adding a repository or a collaborator. The pre-commit scan only checks new commits; it doesn't clean what is already there.

1. **Build a term list**: client names and domains, people's names, and real addresses from every client's config. Keep the list outside the shared repositories.
2. **Scan the current files**: `git grep -I -i -n -E "<term>|<term>"`.
3. **Scan every commit and message**: `git grep -I -i -c -E "<terms>" $(git rev-list --all)` and `git log --all --format=%B`, searched for the same terms.
4. **Scan for secrets** the same way, with patterns such as `ghp_`, `github_pat_`, `sk-ant-`, `AKIA`, `AIza`, `xox[bap]-`, and `BEGIN .* PRIVATE KEY`.
5. **Fix the current files** with invented values and commit.
6. **If history still has hits, rewrite it** before sharing: back up first (`git bundle create <repo>.bundle --all`), work in a bare clone, verify the scan comes back empty and the new head matches the old one except for the replacements, then force-push with `--force-with-lease`. Everyone then re-clones, and the host may still serve removed commits by their id until its support purges them. Rewriting history can't be undone: it is the owner's decision.

## Repository access

A private repository's access always attaches to an identity. The usual choices:

| Option | Shows as | Fits |
|---|---|---|
| Fine-grained token from a person's account, limited to chosen repositories | That person | An agent that reads code and docs, or files issues for that person |
| A separate machine account | The agent | An agent that opens issues and pull requests under its own name |
| A deploy key per repository | No one | Clone and pull only |
| An app installed on chosen repositories | The app | The cleanest long-term shape, with the most setup |

Grant the least that works: contents read (write only if it must push), issues and pull requests only if it uses them, and an expiry date. Never include a client's private repository.

With a person's token, the agent acts as that person: whoever holds the token is them on those repositories until it expires or is revoked. So the agent signs what it writes (`AI: ... — <agent>/<initials>`), and its commits can name it as author or carry a `Co-Authored-By` trailer.

## Running the engine unattended

A person's session sets two things that an unattended agent must set for itself at startup:

- **The clients root**: `JEMS_CLIENTS_ROOT`, pointing at the agent's own clone of the clients it works on. The demo client needs nothing else.
- **Secrets**: the values a client needs, from the host's own secret store or a vault made for the agent, exported at start. Never give an agent a person's own password-manager login or session: that hands it every client's secrets.

## The bootstrap secret

Any vault needs one credential that lives outside it, on the agent's host. Keep that one small and revocable: a separate vault or a machine access token scoped to the agent's own items. If the agent needs only one secret, such as its repository token, store it in the host's secret store and skip the vault.

## Client documents

Don't sign an agent in to a person's account to read documents a client shared with that person. The sign-in reaches everything the account can, and the client shared the documents with a person, not a third party. Instead, with the client's agreement, copy the specific documents the agent needs to where it has its own access, or ask the client to share one folder with an account made for the agent, which the client can scope and revoke. Anything that goes into a shared repository is cleaned first: no names of people, companies, or sites, no addresses, and no credentials.

## Large files

Hosts reject very large files in commits (GitHub: over 100 MB). Attach a recording to a release, use Git LFS, or commit a link. An agent usually can't use a recording anyway: commit a transcript as text beside the link.
