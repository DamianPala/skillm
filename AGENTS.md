# skillm: notes for contributors

`skillm` is a Python 3.12+ package under `src/skillm/`, with `core/` for CLI primitives, `backend/` for domain operations, `commands/` for command bodies, Click declarations and metadata, and `dashboard/` for the server, pages, assets and actions; `app.py` assembles the CLI. Runtime dependencies are pinned to `click==8.5.1`, `rich==15.0.0`, and `Send2Trash==2.2.0`; `README.md` describes what it does.

Removed folders go to the system trash through Send2Trash: freedesktop trash on Linux, Trash on macOS, and the Recycle Bin on Windows.

## Rules

1. Tests run in a fake home (`tests/conftest.py`, fixtures `bare_home` and `spec_home`) with stub `uvx` and `skilljudge`. No test reads or writes your real `~/.agents`, `~/.claude`, `~/.codex`, `~/.gemini` or `~/.config`, touches the real trash, reaches the network, or calls a paid API. Every fixture, path and name in `tests/` is synthetic; reserved names (`example.com`, `.invalid`) stand in for hosts.
2. The library (`~/.agents/_skillm/library`) holds untrusted third-party skills. Code and agents never open its files directly; they go through `skillm list`, `info` and `path`. An agent passes `--yes` to `install`, `shelve`, `confirm` or `update` only after the owner said yes.
3. Every external program is resolved with `find_tool` and started by its absolute path; `git` runs with the hardened options of `_git_args`.
4. A command is declared in the Click registry assembled by `commands/click_tree.py`, with metadata from `register_command_meta`. Output goes through `emit_result` and errors through `CliError`, never `print` or `sys.exit`.
5. Tests check behaviour, not implementation. A fix comes with a test that fails without it.

## Checks

```bash
uv run --locked pytest -q tests
uv run --locked pytest -q -n 8 tests  # optional faster form
uvx ruff@0.15.1 check
uvx ruff@0.15.1 format --check
uv run --locked pyright
```

Zero warnings; at most 100 lines and complexity 8 per function, 100-character lines.
