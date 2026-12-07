# skillm

`skillm` is a command-line skill manager that installs, shelves, scans, and audits skills for AI coding agents (Claude Code, Codex, and Antigravity).
Every installed skill puts its name and description into every session of every agent, used or not.
`skillm` assigns each skill to `installed`, `shelved`, or `library`, tracks usage and token cost, and scans third-party skills before any agent loads them.

Status: experimental (version 0.1.0), tested on Linux only.

## Install

```bash
uv tool install git+https://github.com/DamianPala/skillm
```

The `skillm` package on PyPI is a different project; install this one from GitHub as shown.

Remove it with `uv tool uninstall skillm`. Uninstall or unshelve your skills first if you want the links gone; its state stays in `~/.agents/_skillm/` until you delete that folder.

## Quick start

Inspect every skill your agents already load and see its estimated token cost without changing any files:

```bash
skillm list --installed
```

To manage your own local skills without scanners or an API key, register a folder and install one skill:

```bash
skillm add ~/path/to/my-skills
skillm install code-notes
```

## Requirements

- **Core**: Python 3.12+, `git`, and `uv` (for `uv tool install`, while `skillm.py` itself has no Python runtime dependencies).
- **Third-party scanning**: `uvx` (runs `cisco-ai-skill-scanner==2.3.2`) and [`skilljudge`](https://github.com/DamianPala/skilljudge) 0.3.0+ (`uv tool install git+https://github.com/DamianPala/skilljudge`) with `OPENROUTER_API_KEY` set in your environment.
- **Single-file URL downloads**: `curl` (for `skillm add https://.../SKILL.md`).
- **Codex usage on Python 3.12 or 3.13**: `zstdcat` to read compressed `.jsonl.zst` session logs (Python 3.14 reads them natively).
- **Safe folder removal**: `trash-put` from `trash-cli` (used instead of `rm` when removing non-symlink skill folders or library clones).

## Tiers and shelves

`skillm` separates skills into three tiers to keep your agent prompt small:

| Tier | What your agent sees |
|---|---|
| `installed` | Name and description in every session |
| `shelved` | Only its name (and optional short hint) on a generated topic shelf (`shelf-web`, `shelf-writing`), loaded on demand |
| `library` | Nothing (isolated from all agents) |

A shelf is a generated skill installed like any other, so agents can pick shelved skills on their own.
Move a skill onto a topic shelf, bring it back, or inspect all installed tiers:

```bash
skillm shelve web-lookup --shelf web --hint "live web search"
skillm unshelve web-lookup
skillm list --installed
```

On disk, `skillm` writes symlinks into `~/.agents/skills` (Codex and Antigravity) and `~/.claude/skills` when `~/.claude` exists.
It stores its own state, library clones, and vetted copies under `~/.agents/_skillm/`, and links your own repositories under `~/.agents/sources`.
It never writes `~/.codex/skills` or agent settings files, and it sends non-symlink folders to `trash-put` instead of calling `rm`.
To revert, run `skillm uninstall <skill>` or `skillm unshelve <skill>`.
See [the reference manual](docs/reference.md#where-things-live) for the full layout, `--project` installs, and shelf mechanics.

## Third-party skills and scanning

Add third-party repositories or single `.md` skill files to the isolated library with `skillm add`:

```bash
skillm add owner/skills-repo
skillm install release-notes --dry-run
skillm install release-notes --yes
```

Installing or shelving a library skill copies its files into a temporary folder and runs two scans:

1. **Rule scan**: runs the pinned rule-based scanner via `uvx` and fails on medium severity or higher.
2. **Model scan**: `skilljudge` 0.3.0+ reads the skill as text and returns one verdict through OpenRouter.

| Verdict | Result |
|---|---|
| `pass` | Creates a read-only vetted copy and installs or shelves the skill |
| `warn` | Flags concerns and waits for your explicit `--confirm` |
| `block` | Refuses the skill (`--confirm` cannot override it) |
| `incomplete` | Could not judge the whole skill (for example oversize or unreadable) and waits for `--confirm` |

Install folders and shelves point only to the read-only vetted copy, never directly to the git clone.
`skillm update` fetches clones, compares vetted copies against upstream files, and re-scans only skills that changed before swapping the copy.

**Paid commands and confirmation**: `install`, `shelve`, `apply --go`, and `update` run a paid OpenRouter scan (about 0.22 cents per skill) for uncached library skills.
`skillm` never reads `OPENROUTER_API_KEY` itself.
It lets the `skilljudge` subprocess inherit your environment.

Your own local skills never need `--yes`.
For library skills, `install`, `shelve`, `apply --go`, and `confirm` change nothing and spend nothing without `--yes`.
`update` fetches clones first and requires `--yes` when an installed or shelved skill changed.
Without `--yes`, these commands refuse before scanning, list which skills need a paid scan, and exit 1.

Use `--dry-run` to preview changes without scanning or installing (`update --dry-run` still runs `git fetch`).
Pass `--eu` to route model scans to `https://eu.openrouter.ai`.
See [the reference manual](docs/reference.md#scan-gate-and-confirmation) for `--confirm`, `skillm confirm`, stored-scan reuse, and `--force`.

## Dashboard

Run a local web dashboard to inspect skill usage, prompt listing sizes, and health checks:

```bash
skillm dashboard          # serves on 127.0.0.1 with a secret token
skillm dashboard --json   # prints the Review tab rows and usage summary as JSON
```

The page has three tabs: **Review** (Claude Code and Codex usage, cost, and tier moves), **Skills** (all known skills, including the library), and **Health** (`skillm doctor`).
Its header reads the newest session log from Claude Code, Codex, and Antigravity to show how many listing tokens each app loads.

Activating a third-party library skill from the page counts as your confirmation and runs the scan gate (like `install --yes`).
See [the reference manual](docs/reference.md#dashboard-and-usage-tracking) for session readers, `--no-cache`, listing budgets, and batch changes via [skillm apply](docs/reference.md#applying-decisions-from-a-file).

## Limits

- **Tested on Linux only**: macOS and Windows are untested. Where symlinks cannot be created, `skillm` copies the folder with a warning and loses live edits.
- **Shelves work in global scope only**: topic shelves are generated per machine for global scope, not per `--project`.
- **Instruction-file shortcuts need an app that reads them**: apps without instruction files (such as Claude Desktop or ChatGPT desktop) cannot use `$skill-name` under [For agents](#for-agents).
- **No whole-library scan**: `skillm` scans third-party skills only when you install, shelve, or update them, never across the whole library at once.
- **`add` and `remove` print text under `--json`**: both commands output plain text even when `--json` is passed (see [Output and exit codes](docs/reference.md#output-and-exit-codes)).

## Docs

- [Reference manual](docs/reference.md): directory layout, shelf internals, scan-gate confirmation rules, dashboard session readers, and `skillm apply` decisions files.

Run `skillm --help`, `skillm <command> --help`, or `skillm schema [COMMAND]` to inspect every command, flag, exit code, and JSON output contract.

## For agents

Add these two lines to your agent's global instruction file (such as `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, or your agent's equivalent).
They enable explicit `$skill-name` lookups for installed or shelved skills and stop agents from passing `--yes` without your approval:

```markdown
- `$skill-name` → run `skillm path skill-name` and load `SKILL.md` from the folder it prints
- never pass `--yes` to `skillm` before the owner says yes in this conversation
```

## Contributing

Solo project, best effort, no response-time promise. Built with AI coding agents under my direction. Pull requests for bug fixes are welcome (see [AGENTS.md](AGENTS.md)). Open an issue first for anything larger.

In a bug report include the command, its `--verbose` output, your OS and Python version, with paths redacted.

## Security and privacy

Report security issues through GitHub's private vulnerability reporting on this repository. `skillm` collects no telemetry, and `skillm dashboard` serves only `127.0.0.1` with a per-run token (requests without it get 403). Data leaves your machine only in these cases:

- **Git remotes** (`skillm add`, `skillm update`): `git clone` and `git fetch` contact GitHub or the HTTPS/SSH remote you pass (no hooks, no submodules).
- **Single-file URLs** (`skillm add`): `curl` downloads the HTTP/HTTPS `.md` file you pass (up to 1 MiB, no redirects).
- **PyPI via `uvx`** (rule scan): `uvx` fetches `cisco-ai-skill-scanner==2.3.2` when not cached.
- **OpenRouter via `skilljudge`** (model scan): sends third-party skill text to `https://openrouter.ai` (or `https://eu.openrouter.ai` with `--eu`) under your `OPENROUTER_API_KEY` (about 0.22 cents per skill).

## License

Licensed under the [MIT License](LICENSE).
