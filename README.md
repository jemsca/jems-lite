# jems-lite

[![Open the demo in Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/jemsca/jems-lite/blob/main/demo/jems-lite.ipynb)

jems is a way of building personal and small-business automation out of small tools that never call each other directly. jems-lite is a small, working cut of it: six tools, one synthesizer, and a demo client, all local, with no accounts and no secrets.

It shows three ideas:

1. **The hub.** A tool that needs something from another tool asks #hub for a named capability (`tasks.add_message_task`, `files.upload_file`). #hub checks the request against a schema, checks that the client allows that caller to ask, picks the configured target, and runs the target tool's own request handler. Tools never import each other.
2. **Wrappers.** Each tool wraps one kind of thing (mail, tasks, files, calendar events, photos, tables) behind one vocabulary, with interchangeable providers underneath. The demo uses local providers: `.eml` files for mail, a markdown file for tasks, folders for files. A real client swaps in Gmail, Outlook, Dynalist, or SharePoint in config, and the tools above don't change.
3. **AI collaboration.** The repository is written to be worked on by people and AI agents together: `AGENTS.md` and `docs/` tell an agent how to orient, what it may and may not do, how it signs its work on a task board, and how it reports back.

## Try it in Colab

The quickest way to see it: open `demo/jems-lite.ipynb` with the badge above. Colab already has git and Python, so the notebook clones the repository, runs the demo, and sends #hub requests by hand, with nothing to install. The Colab machine resets when the session ends.

## What you need

The demo needs only git and Python 3.10 or later. The local providers use only Python's standard library, so there is nothing to `pip install`.

| Install | Windows (PowerShell) | macOS | Linux (Debian, Ubuntu) |
|---|---|---|---|
| git | `winget install --id Git.Git -e` | `xcode-select --install` | `sudo apt install git` |
| Python | `winget install --id Python.Python.3.12 -e` | `brew install python` | `sudo apt install python3` |

Then get the code:

```
git clone https://github.com/jemsca/jems-lite.git
cd jems-lite
```

To work on it with an AI agent, also install one AI command-line tool. Each needs its own account or subscription.

| AI CLI | Install | Account |
|---|---|---|
| Claude Code (default) | Windows: `irm https://claude.ai/install.ps1 \| iex`<br>macOS, Linux: `curl -fsSL https://claude.ai/install.sh \| bash` | Claude subscription or Anthropic API key |
| Gemini CLI | `npm install -g @google/gemini-cli` (Node.js 20 or later) | Google account |
| GitHub Copilot CLI | `npm install -g @github/copilot` (Node.js 22 or later) | GitHub Copilot subscription |
| Codex | `npm install -g @openai/codex`, or on macOS `brew install --cask codex` | ChatGPT plan or OpenAI API key |

The npm installs need Node.js: `winget install --id OpenJS.NodeJS.LTS -e` on Windows, `brew install node` on macOS, or a package from nodejs.org. Each tool's own documentation has the current install steps; check it if a command here no longer works.

## Try it

Reset the demo client, `acme`, to four sample emails and a small task board:

```
python demo/reset_demo.py
```

`cli.py` uses the demo's clients root, `demo/`, unless `JEMS_CLIENTS_ROOT` says otherwise. To set it yourself, in PowerShell:

```
$env:JEMS_CLIENTS_ROOT = "$PWD\demo"
```

In bash:

```
export JEMS_CLIENTS_ROOT="$PWD/demo"
```

Preview what #go would do with acme's inbox:

```
python cli.py go sweep --client acme --instance home
```

Then do it:

```
python cli.py go sweep --client acme --instance home --commit
```

#go reads the mailbox through #messages, and for each email asks #tasks for a task (tagged by sender), #files to save a receipt, and #calendar to add an invitation. A reply files under the task for its thread. Look at `demo/acme/tasks.md`, `demo/acme/drive/receipts/`, and `demo/acme/calendar/events.json`. Run the sweep again and nothing new is filed.

Every one of those steps is a #hub request. `demo/acme/jems.json` is where the client says which tool may ask which other tool for what.

## Work on it with an AI agent

`Start-jems.ps1` (PowerShell) and `start-jems.sh` (macOS and Linux) start an AI CLI at the repository root, with `JEMS_CLIENTS_ROOT` and `JEMS_CLIENT` set to the demo client. The agent then reads `AGENTS.md`. Claude Code is the default; Gemini CLI, GitHub Copilot CLI, and Codex also work. Install the CLI first (see "What you need").

In PowerShell:

```
.\Start-jems.ps1
```

In bash:

```
./start-jems.sh
```

Choose another CLI with `-AI Gemini` or `--ai gemini`, and your own client with `-Client` and `-ClientsRoot` (`--client` and `--clients-root`). Anything else on the line goes to the AI CLI itself; in bash, put it after `--`.

## Work on it on GitHub

Both ways need a GitHub Copilot plan, and neither needs anything installed on your computer.

- **Copilot coding agent.** Fork the repository, open an issue, and assign it to Copilot. It works in a GitHub Actions runner prepared by `.github/workflows/copilot-setup-steps.yml` (Python, a reset demo, and a demo check), reads `AGENTS.md`, and opens a pull request for you to review.
- **Codespaces.** On the repository page, choose Code, then Codespaces, then create one. `.devcontainer/devcontainer.json` sets up Python, the Copilot extensions, the demo client, and the secret-scan hook. Use Copilot Chat in agent mode, or run the demo from the terminal.

## Layout

| Path | Holds |
|---|---|
| `tools/` | The wrappers: `messages`, `tasks`, `files`, `calendar`, `photos`, `tables`, and `_template` for a new tool |
| `synthesizers/go/` | #go, which combines the tools into one workflow: mail in, tasks, files, and events out |
| `shared/broker/` | #hub: the request broker, the registry that reads each client's routes, and the request client tools use |
| `requests/manifest.json` | Every capability #hub knows: its target tool, input schema, and whether it reads or writes |
| `demo/` | The `acme` client and its reset script and end-to-end test |
| `docs/` | How the pieces fit, and how to work on the code with an AI agent |

Start with `docs/topics/hub-capabilities.md` for the hub, `docs/tools.md` for the wrappers, and `AGENTS.md` and `docs/AI.md` for working with an agent.

## Tests

Tests use `unittest` and run from each folder, because modules import their neighbours by name:

```
cd tools/tasks
python -m unittest test_cli
```

The end-to-end demo test runs #go against a temporary copy of the demo:

```
cd demo
python -m unittest test_demo
```

## About this cut

jems-lite is copied from a larger private engine that also has tools for contacts, bookkeeping, forms, identity and permissions, a web app, and connectors for Microsoft 365, Google, PayPal, and Mailchimp. Some code here still carries options for providers that were left out, and some comments refer to tools that are not in this cut. A request for a left-out provider fails with an "unknown connector" error.

## Licence

MIT. See `LICENSE`.
