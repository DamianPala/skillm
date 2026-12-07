# skillm

A skill manager for coding agents (Claude Code, Codex, Antigravity).
Every installed skill puts its name and description into every session of every agent, used or not.
`skillm` gives each skill one of three tiers, shows what each tier costs and how often each skill is used, and checks third-party skills before they reach an agent.

Python 3.12 or later, one file, no dependencies at run time.
Linux and macOS use symlinks; where a link cannot be made, the folder is copied and a warning says so.

## Install

```bash
git clone <this repository> ~/path/to/skillm
ln -s ~/path/to/skillm/skillm.py ~/.local/bin/skillm
skillm --help
```

Scanning third-party skills needs `uvx` (for the rule-based scanner) and the separate `skilljudge` tool with an `OPENROUTER_API_KEY` in your environment (see [Cost](#cost)).
`skillm` never reads that key; `skilljudge` does.
Applying decisions and removing sources need `trash-put`, because a real folder goes to the trash, never to `rm`.

## Where things live

| Place | What it holds |
|---|---|
| `~/.agents/sources` | links to your own skill repositories and single skills (`--skills-dir` overrides it) |
| `~/.agents/_skillm/library` | third-party clones and downloaded skills; its files are untrusted and no agent loads them |
| `~/.agents/_skillm/vetted` | the read-only vetted copy of each installed or shelved third-party skill |
| `~/.agents/_skillm/rescued` | copy-only skills that `apply` or the dashboard took out of an install folder; they count as yours |
| `~/.agents/_skillm/shelf` | one link per shelved skill |
| `~/.agents/_skillm/` | also the lock file, the shelf state, the action log, the dashboard's notes and the usage cache |
| `~/.claude/skills` (or `$CLAUDE_CONFIG_DIR/skills`) | install folder of Claude Code |
| `~/.agents/skills` | the shared install folder that Codex and Antigravity both read |

An **install folder** is a folder a harness lists skills from.
`skillm` writes the Claude Code folder when its parent exists, and the shared folder.
It never writes `~/.codex/skills`, and it writes no harness settings file or instruction file.
`--project` writes the project root's `.claude/skills` and `.agents/skills` instead.

## Library, scanned copy, vetted copy

Your own skills are linked from their repository: `skillm add ./my-skills`, then `skillm install my-skill`.

Third-party skills come into the library (`skillm add owner/repo`, a git URL, or a URL ending in `.md` for a single skill) and do nothing there.
Installing or shelving one makes a **scanned copy**: the skill's files at the clone's checked-out commit, written to a private temporary folder.
Both scans read that folder.
A copy that passes, or that you confirmed, becomes the **vetted copy**: read-only, recorded in the lock file with a hash of its files.
Install folders and shelves point at the vetted copy, never at the clone, so a `git pull` in the clone, by hand or by another tool, changes nothing an agent loads.
`skillm update` fetches the clones, compares each installed or shelved skill's vetted copy with the clone's new files, and re-scans only what changed before it swaps the copy.

`update` also refuses a clone whose own git config holds any key a plain clone does not have, and one that borrows objects through `alternates`.

## Tiers and shelves

| Tier | What the model sees |
|---|---|
| `installed` | the skill's name and description in every session |
| `shelved` | only its name, on a topic shelf you name (`shelf-web`, `shelf-writing`); the model reads the skill's `SKILL.md` when a task fits |
| `library` | nothing |

```bash
skillm shelve good-research --shelf web --hint "research with live search"
skillm unshelve good-research
skillm list --installed          # tier, shelf, install folders and cost of every entry
```

A shelf is a generated skill, one per topic, installed like any other.
In Claude Code the shelf has the model call it with the skill's name, so Claude Code counts the use; in Codex and Antigravity it tells the model to read the file directly.
Shelves exist only in global scope and are generated per machine.

Cost is an estimate: the idle cost is the characters of `- <name>` plus the description divided by 4, the active cost the characters of `SKILL.md` divided by 4.

## The scan gate, `--yes` and `--confirm`

A third-party skill passes two scans before it is installed or shelved:

1. the rule-based scanner (`uvx --from cisco-ai-skill-scanner==2.3.2 skill-scanner scan`), and
2. `skilljudge`, which has a model read the files as text and gives one verdict.

| Verdict | Result |
|---|---|
| `pass` | installs |
| `warn` | the model flagged something; waits for you |
| `block` | the model found an attack; refused, and no confirmation helps |
| `incomplete` | the model could not judge the whole skill (an unreadable file, a link out of the repository, a skill too large, a refusal); waits for you |

A model call that failed gives no verdict: nothing is stored and you retry.
Results are stored with a hash of the files the scan saw, so a skill is scanned again only when its files change (or, for a result other than `pass`, when `skilljudge` changes).
No command scans the whole library.

`install`, `shelve` and `confirm` of a library skill, `apply --go` when its plan installs or shelves one, and `update` when a vetted copy needs a new scan, change nothing without `--yes`.
Without it they say what they would do, which skills need a paid scan, and that the owner must say yes; they exit 1.
An agent must not pass `--yes` before you say yes in the conversation.

A `warn` or `incomplete` result leaves the skill out and prints the command that repeats the run with `--confirm --yes`.
`skillm confirm <skill> <id> --yes` stores your confirmation for that result and `install --confirm --yes` does the same in the same run; `--confirm` never confirms a result the run has just made or a `block`.
You can run it in a terminal or tell an agent in any agent app to run it.

`$skill-name` lookups never scan: `skillm path <skill>` prints a third-party skill's folder only after you installed or shelved it, and otherwise says why and which command fixes it.

## Cost

Each model scan is a paid OpenRouter call with Haiku 5.5 under your own key.
It costs about 0,22 cent per skill on the benchmark of single-file skills (2,9985 USD over 1 384 MaliciousSkillBench skills, `skilljudge` run `v0-test`, 2026-12-04), and a median of 0,26 cent, at most 2,2 cent, on the author's 31 multi-file skills (0,1538 USD, run `v0.2-own`, 2026-12-04).
A skill too large for one scan gives `incomplete` instead of a larger bill.
The skill's text goes to OpenRouter's global endpoint; `--eu` on `install`, `shelve`, `apply` or `update` uses `https://eu.openrouter.ai`.
The rule-based scanner and everything else is free.

## Dashboard

```bash
skillm dashboard          # serves the page on 127.0.0.1 and prints its address with a secret token
skillm dashboard --json   # the Review tab's rows as JSON; serves nothing
skillm dashboard --no-cache   # read every session file again instead of using the usage cache
```

The page listens on your machine only, and a request without the token gets 403.
Its **Review** tab has one row per skill in an install folder or on a shelf, with its usage in Claude Code and Codex sessions, how recently it was used, its cost and who installed it; one click moves a skill to another tier and makes the change at once.
Its **Skills** tab lists every skill `skillm` knows, the library included, and brings a library skill in with the same click, after the scans and, for a flagged one, your confirm on the page.
Its **Health** tab shows what `skillm doctor` reports.
The header has one line per app (Claude Code, Codex, Antigravity) with the size of the skill listing that app loaded, in estimated tokens (characters divided by 4).
`skillm` reads it from the app's own newest session log, never the whole history: the `skill_listing` entry of Claude Code's newest transcript, the "Available skills" catalog of Codex's newest session, and the "Available skills:" list in Antigravity's newest conversation database (opened read-only, nothing else read from it).
Each line splits the skills `skillm` installed and its shelves from the entries it does not manage, names the session and its time, and has a refresh control; an app with no session yet says so.
Claude Code's line is a bar against its listing budget (30 000 characters per 1 % of `skillListingBudgetFraction` in its settings, 1 % when unset) and warns from 90 %, since entries past the budget get cut.
When `uninstall`, a `library` decision in `apply` or a move to `library` on the page would remove the last link to an own skill whose folder lies outside the sources folder, `skillm` first links that folder into the sources folder, as `add FOLDER` does, and says so; if that link cannot be made it changes nothing and shows the error.
Above the skill table on Review and Skills sits a table of the topic shelves with their skills and description lengths, and both tabs can filter by shelf.
Reading thousands of session logs takes a while the first time.
`skillm` keeps what it took from each file in `~/.agents/_skillm/usage-cache.json` (owner-only, safe to delete) and reads again only the files that changed, so later loads take seconds.
While a tab builds its data the page, and a terminal for `dashboard` and `dashboard --json`, say how far it is, such as "Reading sessions: 4 200 of 13 377".
Every tab's data is also available as JSON (`dashboard --json`, `list --json`, `doctor --json`), so an agent sees what you see.

## Applying decisions from a file

```bash
skillm apply decisions.json        # prints the plan, changes nothing
skillm apply decisions.json --go   # makes the changes
```

The file is a JSON object whose `skills` member maps a skill name to `{"decision": "installed" | "shelved" | "library", "shelf": "<topic>"}`; `shelf` is needed for `shelved`.
The plan is worked out from the install folders at run time, so running the same file again plans nothing.
A real folder goes to the trash by `trash-put`, and a copy-only skill is copied to the rescued folder first.

## Agent setup

Put these two lines in your global agent instruction file (for example `~/.claude/CLAUDE.md` or `~/.codex/AGENTS.md`):

```markdown
- `$skill-name` → run `skillm path skill-name` and load `SKILL.md` from the folder it prints
- never pass `--yes` to `skillm` before the owner says yes in this conversation
```

Agent apps that read no instruction file, such as Claude Desktop or ChatGPT desktop, do not learn the lookup.

## Command reference

```bash
skillm path SKILL                    # the skill's folder, one line; never scans
skillm list [QUERY]                  # every skill with its tier, cost and scan result
skillm list --installed              # what is in the install folders and on the shelves
skillm info SKILL                    # details, with a library skill's scan result
skillm install SKILL [...]           # --project, --from REPO, --yes, --confirm, --eu, --force
skillm uninstall SKILL [...]       # an own skill linked from outside the sources folder is first linked there
skillm confirm SKILL [ID] --yes
skillm shelve SKILL --shelf TOPIC    # --hint, --about, --from, --yes, --confirm
skillm unshelve SKILL
skillm add SOURCE                    # a folder, owner/repo, a git URL or a .md URL
skillm remove NAME                   # refused while one of its skills is installed or shelved
skillm update [NAME]                 # --dry-run first shows what would change
skillm apply FILE [--go]
skillm doctor                        # broken links, missing frontmatter, failed hash checks
skillm dashboard
skillm schema [COMMAND]              # JSON contract of every command
```

Every command takes `--json`, `--dry-run` and `--yes`; `add` and `remove` are outside the standard's conformance claim for now and print text under `--json`.
Output is text at a terminal and JSON when stdout is not a terminal, except `path`, which prints its one line; `--json` asks for JSON at a terminal.
An error is one JSON object on the last stderr line when `--json` is set or stderr is not a terminal.
Exit codes: 0 success, 1 failure, 2 usage error.
`skillm` follows the CLI Design Standard 0.2.0-draft.12; `skillm schema` states the claim and lists every command's inputs and outputs.

## Creating skills

See [creating-skills.md](creating-skills.md) for a guide on writing effective skills.
