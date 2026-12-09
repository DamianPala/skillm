# skillm reference manual

This manual covers usage details that `skillm --help` and `skillm schema` do not print.
It documents the directory layout, shelf internals, scan-gate rules, dashboard session readers, and batch `apply` files.

Run `skillm --help`, `skillm <command> --help`, or `skillm schema [COMMAND]` for the full list of commands, flags, exit codes, and JSON schemas.

## Where things live

| Place | What it holds |
|---|---|
| `~/.agents/sources` | Links to your own skill repositories and single skills (`--skills-dir` overrides it) |
| `~/.agents/_skillm/library` | Third-party git clones and downloaded `.md` skills (untrusted, never loaded by agents) |
| `~/.agents/_skillm/vetted` | Read-only vetted copy of each installed or shelved third-party skill |
| `~/.agents/_skillm/rescued` | Copy-only skills moved out of an install folder by `apply` or the dashboard (counted as yours) |
| `~/.agents/_skillm/shelf` | One symlink per shelved skill |
| `~/.agents/_skillm/` | Also stores `lock.json`, `shelves.json`, `actions.jsonl`, `notes.json`, and `usage-cache.json` |
| `~/.claude/skills` | Global install folder for Claude Code (`$CLAUDE_CONFIG_DIR/skills` overrides it) |
| `~/.agents/skills` | Shared global install folder read by Codex and Antigravity |

An install folder is a directory where a coding agent looks for skills.
In global scope, `skillm` writes `~/.agents/skills` and writes `~/.claude/skills` when its parent folder exists.
It never writes `~/.codex/skills`, and it never edits harness settings or instruction files.

Use `--project` inside a git repository to write `.claude/skills` and `.agents/skills` at the project root instead.
Use `--agent NAME` on `install` or `uninstall` to also manage one extra harness folder (`augment`, `copilot`, `cursor`, `gemini-cli`, `goose`, `kiro`, `opencode`, `roo`, or `windsurf`).

Suppose `uninstall`, `apply`, or the dashboard removes the last link to an own skill outside `~/.agents/sources`.
In that case, `skillm` links that folder into `~/.agents/sources` first.
If that link cannot be created, `skillm` changes nothing and reports an error.

Removed folders go to the system trash through Send2Trash: freedesktop trash on Linux, Trash on macOS, and the Recycle Bin on Windows.
Removed links are deleted directly.
Reinstalling recreates links only in install folders that `skillm` writes to.
`skillm` does not recreate leftover links removed from other folders such as `~/.codex/skills`.
To revert a change, run `skillm uninstall <skill>` or `skillm unshelve <skill>`.

Remove `skillm` itself with `uv tool uninstall skillm`.
Uninstall or unshelve your skills first if you want the links gone.
Its state stays in `~/.agents/_skillm/` until you delete that folder.

## Library, scanned copy, and vetted copy

Your own skills are linked directly from their local folder (`skillm add ~/path/to/my-skills`, then `skillm install code-notes`).
Third-party skills come from `owner/repo` (cloned from GitHub over HTTPS), an HTTPS or SSH git URL, or an HTTP/HTTPS URL ending in `.md`.
Nothing in `~/.agents/_skillm/library` is ever exposed to an agent.

Installing or shelving a library skill creates a **scanned copy** in a private temporary folder from the clone's checked-out commit.
Both scanners read only that copy.
A copy that passes (or that you confirm) becomes the read-only **vetted copy** under `~/.agents/_skillm/vetted`, recorded in `lock.json` with a hash of its files.
Install folders and shelves always point to the vetted copy, so a manual `git pull` inside the library clone changes nothing an agent loads.

`skillm` downloads single-file HTTP/HTTPS `.md` URLs itself with a 60-second deadline and a 1 MiB size cap.
Redirects are never followed.
Instead, `skillm` fails and prints the redirect target so you can add it directly.
`skillm` checks that the host resolves to public IP addresses before every download and pins direct connections to those addresses.
When an HTTP proxy applies (`http_proxy`, `https_proxy`, or `all_proxy`, subject to `no_proxy`), the proxy resolves the host independently.

`skillm update` fetches git library clones with hooks, submodules, tags, and `file`/`ext` protocols disabled.
It refuses any clone whose `.git` is a link or gitfile, or whose config holds unexpected keys.
It also refuses clones using `alternates`, `commondir`, replace refs, or promisor packs.
Changed skills are re-scanned before their vetted copy is replaced.

## Shelves and token estimates

A topic shelf is a generated skill named `shelf-<topic>`, installed in global scope like any other skill.
In Claude Code, the shelf instructs the model to invoke the shelf skill with the target skill's name as an argument.
In Codex and Antigravity, the shelf instructs the model to read `~/.agents/_skillm/shelf/[name]/SKILL.md` directly.

