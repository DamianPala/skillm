# skillm

One-file skill manager for coding agents (`skillm.py`, Python 3.12+, no run-time dependencies). Tiers, shelves, the scan gate for third-party skills, a local dashboard. `README.md` is the user guide; the spec is `SPEC.md` (gitignored, kept in the capsule's `trunk/`).

## Rules for working in this repo

1. The spec and the CLI Design Standard 0.2.0-draft.12 bind the behaviour; a change to either needs the owner's word. Where code and an instruction file disagree and the tests pass, the code wins; report the stale text.
2. Never run the `skillm` on PATH and never read or write the real `~/.agents`, `~/.claude`, `~/.codex` or `~/.config`. Tests run in the fake home of `tests/conftest.py` (`bare_home`, `spec_home`) with stub `uvx`, `skilljudge` and `trash-put`. No test reaches the network or a paid API. Every fixture, path and name in `tests/` is synthetic; reserved names (`example.com`, `.invalid`) stand in for hosts.
3. The library (`~/.agents/_skillm/library`) holds untrusted third-party skills. Never open its files; reach them through `skillm list`, `info` and `path`. `install`, `shelve`, `confirm` and `update` of such a skill need the owner's yes before `--yes`; never pass `--yes` on your own.
4. Every `git` call goes through `find_tool("git")` with the hardened options of `_git_args`; every scanner is started by its absolute path. No code calls a program by a bare name (`find_tool` resolves each one).
5. New commands register their parser (`@_parser_builder`) and their metadata (`register_command_meta`) in their own section block. Output goes through `emit_result` and errors through `CliError`, never `print` or `sys.exit`.

## Checks

```bash
uv run --no-project --with pytest pytest -q tests
uv run --no-project --with pytest pytest -q tests --basetemp=/var/tmp/skillm-btrfs   # a non-tmpfs filesystem
ruff check && ruff format --check
uv run --no-project --with pytest --with pyright pyright
```

Zero warnings; at most 100 lines and complexity 8 per function, 100-character lines. Tests are behaviour tests and carry the requirement ID they cover.
