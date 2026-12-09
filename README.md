# skillm

See which agent skills you use and what each one costs in every session, then shelve or remove the rest from a local dashboard.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/dashboard-review-dark.png">
  <img alt="skillm dashboard, Review tab: listing tokens per app with Claude Code at 94 % of its budget, three topic shelves, and a table of skills with tier buttons, a suggested tier, uses in Claude Code and Codex, last use, state and estimated tokens" src="docs/images/dashboard-review-light.png">
</picture>

`skillm` is a command-line skill manager with a local web dashboard for Claude Code, Codex, and Antigravity.
Status: experimental (version 0.2.0), tested on Linux only.

## Why it exists

Every installed skill puts its name and description into every session of every agent, used or not.
Claude Code's listing budget is 30 000 characters by default (about 7 500 tokens), and it cuts the entries past it.
`skillm` shows what each app loads, counts which skills Claude Code and Codex call, and puts each skill in one of three tiers:

| Tier | What your agent sees |
|---|---|
| `installed` | Name and description in every session |
| `shelved` | Only its name (and an optional short hint) on a generated topic shelf such as `shelf-writing`, loaded on demand |
| `library` | Nothing (isolated from all agents) |

A shelf is a generated skill installed like any other, so agents can still pick shelved skills on their own.

## Install

### 1. Install the tool

```bash
uv tool install git+https://github.com/DamianPala/skillm
```

The `skillm` package on PyPI is a different project; install this one from GitHub as shown.

### 2. For agents

Add these two lines to your agent's global instruction file (such as `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, or your agent's equivalent):

```markdown
- `$skill-name` → run `skillm path skill-name` and load `SKILL.md` from the folder it prints
- never pass `--yes` to `skillm` before the owner says yes in this conversation
```