Use `--hint TEXT` on `shelve` to add a short note after a skill's name on the shelf, and `--about TEXT` to customize the shelf's lead sentence.
Each shelf description is capped at 1 024 characters.
If adding a skill would exceed that limit, `skillm` refuses the change and asks you to pick another topic or shorten hints.

Token counts are character-based estimates divided by 4:

- **Idle cost**: characters of `- <name>` plus the skill's description, divided by 4.
- **Active cost**: characters of `SKILL.md` divided by 4 (reads up to 1 MiB and estimates larger files from byte size).

## Scan gate and confirmation

Every third-party skill passes two gates unless you pass `--force` (which skips both scans while still copying the files into a vetted copy):

1. **Rule scan**: runs `uvx --from cisco-ai-skill-scanner==2.3.2 skill-scanner scan <folder> --fail-on-severity medium --format summary`. Any finding of medium severity or higher blocks the skill.
2. **Model scan**: runs `skilljudge hash <folder>` locally and `skilljudge scan <folder> --json` (adding `--base-url https://eu.openrouter.ai` with `--eu`).

`skilljudge` returns one of four verdicts: `pass`, `warn`, `block`, or `incomplete`.
Storable `incomplete` reasons are `oversize`, `symlink_outside`, `nested_git`, `unreadable`, `missing_skill_md`, and `refusal`.
If a scanner call fails or returns unusable output, nothing is stored and you can retry.

Scan results are stored in `lock.json` with hashes of the scanned files.
A stored `pass` is reused as long as the skill's files do not change.
A stored `warn`, `block`, or `incomplete` result is reused while both the skill's files and `skilljudge` (version and prompt hash) stay unchanged.
No command scans the entire library at once.

Your own local skills never need `--yes`.
For library skills, `install`, `shelve`, `apply --go`, and `confirm` change nothing and spend nothing without `--yes`.
`update` fetches clones first and requires `--yes` when an installed or shelved skill changed.
Without `--yes`, these commands refuse before scanning, list which skills need a paid scan, and exit 1.
Use `--dry-run` to preview changes without scanning or installing (`update --dry-run` still runs `git fetch`).

When a scan ends with `warn` or `incomplete`, `skillm` leaves the skill out and prints a result ID.
You can confirm that stored result in two ways:

```bash
skillm confirm release-notes <result-id> --yes
skillm install release-notes --confirm --yes
```

Use `--confirm=<result-id>` on `install` or `shelve` to confirm only a specific stored result.
`--confirm` never confirms a `block` verdict or a result created in the same run.
`skillm path <skill>` never scans and prints a third-party skill's path only after it has been installed or shelved.

### Model scan cost and size limits

