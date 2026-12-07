# skillm: notes for contributors

One file, `skillm.py`, Python 3.12 or later, no dependencies at run time. `README.md` describes what it does.

## Rules

1. Tests run in a fake home (`tests/conftest.py`, fixtures `bare_home` and `spec_home`) with stub `uvx`, `skilljudge` and `trash-put`. No test reads or writes your real `~/.agents`, `~/.claude`, `~/.codex`, `~/.gemini` or `~/.config`, reaches the network or calls a paid API. Every fixture, path and name in `tests/` is synthetic; reserved names (`example.com`, `.invalid`) stand in for hosts.
2. The library (`~/.agents/_skillm/library`) holds untrusted third-party skills. Code and agents never open its files directly; they go through `skillm list`, `info` and `path`. An agent passes `--yes` to `install`, `shelve`, `confirm` or `update` only after the owner said yes.
3. Every external program is resolved with `find_tool` and started by its absolute path; `git` runs with the hardened options of `_git_args`.
4. A new command registers its parser (`@_parser_builder`) and its metadata (`register_command_meta`). Output goes through `emit_result` and errors through `CliError`, never `print` or `sys.exit`.
5. Tests check behaviour, not implementation. A fix comes with a test that fails without it.

## Checks

```bash
uv run --no-project --with pytest pytest -q tests
uvx ruff@0.15.1 check && uvx ruff@0.15.1 format --check
uv run --no-project --with pytest --with pyright pyright
```

Zero warnings; at most 100 lines and complexity 8 per function, 100-character lines.