The first line lets you call any installed or shelved skill by name, and the second tells agents not to approve installs or paid scans for you.
This works in Claude Code and Codex only (see [Limits](#limits)).

## Quick start

List the skills your agents already load, register a folder of your own skills and install one, then open the dashboard:

```bash
skillm list --installed          # estimated token cost of each; changes no files
skillm add ~/path/to/my-skills   # your own skills need no scanner or API key
skillm install code-notes
skillm dashboard
```

The dashboard serves the page on `127.0.0.1` and prints its address with a per-run secret token.
Your skill folders stay as they are until you click a tier or fix button, and **Done** in the page or `Ctrl+C` stops the server.

## The dashboard

The header shows how many listing tokens Claude Code, Codex, and Antigravity load, read from each app's newest session.
Each line splits skills installed by `skillm`, shelves, and entries it does not manage, and Claude Code's line adds its budget with a warning from 90 %.

- **Review**: one row per skill with its uses in Claude Code and Codex (Antigravity usage is not counted), last use, state, estimated tokens, a suggested tier, and your note. Tier buttons move a skill, with an undo.
- **Skills**: every known skill, library included, with its source, last scan result, vetted copy, and tokens idle and active.
- **Health**: the problems `skillm doctor` finds, with a fix button where one exists.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/dashboard-health-dark.png">
  <img alt="Health tab with one problem, a broken link in ~/.claude/skills, an Uninstall button and the matching skillm uninstall command" src="docs/images/dashboard-health-light.png">
</picture>

The suggestion follows the state: `active` (used in the last 90 days) stays installed, `dormant` (used before that) goes to `shelved`, and `unused` (never used) goes to `library`.
A skill installed in the last 7 days is `new` and gets no suggestion.

See [the reference manual](docs/reference.md#dashboard-and-usage-tracking) for session readers, the usage cache, the listing budget, and `--json` output.

## Safety model

Third-party skills are untrusted, so `skillm add owner/repo` clones them into a library under `~/.agents/_skillm/` that no agent reads.
Installing or shelving a library skill copies its files to a temporary folder and runs two scans:

1. **Rule scan**: the pinned `cisco-ai-skill-scanner` via `uvx`, failing on medium severity or higher.
2. **Model scan**: `skilljudge` 0.3.0+ reads the skill as text and returns one verdict through OpenRouter.

| Verdict | Result |
|---|---|
| `pass` | Creates a read-only vetted copy and installs or shelves the skill |
| `warn` | Shows the concerns and waits for your explicit `--confirm` |
| `block` | Refuses the skill (`--confirm` cannot override it) |
| `incomplete` | Could not judge the whole skill (for example oversize or unreadable) and waits for `--confirm` |

Install folders and shelves point only to the vetted copy, never to the git clone.
`skillm update` fetches clones and re-scans only the skills whose files changed before it swaps the copy.

Nothing third-party is installed and no scan is paid without your yes.
For library skills, `install`, `shelve`, `apply --go`, and `confirm` need `--yes`, and so does `update` when an installed or shelved skill changed.
A click in the dashboard counts as that yes.
`install`, `shelve`, `apply --go`, and `update` run a paid Claude Haiku 5.5 scan through OpenRouter for uncached library skills (about 0.22 US cents per skill).
See [scan costs and size limits](docs/reference.md#model-scan-cost-and-size-limits) for measured costs and when an oversize result can still incur a charge.
`--dry-run` previews a change without scanning, and `--eu` sends model scans to `https://eu.openrouter.ai`.

```bash
skillm add owner/skills-repo
skillm install release-notes --dry-run
skillm install release-notes --yes
```

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/dashboard-skills-dark.png">
  <img alt="Skills tab filtered to six third-party skills: two with a pass verdict and a vetted copy, one warn with its findings and Confirm and go on button, one block with its findings and no tier buttons, two not scanned yet" src="docs/images/dashboard-skills-light.png">
</picture>

See [the reference manual](docs/reference.md#scan-gate-and-confirmation) for `--confirm`, `skillm confirm`, stored-scan reuse, `--force`, and the exact `--yes` rules.

## Commands

| Command | What it does |
|---|---|
| `skillm dashboard` | Serve the dashboard on `127.0.0.1` |
| `skillm list [--installed]` | List skills, or only the installed ones |
| `skillm add SOURCE` / `remove NAME` | Add a local folder, git repository, or `.md` URL; remove a library entry |
| `skillm install SKILL` / `uninstall SKILL` | Install or uninstall (global by default, `--project` for the repository root) |
| `skillm shelve SKILL --shelf TOPIC` / `unshelve SKILL` | Move a skill onto a topic shelf or take it off |
| `skillm update [NAME]` | Fetch library clones and re-scan changed skills |
| `skillm apply FILE [--go]` | Show, or with `--go` make, the tier changes in a decisions file |
| `skillm doctor` | Report problems with skills and folders |

On disk, `skillm` writes symlinks into `~/.agents/skills` (Codex and Antigravity) and into `~/.claude/skills` when `~/.claude` exists.
It never writes `~/.codex/skills` or agent settings files.
Removed folders go to the system trash through Send2Trash (Linux, macOS, and Windows), while removed links are just deleted and come back when you reinstall.

Run `skillm --help`, `skillm <command> --help`, or `skillm schema [COMMAND]` for every command, flag, exit code, and JSON contract.
The [reference manual](docs/reference.md) covers the directory layout, shelf internals, and [skillm apply](docs/reference.md#applying-decisions-from-a-file) decisions files.

## Requirements

- **Core**: Python 3.12+, `git`, and `uv` (`uv tool install` brings the pinned `click`, `rich`, and `Send2Trash` dependencies).
- **Third-party scanning**: `uvx` (runs `cisco-ai-skill-scanner==2.3.2`) and [`skilljudge`](https://github.com/DamianPala/skilljudge) 0.3.0+ (`uv tool install git+https://github.com/DamianPala/skilljudge`) with `OPENROUTER_API_KEY` set in your environment.
- **Codex usage on Python 3.12 or 3.13**: `zstdcat` to read compressed `.jsonl.zst` session logs (Python 3.14 reads them natively).

## Limits

- **Tested on Linux only**: macOS and Windows are untested. Where symlinks cannot be created, `skillm` copies the folder with a warning and loses live edits.
- **Instruction-file shortcuts need Claude Code or Codex**: `$skill-name` works only in apps that read your global instruction file and can run shell commands: Claude Code (terminal or desktop Code tab) and Codex (CLI or app). Chat-style apps and Cowork do not read those files, so use the skill upload or account settings there.
- **Shelves work in global scope only**: topic shelves are generated per machine for global scope, not per `--project`.
- **No whole-library scan**: `skillm` scans third-party skills only when you install, shelve, or update them, never across the whole library at once.

## Privacy and security

`skillm` collects no telemetry, and `skillm dashboard` serves only `127.0.0.1` with a per-run token (requests without it get 403).
`skillm` never reads `OPENROUTER_API_KEY` itself: the `skilljudge` subprocess inherits it from your environment.
Data leaves your machine only in these cases:

- **Git remotes** (`skillm add`, `skillm update`): `git clone` and `git fetch` contact GitHub or the HTTPS/SSH remote you pass (no hooks, no submodules).
- **Single-file URLs** (`skillm add`): `skillm` downloads the HTTP/HTTPS `.md` file you pass (up to 1 MiB in 60 seconds, no redirects).
- **PyPI via `uvx`** (rule scan): `uvx` fetches `cisco-ai-skill-scanner==2.3.2` when not cached.
- **OpenRouter via `skilljudge`** (model scan, only when you start one): sends third-party skill text to `https://openrouter.ai` (or `https://eu.openrouter.ai` with `--eu`) under your `OPENROUTER_API_KEY`.

Report security issues through GitHub's private vulnerability reporting on this repository.

## Contributing

Solo project, best effort, no response-time promise. Built with AI coding agents under my direction.
Pull requests for bug fixes are welcome (see [AGENTS.md](AGENTS.md)), and anything larger starts with an issue.
In a bug report include the command, its `--verbose` output, your OS and Python version, with paths redacted.

## License

Licensed under the [MIT License](LICENSE).