The default `haiku3` arm makes three passes with Claude Haiku 5.5 via OpenRouter.
In [skilljudge's measurement on 31 multi-file skills](https://github.com/DamianPala/skilljudge#what-leaves-the-machine), the median was 0.26 US cents and the highest observed cost was 2.2 US cents per skill.

By default, skilljudge caps input at 500 files, 200,000 bytes per file and 1,000,000 bytes total.
It skips content over the file or byte limits and can still send the remaining text, so an `incomplete` verdict can incur a charge.
If the largest rendered Haiku request, including the prompt and formatting, exceeds 240,000 characters, the arm returns `incomplete` with reason `oversize` before making a model call.

## Dashboard and usage tracking

`skillm dashboard` binds an HTTP server to `127.0.0.1` on a random free port and prints a URL containing a per-run secret token.
Every request must match the printed `Host` header and include the token, or the server returns 403.
`GET` requests may pass the token in the URL query or `X-Skillm-Token`, while `POST` requests require the header.
Click **Done** on the page or press `Ctrl+C` in the terminal to stop the server.
Activating a third-party library skill from the page counts as your confirmation and runs the scan gate, like `install --yes`.

The header shows one listing-size line per app (Claude Code, Codex, and Antigravity) in estimated tokens.
It checks up to 40 newest files per app and reads only the newest session that holds a listing:

- **Claude Code**: reads the `skill_listing` attachment from the newest transcript under `~/.claude/projects/*/*.jsonl` (or `$CLAUDE_CONFIG_DIR`).
- **Codex**: reads the `### Available skills` catalog in the first 30 lines of the newest `.jsonl` or `.jsonl.zst` session under `~/.codex/sessions/` (or `$CODEX_HOME`). On Python 3.12 or 3.13, `.zst` files require `zstdcat` on `PATH` (Python 3.14 reads `.zst` natively).
- **Antigravity**: reads the `Available skills:` block from the newest conversation database under `~/.gemini/antigravity-cli/conversations`, opened read-only.

Each listing line separates skills installed by `skillm`, generated shelves, and unmanaged entries.
Claude Code's line also shows a bar against its listing budget and warns from 90 %.
The budget is 30 000 characters per 1 % of `skillListingBudgetFraction` in Claude Code's `settings.json` (default 1 %).

For the **Review** tab, `skillm` counts skill usage across Claude Code transcripts and Codex sessions.
Extracted counts are cached in `~/.agents/_skillm/usage-cache.json` (mode `0600`, safe to delete) keyed by file path, size, and modification time.
Pass `--no-cache` to re-read every session file from scratch.
The **Review**, **Skills**, and **Health** tabs correspond to `skillm dashboard --json`, `skillm list --json`, and `skillm doctor --json`.

## Applying decisions from a file

Use `skillm apply` to reconcile installed, shelved, and library tiers from a JSON file:

```bash
skillm apply decisions.json
skillm apply decisions.json --go --yes
```

Without `--go`, `skillm apply` prints the planned changes and modifies nothing.
The plan is computed from the current install folders, so running the same file twice plans nothing the second time.

The JSON file holds a `skills` object mapping each skill name to a target tier:

```json
{
  "skills": {
    "code-notes": {"decision": "installed"},
    "web-lookup": {"decision": "shelved", "shelf": "web"},
    "old-helper": {"decision": "library"}
  }
}
```

`decision` must be `installed`, `shelved`, or `library`.
A `shelved` entry requires `shelf`.
An entry may also include an optional absolute `folder` path.
Sometimes `--go` removes a real folder with no source repository behind it (a copy-only skill).
`skillm` copies it to `~/.agents/_skillm/rescued` first, then sends the original to the system trash through Send2Trash: freedesktop trash on Linux, Trash on macOS, and the Recycle Bin on Windows.
Links are removed directly, while folders and files go to the system trash.
Reinstalling recreates links only in install folders that `skillm` writes to.

## Output and exit codes

Most commands print human-readable text at a terminal and JSON when stdout is not a terminal.
Pass `--json` to request JSON output at a terminal.
Three commands behave differently:

- **`path`**: prints one folder path on TTY and non-TTY stdout, and returns a JSON object when `--json` is passed.
- **`dashboard`**: serves the web page and prints its address on TTY and non-TTY stdout, and prints Review JSON only when `--json` is passed.
- **`schema`**: always prints JSON, even at a terminal.

Mutation results include a boolean `changed`. A successful `--dry-run` returns `changed: false`, a `targets` array and `requires_confirmation`, which says whether execution without `--yes` would stop for confirmation.

- **`install`** lists install paths, shelf entries to remove and the library skills named by the confirmation gate.
- **`uninstall`** lists links to remove or keep in sources and vetted copies that would be released.
- **`confirm`** lists the stored result awaiting confirmation.
- **`shelve`** lists affected shelf entries, links and any library confirmation target.
- **`unshelve`** lists the shelf entry, its link and any vetted copies that would be released.
- **`update`** lists clones to move and the skills named by the confirmation gate.
- **`apply --go`** lists the planned changes and any library confirmation targets.
- **`add`** lists the path of the source link or library folder it would create or replace.
- **`remove`** lists the path it would send to trash, the vetted copy paths it would remove, and the lock keys it would drop.

`add --json` reports the original `source`, its `kind` (`local`, `git`, or `url`), the `entry` (name and absolute path), and the `skills` found after execution.
When `--force` replaces an entry, `replaced` gives its name and path.
The preview omits `skills` and performs no network or DNS requests.
Adding an existing entry without `--force` fails.

`remove --json` reports the `entry` (name and absolute path), `trashed` paths, `vetted_copies` paths, and `lock_entries` keys.
In a preview these fields describe the planned removal.
If an installed or shelved skill blocks removal, both modes exit with code `1` and list the skills under `error.context.skills_in_use`.
Both commands report `requires_confirmation: false` on successful previews.

When stdout gets JSON (`--json`, or a JSON default with stdout not a terminal) or stderr is not a terminal, errors are written as one JSON object on the last line of stderr.
If `add` or `remove` fails after completing one of its reported changes, `error.context.completed` lists the affected paths and lock keys using the same identifiers as the result.
For example, if `add --force` sends the old entry to trash and the download then fails, the list contains the path of the old entry.
A failure before any effect omits `completed`.

Exit codes are `0` for success, `1` for failure (including `doctor` finding problems or a missing `--yes`), and `2` for usage errors.

## Shell completion

Click provides shell completion. For Bash, add `eval "$(_SKILLM_COMPLETE=bash_source skillm)"` to your startup file.
For Zsh, add `eval "$(_SKILLM_COMPLETE=zsh_source skillm)"` to your startup file.
For Fish, save `_SKILLM_COMPLETE=fish_source skillm | source` in `~/.config/fish/completions/skillm.fish`.
