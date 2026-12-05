#!/usr/bin/env python
"""Skill manager for AI coding agents.

Manages per-project and global skill installation and the skill library.

Discovery:    list, info
Install:      install [-g], uninstall [-g]
Library:      add, remove, update
Infra:        doctor, schema
"""
# PYTHON_ARGCOMPLETE_OK

__version__ = "0.1.0"

import argparse
import importlib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone

if sys.platform == "win32":
    import ctypes
from pathlib import Path
from typing import NoReturn
from urllib.parse import urlparse

try:
    import argcomplete  # pyright: ignore[reportMissingImports]  # optional
except ImportError:
    argcomplete = None

# --- Paths ---

# Set by main() from --skills-dir; None means the default sources folder.
_sources_override: Path | None = None


@dataclass(frozen=True)
class Paths:
    """Every location skillm reads or writes, derived from one home folder.

    Build it with get_paths() at call time, never at import, so a changed HOME,
    CLAUDE_CONFIG_DIR or CODEX_HOME is honoured.
    """

    home: Path
    sources: Path
    claude_config: Path
    codex_home: Path

    @property
    def agents(self) -> Path:
        return self.home / ".agents"

    @property
    def skillm(self) -> Path:
        """The one folder skillm writes for itself (spec Terms)."""
        return self.agents / "_skillm"

    @property
    def library(self) -> Path:
        return self.skillm / "library"

    @property
    def vetted(self) -> Path:
        return self.skillm / "vetted"

    @property
    def rescued(self) -> Path:
        return self.skillm / "rescued"

    @property
    def shelf_links(self) -> Path:
        return self.skillm / "shelf"

    @property
    def lock_file(self) -> Path:
        return self.skillm / "lock.json"

    @property
    def shelf_state(self) -> Path:
        return self.skillm / "shelves.json"

    @property
    def action_log(self) -> Path:
        return self.skillm / "actions.jsonl"

    @property
    def notes(self) -> Path:
        return self.skillm / "notes.json"

    @property
    def claude_skills(self) -> Path:
        """Claude Code folder: $CLAUDE_CONFIG_DIR/skills, else ~/.claude/skills."""
        return self.claude_config / "skills"

    @property
    def shared_skills(self) -> Path:
        return self.agents / "skills"

    @property
    def old_library(self) -> Path:
        """Pre-0.2 library place, only read by the layout migration."""
        return self.agents / "_library"

    @property
    def old_shelf(self) -> Path:
        """Pre-0.2 shelf place, only read by the layout migration."""
        return self.agents / "shelf"


def get_paths() -> Paths:
    home = Path.home()
    claude_env = os.environ.get("CLAUDE_CONFIG_DIR")
    codex_env = os.environ.get("CODEX_HOME")
    return Paths(
        home=home,
        sources=_sources_override or home / ".agents" / "sources",
        claude_config=Path(claude_env) if claude_env else home / ".claude",
        codex_home=Path(codex_env) if codex_env else home / ".codex",
    )


def set_sources_dir(path: Path | None) -> None:
    """Override the sources folder (--skills-dir); None restores the default."""
    global _sources_override
    _sources_override = path


def append_action_log(
    action: str,
    skill: str,
    folder: Path | str,
    target: Path | str,
    when: datetime | None = None,
) -> None:
    """Append one JSON line per change to the action log (spec R26a).

    Fields: time (UTC, ISO 8601), action, skill, folder (where the change was
    made), target (what the link points to, or the item acted on). The line is
    written with one O_APPEND write, so concurrent writers do not interleave.
    """
    stamp = (when or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    record = {
        "time": stamp,
        "action": action,
        "skill": skill,
        "folder": str(folder),
        "target": str(target),
    }
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    log_file = get_paths().action_log
    log_file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(log_file, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        written = os.write(fd, line)
        if written != len(line):
            # A short write would glue the next record onto a cut line.
            raise OSError(
                f"action log: wrote {written} of {len(line)} bytes to {log_file}"
            )
    finally:
        os.close(fd)


IGNORED_DIRS = {
    "_router",
    "_dev",
    "_library",
    ".git",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    ".hatch",
}

HELPER_DIRS = {"scripts", "references", "assets"}
CHARS_PER_TOKEN = 4  # rough estimate for English text

# Relative paths from a base dir (home for global, project root for local).
# Used for project-level detection and as fallback for global detection.
AGENT_CONFIGS: dict[str, Path] = {
    "claude-code": Path(".claude") / "skills",
    "codex": Path(".codex") / "skills",
    "cursor": Path(".cursor") / "skills",
    "windsurf": Path(".windsurf") / "skills",
    "gemini-cli": Path(".gemini") / "skills",
    "kiro": Path(".kiro") / "skills",
    "opencode": Path(".config") / "opencode" / "skills",
    "copilot": Path(".copilot") / "skills",
    "goose": Path(".config") / "goose" / "skills",
    "roo": Path(".roo") / "skills",
    "augment": Path(".augment") / "skills",
}


def _agent_global_dir(agent: str) -> Path | None:
    """Resolve global skills dir for an agent, respecting env var overrides."""
    paths = get_paths()
    if agent == "claude-code":
        return paths.claude_skills
    if agent == "codex":
        return paths.codex_home / "skills"
    if agent == "windsurf":
        return paths.home / ".codeium" / "windsurf" / "skills"
    rel = AGENT_CONFIGS.get(agent)
    if rel:
        return paths.home / rel
    return None


log = logging.getLogger(__name__)


# --- CLI standard layer ---
# Output and errors, exit codes, global flags, the confirmation gate and the
# introspection command, per CLI Design Standard 0.2.0-draft.12 (spec R42, R46,
# R49). Later slices call emit_result, emit_error/fail, CliError, require_yes
# and register_command_meta; they do not print results or exit codes themselves.

STANDARD_NAME = "cli-design-standard"
STANDARD_VERSION = "0.2.0-draft.12"
SCHEMA_VERSION = "1"
SCHEMA_COMMAND = "schema"

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2
# F1a table; keys are decimal strings, as D6 `exit_codes` wants.
EXIT_CODES: dict[str, str] = {
    str(EXIT_OK): "success",
    str(EXIT_FAILURE): "failure",
    str(EXIT_USAGE): "usage error",
}

# Error kinds with a shared meaning (F3c). Any other kind is tool-defined.
KIND_INVALID_INPUT = "invalid_input"
KIND_NOT_FOUND = "not_found"
KIND_CONFLICT = "conflict"
KIND_PERMISSION_DENIED = "permission_denied"
KIND_UNAUTHENTICATED = "unauthenticated"
KIND_TIMEOUT = "timeout"
KIND_UNAVAILABLE = "unavailable"
KIND_OUTCOME_UNKNOWN = "outcome_unknown"
KIND_INTERRUPTED = "interrupted"
KIND_CURSOR_UNAVAILABLE = "cursor_unavailable"
KIND_CONFIRMATION_REQUIRED = "confirmation_required"
KIND_OPERATION_FAILED = "operation_failed"
KIND_PRECONDITION_FAILED = "precondition_failed"
STANDARD_KINDS = frozenset(
    {
        KIND_INVALID_INPUT,
        KIND_NOT_FOUND,
        KIND_CONFLICT,
        KIND_PERMISSION_DENIED,
        KIND_UNAUTHENTICATED,
        KIND_TIMEOUT,
        KIND_UNAVAILABLE,
        KIND_OUTCOME_UNKNOWN,
        KIND_INTERRUPTED,
        KIND_CURSOR_UNAVAILABLE,
        KIND_CONFIRMATION_REQUIRED,
        KIND_OPERATION_FAILED,
        KIND_PRECONDITION_FAILED,
    }
)
# Tool-defined kinds (unprefixed, never one of STANDARD_KINDS).
KIND_ISSUES_FOUND = "issues_found"  # doctor found problems
TOOL_KINDS = frozenset({KIND_ISSUES_FOUND})

# R46: the line every `--yes` refusal carries, so an agent asks the owner first.
ASK_OWNER_LINE = "ask the owner in this conversation before re-running with `--yes`"


def exit_code_for(kind: str) -> int:
    """Exit code of a failure: the kind carries the cause, the code the class (F1d)."""
    return EXIT_USAGE if kind == KIND_INVALID_INPUT else EXIT_FAILURE


class CliError(Exception):
    """A failure with a stable `kind`; main() turns it into the F3 envelope."""

    def __init__(
        self,
        kind: str,
        message: str,
        *,
        hint: str | None = None,
        next_argv: Sequence[str] | None = None,
        context: dict[str, object] | None = None,
        action: str | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.hint = hint
        self.next_argv = list(next_argv) if next_argv else None
        self.context = context
        self.action = action
        self.retryable = retryable

    @property
    def exit_code(self) -> int:
        return exit_code_for(self.kind)

    def document(self) -> dict[str, dict[str, object]]:
        """The F3a envelope: one top-level `error` object."""
        body: dict[str, object] = {"kind": self.kind, "message": self.message}
        if self.retryable is not None:
            body["retryable"] = self.retryable
        if self.action:
            body["action"] = self.action
        if self.hint:
            body["hint"] = self.hint
        if self.next_argv:
            body["next"] = self.next_argv
        if self.context:
            body["context"] = self.context
        return {"error": body}


@dataclass
class RunContext:
    """The global flags of the running call, set once by main()."""

    json_output: bool = False
    yes: bool = False
    dry_run: bool = False
    argv: tuple[str, ...] = ()


_run_context = RunContext()


def run_context() -> RunContext:
    return _run_context


def set_run_context(ctx: RunContext) -> None:
    global _run_context
    _run_context = ctx


_CONTROL_CHARS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def escape_controls(text: str) -> str:
    """Show ESC, C1 and other control characters as text (O3d); keep LF and TAB."""
    return _CONTROL_CHARS.sub(lambda m: f"\\x{ord(m.group()):02x}", text)


def emit_result(data: Mapping[str, object], text: str = "") -> None:
    """Write the result of a command to stdout: JSON with --json, else `text`."""
    if run_context().json_output:
        sys.stdout.write(json.dumps(data, ensure_ascii=False) + "\n")
    elif text:
        print(escape_controls(text))


def _human_error(err: CliError) -> str:
    lines = [f"Error: {escape_controls(err.message)}"]
    if err.hint:
        lines.append(escape_controls(err.hint))
    if err.next_argv:
        lines.append("Next: " + " ".join(shlex.quote(a) for a in err.next_argv))
    return "\n".join(lines)


def emit_error(err: CliError) -> int:
    """Write the error to stderr and return its exit code.

    The F3 object is the last stderr line when --json is set or stderr is not a
    terminal (F2b); at a terminal the same facts print as plain lines.
    """
    if run_context().json_output or not sys.stderr.isatty():
        line = json.dumps(err.document(), ensure_ascii=False)
    else:
        line = _human_error(err)
    sys.stderr.write(line + "\n")
    return err.exit_code


def fail(err: CliError) -> int:
    """For commands that return codes: emit the error and give the exit code."""
    return emit_error(err)


def require_yes(action: str, cost_note: str, items: Sequence[str] = ()) -> bool:
    """The R46 gate; call after every other check, before the first side effect.

    Returns True when `--yes` was given (go on). Returns False under `--dry-run`
    (the command previews and changes nothing, R3c). Otherwise raises
    `confirmation_required` (exit 1) with the line "ask the owner in this
    conversation before re-running with `--yes`" and no `next`, so the refusal
    never hands over the consent (D9c).
    """
    ctx = run_context()
    if ctx.dry_run:
        return False
    if ctx.yes:
        return True
    message = f"{action} needs the owner's yes: {cost_note}"
    if items:
        message += f" (would change: {', '.join(items)})"
    raise CliError(
        KIND_CONFIRMATION_REQUIRED,
        message,
        hint=ASK_OWNER_LINE,
        action="user",
        context={"would_change": list(items), "cost": cost_note},
    )


# Global flags: one place for the parser and for `schema` (D5b). `dest` is the
# argparse attribute; the descriptor is the I1a object `schema` prints.
_GLOBAL_FLAGS: list[tuple[str, dict[str, object]]] = [
    (
        "json_output",
        {
            "name": "json",
            "description": "Print the result as one JSON document on stdout and "
            "errors as one JSON object on the last stderr line",
            "type": "boolean",
            "required": False,
            "default": False,
        },
    ),
    (
        "yes",
        {
            "name": "yes",
            "description": "Confirm a command that needs the owner's yes; an agent "
            "asks the owner in the conversation before passing it",
            "type": "boolean",
            "required": False,
            "default": False,
        },
    ),
    (
        "dry_run",
        {
            "name": "dry-run",
            "description": "Say what the command would do and change nothing; "
            "read-only commands ignore it",
            "type": "boolean",
            "required": False,
            "default": False,
        },
    ),
    (
        "verbose",
        {
            "name": "verbose",
            "aliases": ["v"],
            "description": "Print debug diagnostics on stderr",
            "type": "boolean",
            "required": False,
            "default": False,
        },
    ),
    (
        "skills_dir",
        {
            "name": "skills-dir",
            "description": "Override the sources folder (default: ~/.agents/sources)",
            "type": "string",
            "required": False,
        },
    ),
]


def _option_strings(descriptor: Mapping[str, object]) -> list[str]:
    aliases = descriptor.get("aliases", [])
    names = [str(descriptor["name"])]
    names += [str(a) for a in aliases] if isinstance(aliases, list) else []
    return [("--" if len(n) > 1 else "-") + n for n in names]


def _add_global_flags(parser: argparse.ArgumentParser, *, root: bool) -> None:
    """Add the global flags; a subparser's copies never overwrite the root's value."""
    for dest, descriptor in _GLOBAL_FLAGS:
        options = _option_strings(descriptor)
        if any(o in parser._option_string_actions for o in options):  # noqa: SLF001
            continue
        kwargs: dict[str, object] = {
            "dest": dest,
            "help": str(descriptor["description"]),
        }
        if descriptor["type"] == "boolean":
            kwargs["action"] = "store_true"
        else:
            kwargs["type"] = Path
        if root:
            kwargs["default"] = descriptor.get("default")
        else:
            kwargs["default"] = argparse.SUPPRESS
        parser.add_argument(*options, **kwargs)  # type: ignore[arg-type]


class _Parser(argparse.ArgumentParser):
    """A usage error is a CliError (`invalid_input`, exit 2), not argparse's exit."""

    def error(self, message: str) -> NoReturn:
        raise CliError(
            KIND_INVALID_INPUT,
            f"{self.prog}: {message}",
            hint=f"Run `{self.prog} --help` for the accepted form",
            next_argv=[*self.prog.split(), "--help"],
        )


# --- CLI standard layer: command metadata ---


@dataclass(frozen=True)
class CommandMeta:
    """What the parser cannot say about a command (D6b, D7, B2)."""

    effects: str  # read_only | idempotent | non_idempotent (R1a)
    confirm: bool = False  # a valid call may need --yes (R3a)
    interactive: bool = False
    conforming: bool = True
    output: dict[str, object] | None = None  # O4 schema of the JSON result
    output_description: str | None = None
    exit_codes: dict[str, str] | None = None
    retained: str | None = None  # why a non-conforming command stays (B2a)


EFFECTS = ("read_only", "idempotent", "non_idempotent")
COMMAND_META: dict[str, CommandMeta] = {}


def register_command_meta(name: str, meta: CommandMeta) -> None:
    """Describe the command `name` (its full path) for `skillm schema`."""
    if meta.effects not in EFFECTS:
        raise ValueError(f"{name}: effects must be one of {EFFECTS}")
    COMMAND_META[name] = meta


_FALLBACK_META = CommandMeta(
    effects="non_idempotent",
    conforming=False,
    retained="not described yet: no register_command_meta call",
)


def refuse_unsupported_dry_run(command: str) -> None:
    """A mutating command that does not honor --dry-run yet must not run under it (R4b)."""
    meta = COMMAND_META.get(command, _FALLBACK_META)
    if run_context().dry_run and meta.effects != "read_only" and not meta.conforming:
        raise CliError(
            KIND_INVALID_INPUT,
            f"skillm {command}: --dry-run is not supported by this command yet",
            hint="Nothing was changed; this command has no preview yet",
        )


@dataclass(frozen=True)
class _Command:
    name: str
    parser: argparse.ArgumentParser
    help: str


def _registered_commands(parser: argparse.ArgumentParser) -> list[_Command]:
    """Every command the parser dispatches, sorted by name; `schema` is excluded."""
    sub = next(
        a
        for a in parser._actions  # noqa: SLF001
        if isinstance(a, argparse._SubParsersAction)  # noqa: SLF001
    )
    helps = {a.dest: a.help or "" for a in sub._choices_actions}  # noqa: SLF001
    found = [
        _Command(name, p, helps.get(name, ""))
        for name, p in sub.choices.items()
        if name != SCHEMA_COMMAND
    ]
    return sorted(found, key=lambda c: c.name)


def _one_line(text: str | None, fallback: str) -> str:
    return " ".join((text or fallback).split())


def _descriptor_type(action: argparse.Action) -> str:
    if action.nargs == 0:
        return "boolean"
    if action.type is int:
        return "integer"
    if action.type is float:
        return "number"
    return "string"


def _input_descriptor(action: argparse.Action) -> dict[str, object]:
    """The I1a descriptor of one positional argument or flag."""
    flag = bool(action.option_strings)
    if flag:
        names = sorted(
            (s.lstrip("-") for s in action.option_strings), key=len, reverse=True
        )
        name, aliases = names[0], names[1:]
        required = bool(action.required)
    else:
        name, aliases = action.dest, []
        required = action.nargs not in ("?", "*")
    desc: dict[str, object] = {
        "name": name,
        "description": _one_line(action.help, f"Value of {name}"),
        "type": _descriptor_type(action),
        "required": required,
    }
    if aliases:
        desc["aliases"] = aliases
    if action.default not in (None, argparse.SUPPRESS):
        desc["default"] = action.default
    if action.choices:
        desc["enum"] = list(action.choices)
    if action.nargs in ("*", "+"):
        desc["variadic"] = True
    if isinstance(action, argparse._AppendAction):  # noqa: SLF001
        desc["repeatable"] = True
    return desc


def _command_inputs(
    parser: argparse.ArgumentParser,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """(args, flags) of a command, without the global flags and --help."""
    skip = {o for _, d in _GLOBAL_FLAGS for o in _option_strings(d)} | {"-h"}
    args: list[dict[str, object]] = []
    flags: list[dict[str, object]] = []
    for action in parser._actions:  # noqa: SLF001
        if isinstance(action, argparse._HelpAction):  # noqa: SLF001
            continue
        if skip & set(action.option_strings):
            continue
        (flags if action.option_strings else args).append(_input_descriptor(action))
    return args, flags


def _command_description(cmd: _Command, meta: CommandMeta) -> str:
    text = _one_line(cmd.help, cmd.name)
    if not meta.conforming:
        text += f". Retained, outside the conformance claim: {meta.retained}"
    return text


def _command_entry(cmd: _Command) -> dict[str, object]:
    meta = COMMAND_META.get(cmd.name, _FALLBACK_META)
    entry: dict[str, object] = {
        "name": cmd.name,
        "description": _command_description(cmd, meta),
        "effects": meta.effects,
    }
    if not meta.conforming:
        entry["conforming"] = False
    return entry


def _command_detail(cmd: _Command) -> dict[str, object]:
    meta = COMMAND_META.get(cmd.name, _FALLBACK_META)
    args, flags = _command_inputs(cmd.parser)
    detail = {
        **_command_entry(cmd),
        "args": args,
        "flags": flags,
        "confirm": meta.confirm,
        "interactive": meta.interactive,
    }
    if meta.output is not None:
        detail["output"] = meta.output
    if meta.output_description:
        detail["output_description"] = meta.output_description
    if meta.exit_codes:
        detail["exit_codes"] = meta.exit_codes
    return detail


def schema_index(parser: argparse.ArgumentParser) -> dict[str, object]:
    """The D6 introspection index: claim, global flags, exit codes, every command."""
    return {
        "schema_version": SCHEMA_VERSION,
        "tool_version": __version__,
        "conformance": {
            "name": STANDARD_NAME,
            "standard": STANDARD_VERSION,
            "extensions": [],
        },
        "global_flags": [d for _, d in _GLOBAL_FLAGS],
        # Text in a pipe too. Nothing is released (D105), so B3 does not cover this:
        # no document command is in the claim until the non-TTY default is decided.
        "format_defaults": {"tty": "text", "non_tty": "text"},
        "exit_codes": dict(EXIT_CODES),
        "commands": [_command_entry(c) for c in _registered_commands(parser)],
    }


def schema_detail(
    parser: argparse.ArgumentParser, path: Sequence[str]
) -> dict[str, object]:
    """The D7 detail of one command path; an unknown path is a usage error (D5e)."""
    wanted = " ".join(path)
    for cmd in _registered_commands(parser):
        if cmd.name == wanted:
            return _command_detail(cmd)
    raise CliError(
        KIND_INVALID_INPUT,
        f"schema: unknown command path '{wanted}'",
        hint="Run `skillm schema` to list the command paths",
        next_argv=["skillm", SCHEMA_COMMAND],
    )


def cmd_schema(args: argparse.Namespace) -> int:
    """Print the introspection index, or one command's detail, as JSON only (D5c)."""
    parser = build_parser()
    path = list(args.path)
    doc = schema_detail(parser, path) if path else schema_index(parser)
    indent = 2 if sys.stdout.isatty() else None
    sys.stdout.write(json.dumps(doc, ensure_ascii=False, indent=indent) + "\n")
    return EXIT_OK


# --- CLI standard layer: command table ---
# One register_command_meta call per command. A slice that rewrites a command to
# the standard replaces its `conforming=False` line here (or registers it in its
# own section); a command with no entry is listed as non-conforming.

_PROTOTYPE_TEXT = "text output only until its slice rewrites it to the standard"

for _name, _effects in (
    ("list", "read_only"),
    ("info", "read_only"),
    ("install", "idempotent"),
    ("uninstall", "idempotent"),
    ("add", "non_idempotent"),
    ("remove", "non_idempotent"),
    ("update", "non_idempotent"),
):
    register_command_meta(
        _name,
        CommandMeta(effects=_effects, conforming=False, retained=_PROTOTYPE_TEXT),
    )

register_command_meta(
    "doctor",
    CommandMeta(
        effects="read_only",
        conforming=False,
        retained="prints text when stdout is not a terminal (O2c wants JSON there)",
        output={
            "type": "object",
            "required": ["issues", "duplicates"],
            "properties": {
                "issues": {"type": "array", "items": {"type": "string"}},
                "duplicates": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["name", "repos"],
                        "properties": {
                            "name": {"type": "string"},
                            "repos": {"type": "array", "items": {"type": "string"}},
                        },
                    },
                },
            },
        },
        output_description=(
            "Written also when issues are found: the call then exits 1 with the "
            "error kind issues_found. `duplicates` are notes, not issues."
        ),
        exit_codes={"1": "failure: at least one issue found"},
    ),
)


# --- Data ---


@dataclass
class Skill:
    name: str
    path: Path
    description: str | None = None
    source: str = "local"
    helpers: list[str] = field(default_factory=list)
    frontmatter: dict[str, str] = field(default_factory=dict)


# --- Core ---


def parse_frontmatter(content: str) -> dict[str, str]:
    match = re.match(r"^---\s*\n(.*?)\n---", content, re.DOTALL)
    if not match:
        return {}
    fm: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" in line:
            key, _, value = line.partition(":")
            fm[key.strip()] = value.strip()
    return fm


def find_skill(dir_path: Path) -> Skill | None:
    skill_file = dir_path / "SKILL.md"
    if not skill_file.is_file():
        return None
    fm = parse_frontmatter(skill_file.read_text(encoding="utf-8"))
    name = fm.get("name") or dir_path.name
    desc = fm.get("description")
    if desc and desc.startswith('"') and desc.endswith('"'):
        desc = desc[1:-1]
    try:
        dir_path.resolve().relative_to(get_paths().library.resolve())
        source = "library"
    except ValueError:
        source = "local"
    helpers = sorted(h for h in HELPER_DIRS if (dir_path / h).is_dir())
    return Skill(
        name=name,
        path=dir_path,
        description=desc,
        source=source,
        helpers=helpers,
        frontmatter=fm,
    )


def scan_tree(base: Path, depth: int = 0, max_depth: int = 3) -> list[Skill]:
    if depth > max_depth or not base.is_dir():
        return []
    skills: list[Skill] = []
    for item in sorted(base.iterdir()):
        if not item.is_dir() or item.name in IGNORED_DIRS or item.name.startswith("."):
            continue
        skill = find_skill(item)
        if skill:
            skills.append(skill)
        else:
            skills.extend(scan_tree(item, depth + 1, max_depth))
    return skills


def _skill_priority(skill: Skill) -> tuple[int, int]:
    """Return sort key for dedup: lower = higher priority.

    Owned (non-library) skills win over library. Within same source,
    longer SKILL.md wins (more content = more complete).
    """
    source_rank = 0 if skill.source != "library" else 1
    skill_file = skill.path / "SKILL.md"
    size = skill_file.stat().st_size if skill_file.is_file() else 0
    return (source_rank, -size)


def _scan_all_raw() -> list[Skill]:
    """Scan the sources folder and the library, no dedup."""
    paths = get_paths()
    return scan_tree(paths.sources) + scan_tree(paths.library)


def _dedup_skills(raw: list[Skill]) -> list[Skill]:
    """Deduplicate skills by name, keeping the highest-priority one."""
    groups: dict[str, list[Skill]] = {}
    for s in raw:
        groups.setdefault(s.name, []).append(s)

    unique: list[Skill] = []
    for name, copies in groups.items():
        copies.sort(key=_skill_priority)
        unique.append(copies[0])
        for dup in copies[1:]:
            log.debug(f"Duplicate '{name}' at {dup.path}, shadowed by {copies[0].path}")
    return unique


def scan_all() -> list[Skill]:
    return _dedup_skills(_scan_all_raw())


def find_all_by_name(name: str) -> list[Skill]:
    """Find all skills with given name across all sources (no dedup)."""
    return [s for s in _scan_all_raw() if s.name == name]


def library_repo_name(skill: Skill) -> str | None:
    """Extract library repo dir name from a skill path, or None if not in library."""
    try:
        rel = skill.path.resolve().relative_to(get_paths().library.resolve())
        return rel.parts[0] if rel.parts else None
    except ValueError:
        return None


def skill_repo_name(skill: Skill) -> str:
    """Get the top-level folder name for any skill (library or local)."""
    repo = library_repo_name(skill)
    if repo:
        return repo
    try:
        rel = skill.path.resolve().relative_to(get_paths().sources.resolve())
        return rel.parts[0] if rel.parts else skill.name
    except ValueError:
        return skill.name


def library_repo_origin(skill: Skill) -> str | None:
    """Get owner/repo shorthand from git remote of a library skill, or full URL."""
    url = _repo_url(skill)
    if not url:
        return None
    m = re.search(r"github\.com[/:]([^/]+/[^/]+?)(?:\.git)?$", url)
    return m.group(1) if m else url


# --- Utilities ---


def find_project_root() -> Path | None:
    cwd = Path.cwd()
    home = get_paths().home
    for parent in [cwd, *cwd.parents]:
        if parent == home:
            return None
        if (parent / ".git").exists():
            return parent
    return None


def detect_agents(base: Path) -> dict[str, Path]:
    """Detect agents with config dirs under base.

    For global installs (base == home), respects env var overrides
    like $CLAUDE_CONFIG_DIR and $CODEX_HOME.
    """
    found: dict[str, Path] = {}
    is_global = base == get_paths().home
    for agent, rel_path in AGENT_CONFIGS.items():
        if is_global:
            skills_dir = _agent_global_dir(agent)
            if skills_dir and skills_dir.parent.is_dir():
                found[agent] = skills_dir
        else:
            config_root = base / rel_path.parent
            if config_root.is_dir():
                found[agent] = base / rel_path
    return found


def _create_link(link: Path, target: Path) -> None:
    """Create a directory link: symlink on Unix, junction on Windows, copy as fallback."""
    # Try symlink first (works everywhere if permissions allow)
    try:
        link.symlink_to(target, target_is_directory=True)
        return
    except OSError:
        pass
    # On Windows, fall back to NTFS junction (no admin required)
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                check=True,
                capture_output=True,
            )
            return
        except subprocess.CalledProcessError:
            pass
    # Fallback: copy directory (loses live-edit)
    shutil.copytree(target, link)
    log.warning(f"Copied (no symlink/junction support): {home_short(link)}")


def _is_link(path: Path) -> bool:
    """Check if path is a symlink or junction."""
    if path.is_symlink():
        return True
    if sys.platform == "win32" and path.is_dir():
        # Check for NTFS junction via reparse point attribute
        FILE_ATTRIBUTE_REPARSE_POINT = 0x400
        attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        if attrs != -1 and attrs & FILE_ATTRIBUTE_REPARSE_POINT:
            return True
    return False


def _remove_link(link: Path) -> None:
    """Remove a symlink, junction, or copied directory."""
    if link.is_symlink():
        link.unlink()
    elif sys.platform == "win32" and link.is_dir():
        # Check reparse point directly (junction) without re-calling _is_link
        attrs = ctypes.windll.kernel32.GetFileAttributesW(str(link))
        if attrs != -1 and attrs & 0x400:
            subprocess.run(
                ["cmd", "/c", "rmdir", str(link)], check=True, capture_output=True
            )
        else:
            shutil.rmtree(link)
    elif link.is_dir():
        shutil.rmtree(link)
    elif link.is_file():
        link.unlink()


def symlink_skill(link: Path, target: Path) -> bool:
    if _is_link(link):
        if link.resolve() == target:
            return False
        _remove_link(link)
    if link.exists():
        log.warning(f"  {link} exists and is not a link, skipping")
        return False
    link.parent.mkdir(parents=True, exist_ok=True)
    _create_link(link, target)
    return True


def home_short(p: Path) -> str:
    return str(p).replace(str(get_paths().home), "~")


def _short_path(p: Path) -> str:
    """Shorten path to first 2 segments + ... + last segment."""
    short = home_short(p)
    parts = short.split("/")
    if len(parts) <= 4:
        return short
    return "/".join(parts[:3]) + "/.../" + parts[-1]


def _link(p: Path) -> str:
    """Return OSC 8 clickable file link with shortened display text."""
    full = str(p.resolve())
    display = _short_path(p)
    return f"\033]8;;file://{full}\033\\{display}\033]8;;\033\\"


def classify_source(source: str) -> tuple[str, str]:
    """Classify add source as git URL, GitHub shorthand, local path, or raw URL."""
    if "://" in source:
        if source.endswith(".md"):
            return "url", source
        if source.endswith(".git"):
            return "git", source
        # URL without .git or .md: assume git repo
        return "git", source
    if source.startswith(("/", ".", "~")):
        return "local", source
    if re.match(r"^[a-zA-Z0-9_-][a-zA-Z0-9_.-]*/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*$", source):
        if source.endswith(".git"):
            return "git", source
        return "github", f"https://github.com/{source}.git"
    return "local", source


def estimate_tokens(skill: Skill) -> tuple[int, int]:
    """Return (idle_tokens, active_tokens) for a skill.

    idle = frontmatter fields loaded on session start (name, description, triggers).
    active = full SKILL.md content loaded when skill is activated.
    """
    skill_file = skill.path / "SKILL.md"
    if not skill_file.is_file():
        return 0, 0
    content = skill_file.read_text(encoding="utf-8")
    active = len(content) // CHARS_PER_TOKEN
    # Idle cost: reconstruct what agents see on startup (name + description + triggers)
    fm = skill.frontmatter
    idle_parts = [f"- {fm.get('name', skill.name)}"]
    if fm.get("description"):
        idle_parts.append(fm["description"])
    idle = sum(len(p) for p in idle_parts) // CHARS_PER_TOKEN
    return idle, active


def repo_name_from_url(url: str) -> str:
    name = url.rstrip("/").rsplit("/", 1)[-1]
    if name.endswith(".git"):
        name = name[:-4]
    return name


# --- Commands: Discovery ---


def _collect_installed_rows(
    base: Path,
) -> list[tuple[str, list[str], int, int, str]]:
    """Collect installed skills with their agents, merged into unique rows.

    Returns [(skill_name, [agents], idle, active, source_path)]
    """
    # skill_name -> (agents, idle, active, source)
    merged: dict[str, tuple[list[str], int, int, str]] = {}
    for agent, sdir in sorted(detect_agents(base).items()):
        if not sdir.is_dir():
            continue
        links = sorted(
            p for p in sdir.iterdir() if _is_link(p) and p.name not in IGNORED_DIRS
        )
        for link in links:
            name = link.name
            if link.exists():
                skill = find_skill(link.resolve())
                if skill:
                    idle, active = estimate_tokens(skill)
                    source = _link(link.resolve())
                else:
                    idle, active, source = 0, 0, _link(link.resolve())
            else:
                name = f"{link.name} [broken]"
                idle, active, source = 0, 0, "?"
            if name in merged:
                merged[name][0].append(agent)
            else:
                merged[name] = ([agent], idle, active, source)
    return [(name, *data) for name, data in sorted(merged.items())]


def _print_installed_table(
    scope: str, rows: list[tuple[str, list[str], int, int, str]]
) -> bool:
    """Print installed skills table for a scope. Returns True if any skills found."""
    if not rows:
        return False
    wn = max(len(r[0]) for r in rows)
    wa = max(len(", ".join(r[1])) for r in rows)
    wa = max(wa, 6)  # min width for AGENTS header
    total_idle = sum(r[2] for r in rows)
    total_active = sum(r[3] for r in rows)
    print(f"\n{scope}:\n")
    print(
        f"  {'SKILL':<{wn}}  {'AGENTS':<{wa}}  {'IDLE_TK':>7}  {'ACTIVE_TK':>9}  SOURCE"
    )
    print(f"  {'-' * wn}  {'-' * wa}  {'-' * 7}  {'-' * 9}  {'-' * 40}")
    for name, agents, idle, active, source in rows:
        agents_str = ", ".join(agents)
        print(f"  {name:<{wn}}  {agents_str:<{wa}}  {idle:>7}  {active:>9}  {source}")
    print(f"\n  {len(rows)} skills, ~{total_idle} idle / ~{total_active} active tokens")
    return True


def _list_installed() -> int:
    """Show installed skills grouped by scope and agent."""
    root = find_project_root()

    if root:
        print(f"\nProject: {root}")
        rows = _collect_installed_rows(root)
        if not _print_installed_table("Project", rows):
            print("  No skills installed locally.")
    else:
        print("\nNo project root found (run from a git repo to see local installs).")

    rows = _collect_installed_rows(get_paths().home)
    if not _print_installed_table("Global", rows):
        print("\nGlobal:\n  No skills installed globally.")

    print()
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    if getattr(args, "installed", False):
        return _list_installed()

    raw = _scan_all_raw()
    skills = _dedup_skills(raw)
    if not skills:
        print("No skills found.")
        return 0

    # Build duplicates map: name -> all repo labels
    dupes: dict[str, list[str]] = {}
    for s in raw:
        dupes.setdefault(s.name, []).append(skill_repo_name(s))
    dupes = {name: repos for name, repos in dupes.items() if len(repos) > 1}

    if args.query:
        q = args.query.lower()
        skills = [
            s
            for s in skills
            if q in s.name.lower() or (s.description and q in s.description.lower())
        ]
        if not skills:
            print(f"No skills matching '{args.query}'.")
            return 0

    w = max(max(len(s.name) for s in skills), 5)
    print(
        f"\n{'SKILL':<{w}}  {'SOURCE':<8}  {'IDLE_TK':>7}  {'ACTIVE_TK':>9}  DESCRIPTION"
    )
    print(f"{'-' * w}  {'-' * 8}  {'-' * 7}  {'-' * 9}  {'-' * 44}")

    for s in sorted(skills, key=lambda s: s.name):
        desc = s.description or "(no description)"
        if len(desc) > 72:
            desc = desc[:69] + "..."
        idle, active = estimate_tokens(s)
        print(f"{s.name:<{w}}  {s.source:<8}  {idle:>7}  {active:>9}  {desc}")
        if s.name in dupes:
            print(f"  ↳ --from: {', '.join(dupes[s.name])}")

    print(f"\nTotal: {len(skills)} skill(s)")
    print("  Install: skillm install <skill>    Info: skillm info <skill>")
    return 0


def _repo_url(skill: Skill) -> str | None:
    """Get full remote URL for a library skill."""
    repo_name = library_repo_name(skill)
    if not repo_name:
        return None
    repo_dir = get_paths().library / repo_name
    if not (repo_dir / ".git").is_dir():
        return None
    result = subprocess.run(
        ["git", "-C", str(repo_dir), "config", "--get", "remote.origin.url"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    url = result.stdout.strip()
    if url.endswith(".git"):
        url = url[:-4]
    return url


def _find_installations(s: Skill) -> list[str]:
    """Find where a skill is installed: returns list like ['global/claude-code', 'project/claude-code']."""
    resolved = s.path.resolve()
    installations: list[str] = []

    scopes: list[tuple[str, Path]] = []
    root = find_project_root()
    if root:
        scopes.append(("project", root))
    scopes.append(("global", get_paths().home))

    for scope, base in scopes:
        for agent, sdir in sorted(detect_agents(base).items()):
            if not sdir.is_dir():
                continue
            for link in sdir.iterdir():
                if _is_link(link) and link.name not in IGNORED_DIRS:
                    if link.resolve() == resolved:
                        installations.append(f"{scope}/{agent}")
                        break

    return installations


def _print_skill_detail(s: Skill) -> None:
    idle, active = estimate_tokens(s)
    url = _repo_url(s)
    repo_origin = library_repo_origin(s)
    # Only show origin shorthand (owner/repo) on Source line, not full URLs
    origin = repo_origin if repo_origin and repo_origin != url else None
    installations = _find_installations(s)
    if installations:
        by_scope: dict[str, list[str]] = {}
        for inst in installations:
            scope, agent = inst.split("/", 1)
            by_scope.setdefault(scope, []).append(agent)
        parts = [f"{scope}: {', '.join(agents)}" for scope, agents in by_scope.items()]
        print(f"  Installed:   {' | '.join(parts)}")
    else:
        print("  Installed:   no")
    print(f"  Source:      {s.source}{f' ({origin})' if origin else ''}")
    if url:
        print(f"  Repo:        {url}")
    print(f"  Description: {s.description or '(no description)'}")
    print(f"  Tokens:      ~{idle} idle / ~{active} active")
    if s.helpers:
        print(f"  Helpers:     {', '.join(s.helpers)}")
    print(f"  Path:        {_link(s.path)}")
    extra = {
        k: v for k, v in s.frontmatter.items() if k not in ("name", "description") and v
    }
    if extra:
        print("  Frontmatter:")
        for k, v in extra.items():
            print(f"    {k}: {v}")


def cmd_info(args: argparse.Namespace) -> int:
    from_repo = getattr(args, "from_repo", None)
    all_matches = find_all_by_name(args.skill)
    if not all_matches:
        log.error(f"'{args.skill}' not found")
        return 1

    # --from: show detail for a specific repo version
    if from_repo:
        filtered = [s for s in all_matches if skill_repo_name(s) == from_repo]
        if not filtered:
            repos = [skill_repo_name(s) for s in all_matches]
            log.error(
                f"'{args.skill}' not found in '{from_repo}'. Available in: {', '.join(repos)}"
            )
            return 1
        print(f"\nName: {args.skill}")
        print(f"\n  [{from_repo}]")
        _print_skill_detail(filtered[0])
        print()
        return 0

    # Pick the effective skill: installed locally > installed globally > dedup primary
    all_matches.sort(key=_skill_priority)
    effective = all_matches[0]
    for s in all_matches:
        insts = _find_installations(s)
        if any(i.startswith("project/") for i in insts):
            effective = s
            break
        if any(i.startswith("global/") for i in insts) and effective is all_matches[0]:
            effective = s

    others = [s for s in all_matches if s is not effective]

    print(f"\nName: {args.skill}")
    print()
    _print_skill_detail(effective)

    if others:
        print(f"\n  Also available ({len(others)}):")
        for s in others:
            label = library_repo_origin(s) or skill_repo_name(s)
            _, active = estimate_tokens(s)
            print(f"    {label}: ~{active} active tokens")

    print()
    return 0


# --- Commands: Install / Uninstall ---


def run_security_scan(skill_path: Path) -> tuple[bool, str]:
    """Run security scan on a skill. Returns (passed, output)."""
    if not shutil.which("uvx"):
        return True, ""  # skip scan if uvx unavailable
    result = subprocess.run(
        [
            "uvx",
            "--from",
            SCANNER_PKG,
            SCANNER_BIN,
            "scan",
            str(skill_path),
            "--fail-on-severity",
            "medium",
            "--format",
            "summary",
        ],
        capture_output=True,
        text=True,
    )
    output = result.stdout + result.stderr
    return result.returncode == 0, output.strip()


def _resolve_skill(name: str, from_repo: str | None) -> Skill | None:
    """Resolve a skill name to a single Skill, checking for ambiguity.

    Returns the Skill or None (with error logged).
    """
    all_matches = find_all_by_name(name)
    if not all_matches:
        log.error(f"  '{name}' not found. Run 'skillm list' to see available.")
        return None

    if from_repo:
        filtered = [s for s in all_matches if skill_repo_name(s) == from_repo]
        if not filtered:
            repos = [skill_repo_name(s) for s in all_matches]
            log.error(
                f"  '{name}' not found in '{from_repo}'. Available in: {', '.join(repos)}"
            )
            return None
        return sorted(filtered, key=_skill_priority)[0]

    if len(all_matches) > 1:
        repos = []
        for s in sorted(all_matches, key=_skill_priority):
            repo = skill_repo_name(s)
            _, active = estimate_tokens(s)
            repos.append(f"    {repo}: ~{active} active tokens ({home_short(s.path)})")
        log.error(
            f"  '{name}' found in {len(all_matches)} locations. "
            f"Use --from REPO to pick one:\n" + "\n".join(repos)
        )
        return None

    return all_matches[0]


def cmd_install(args: argparse.Namespace) -> int:
    if args.is_global:
        agents = detect_agents(get_paths().home)
        if not agents:
            log.error("No agents detected")
            return 1
        scope_label = "globally"
    else:
        root = find_project_root()
        if not root:
            log.error("No project root found (no .git above CWD, or CWD is home)")
            return 1
        agents = detect_agents(root)
        if not agents:
            agents = {"claude-code": root / AGENT_CONFIGS["claude-code"]}
        scope_label = f"in {home_short(root)}"

    from_repo = getattr(args, "from_repo", None)
    total = 0
    errors = 0
    for name in args.skills:
        skill = _resolve_skill(name, from_repo)
        if not skill:
            errors += 1
            continue
        # Security gate: scan library skills before install
        if skill.source == "library" and not args.force:
            passed, output = run_security_scan(skill.path)
            if not passed:
                log.warning(f"  {name}: security scan found issues (MEDIUM+):")
                for line in output.splitlines():
                    log.warning(f"    {line}")
                log.warning(f"  Skipping '{name}'. Use --force to install anyway.")
                errors += 1
                continue
            log.info(f"  {name}: security scan passed")
        target = skill.path.resolve()
        for agent, sdir in sorted(agents.items()):
            link = sdir / name
            if symlink_skill(link, target):
                log.info(f"  {name}: {agent} installed")
                total += 1
            elif _is_link(link) and link.resolve() == target:
                log.info(f"  {name}: {agent} already installed")

    if total:
        log.info(f"Installed {total} symlink(s) {scope_label}")
    return 1 if errors and not total else 0


def cmd_uninstall(args: argparse.Namespace) -> int:
    if args.is_global:
        agents = detect_agents(get_paths().home)
        if not agents:
            log.error("No agents detected")
            return 1
        scope_label = "globally"
    else:
        root = find_project_root()
        if not root:
            log.error("No project root found")
            return 1
        agents = detect_agents(root)
        scope_label = f"from {home_short(root)}"

    total = 0
    for name in args.skills:
        for agent, sdir in sorted(agents.items()):
            link = sdir / name
            if _is_link(link):
                _remove_link(link)
                log.info(f"  {name}: {agent} removed")
                total += 1
            elif link.exists():
                log.warning(f"  {name}: {agent} not a link, skipping")

    if total:
        log.info(f"Removed {total} symlink(s) {scope_label}")
    else:
        log.warning("Nothing to uninstall")
    return 0


# --- Commands: Library ---


def cmd_add(args: argparse.Namespace) -> int:
    if args.npx:
        return _add_npx(args.source)

    source_type, url = classify_source(args.source)
    if source_type == "url":
        return _add_url(url, args.force)
    if source_type in ("git", "github"):
        return _add_git(url, args.force)
    return _add_local(args.source, args.force)


def _add_npx(source: str) -> int:
    if not shutil.which("npx"):
        log.error("npx not found. Install Node.js or use native: skillm add <source>")
        return 1
    cmd = ["npx", "skills", "add", source]
    log.info(f"Delegating: {' '.join(cmd)}")
    return subprocess.run(cmd, check=False).returncode


def _add_git(url: str, force: bool = False) -> int:
    name = repo_name_from_url(url)
    library = get_paths().library
    target = library / name

    if target.exists():
        if not force:
            log.error(f"'{name}' already exists in library/. Use --force to overwrite.")
            return 1
        log.info(f"Removing existing '{name}'...")
        if shutil.which("trash-put"):
            subprocess.run(["trash-put", str(target)], check=False)
        else:
            shutil.rmtree(target)

    library.mkdir(parents=True, exist_ok=True)
    log.info(f"Cloning {url} -> library/{name}/")
    result = subprocess.run(
        ["git", "clone", "--depth", "1", url, str(target)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        log.error(f"git clone failed: {result.stderr.strip()}")
        return 1

    skills = scan_tree(target, max_depth=2)
    if skills:
        log.info(f"Found {len(skills)} skill(s): {', '.join(s.name for s in skills)}")
    else:
        log.warning(f"No SKILL.md files found in {name}")

    return 0


def _add_local(path_str: str, force: bool = False) -> int:
    source = Path(path_str).resolve()
    if not source.is_dir():
        log.error(f"'{path_str}' is not a directory")
        return 1

    name = source.name
    sources = get_paths().sources
    link = sources / name

    if link.exists() or _is_link(link):
        if not force:
            log.error(
                f"'{name}' already exists in {home_short(sources)}/. Use --force to overwrite."
            )
            return 1
        _remove_link(link)

    sources.mkdir(parents=True, exist_ok=True)
    _create_link(link, source)
    log.info(f"Linked {name} -> {home_short(source)}")
    return 0


def _add_url(url: str, force: bool = False) -> int:
    """Download a single SKILL.md from a URL and add to skills directory."""
    log.info(f"Downloading {url}")
    result = subprocess.run(
        ["curl", "-fSL", url],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        stderr = result.stderr.strip()
        log.error(f"Download failed: {url}{f' ({stderr})' if stderr else ''}")
        return 1

    content = result.stdout
    fm = parse_frontmatter(content)
    name = fm.get("name")
    if not name:
        # Derive name from URL filename without extension
        name = url.rstrip("/").rsplit("/", 1)[-1]
        if name.endswith(".md"):
            name = name[:-3]
        log.warning(f"No 'name' in frontmatter, using '{name}' from URL")

    # Sanitize name to prevent path traversal
    name = re.sub(r"[/\\]", "-", name).strip(".-")
    if not name:
        log.error("Could not determine a valid skill name from URL or frontmatter")
        return 1

    # Determine where to place it: use URL domain as folder name
    domain = urlparse(url).netloc.replace(".", "-")
    sources = get_paths().sources
    parent = sources / domain
    target = parent / name

    # Final safety check: target must be inside the sources folder
    if not target.resolve().is_relative_to(sources.resolve()):
        log.error(f"Refusing to write outside skills directory: {target}")
        return 1

    if target.exists():
        if not force:
            log.error(
                f"'{name}' already exists at {home_short(target)}. Use --force to overwrite."
            )
            return 1
        log.info(f"Overwriting existing '{name}'")

    target.mkdir(parents=True, exist_ok=True)
    (target / "SKILL.md").write_text(content, encoding="utf-8")

    skill = find_skill(target)
    if skill:
        log.info(
            f"Added skill '{skill.name}': {skill.description or '(no description)'}"
        )
    else:
        log.info(f"Saved to {home_short(target)}/SKILL.md")

    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    # Check the sources folder first, then the library
    paths = get_paths()
    target = paths.sources / args.name
    in_skills = target.exists() or _is_link(target)
    if not in_skills:
        target = paths.library / args.name
        if not target.exists() and not _is_link(target):
            log.error(f"'{args.name}' not found in skills/ or library/")
            return 1

    # Linked skill repos in the sources folder: just remove the link
    if in_skills and _is_link(target):
        _remove_link(target)
        log.info(f"Unlinked '{args.name}' from {home_short(paths.sources)}")
        return 0

    # Warn if skills from this repo are installed somewhere
    if target.is_dir():
        repo_skills = scan_tree(target, max_depth=2)
        global_agents = detect_agents(get_paths().home)
        root = find_project_root()
        local_agents = detect_agents(root) if root else {}
        for s in repo_skills:
            resolved = s.path.resolve()
            for agent, sdir in global_agents.items():
                link = sdir / s.name
                if _is_link(link) and link.resolve() == resolved:
                    log.warning(f"  '{s.name}' is installed globally in {agent}")
            for agent, sdir in local_agents.items():
                link = sdir / s.name
                if _is_link(link) and link.resolve() == resolved:
                    log.warning(f"  '{s.name}' is installed locally in {agent}")

    if shutil.which("trash-put"):
        result = subprocess.run(["trash-put", str(target)], check=False)
        if result.returncode != 0:
            log.error(f"trash-put failed for '{args.name}'")
            return 1
    else:
        shutil.rmtree(target)
        log.debug("trash-put not available, deleted permanently")
    log.info(f"Removed '{args.name}' from {'skills' if in_skills else 'library'}")
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    library = get_paths().library
    if args.name:
        target = library / args.name
        if not target.is_dir():
            log.error(f"'{args.name}' not found in library/")
            return 1
        if not (target / ".git").is_dir():
            log.error(f"'{args.name}' is not a git repo")
            return 1
        dirs = [target]
    else:
        if not library.is_dir():
            log.info("Library is empty")
            return 0
        dirs = sorted(
            d
            for d in library.iterdir()
            if d.is_dir() and not d.is_symlink() and (d / ".git").is_dir()
        )
        if not dirs:
            log.info("No git-based skills in library")
            return 0

    for d in dirs:
        before = scan_tree(d, max_depth=2)
        before_names = {s.name for s in before}

        log.info(f"Updating {d.name}...")
        result = subprocess.run(
            ["git", "-C", str(d), "pull"],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            log.error(f"  {d.name}: {result.stderr.strip()}")
            continue
        if "Already up to date" in result.stdout:
            log.info(f"  {d.name}: up to date")
            continue

        after = scan_tree(d, max_depth=2)
        after_names = {s.name for s in after}

        added = after_names - before_names
        removed = before_names - after_names
        log.info(f"  {d.name}: updated")
        if added:
            log.info(f"    new: {', '.join(sorted(added))}")
        if removed:
            log.info(f"    removed: {', '.join(sorted(removed))}")

    return 0


# --- Usage ---

# Assumed formats. No real transcript or session was read when these readers were
# written: every field path and pattern they rely on is a constant in this table, to
# be checked against a real sample (spec Risks: vendors change formats unannounced).
CLAUDE_TRANSCRIPT_GLOB = "projects/**/*.jsonl"  # under the Claude config folder
CODEX_SESSION_GLOBS = ("sessions/**/*.jsonl", "sessions/**/*.jsonl.zst")  # Codex home
EVENT_TIME_KEY = "timestamp"  # ISO 8601 on a line, both harnesses
CC_LINE_TYPE_KEY = "type"  # "user" or "assistant"
# The parent session's id, also on subagent transcripts (<session>/subagents/*.jsonl).
CC_SESSION_ID_KEY = "sessionId"
CC_MESSAGE_KEY = "message"  # a dict holding the content
CC_CONTENT_KEY = "content"  # a string, or a list of blocks
CC_BLOCK_TYPE_KEY = "type"  # "tool_use" or "text"
CC_TOOL_NAME_KEY = "name"
CC_TOOL_INPUT_KEY = "input"
CC_SKILL_TOOL = "Skill"  # tool call: input.skill, and input.args for a shelf
CC_SKILL_ARG_KEY = "skill"
CC_SKILL_ARGS_KEY = "args"
CC_READ_TOOL = "Read"  # tool call: input.file_path
CC_READ_PATH_KEY = "file_path"
# A slash command is recorded in a user line as <command-name>/alpha</command-name>.
CC_COMMAND_TAG_RE = re.compile(r"<command-name>/?([^<\s]+)</command-name>")
CC_PLAIN_COMMAND_RE = re.compile(r"^/([A-Za-z0-9][\w.:-]*)(?:\s|$)")
CX_PAYLOAD_KEY = "payload"  # absent in the older format: the line is the payload
CX_PAYLOAD_TYPE_KEY = "type"
# Tool call payload types and the key that holds their arguments.
CX_CALL_ARGS_KEYS = {
    "function_call": "arguments",
    "custom_tool_call": "input",
    "local_shell_call": "action",
}
CX_MESSAGE_TYPE = "message"  # payload.role == "user", payload.content[].text
CX_ROLE_KEY = "role"
CX_USER_ROLE = "user"
CX_CONTENT_KEY = "content"
CX_TEXT_KEY = "text"
CX_USER_EVENT_TYPE = "user_message"  # payload.message, the event form of the same text
CX_USER_EVENT_KEY = "message"
# Messages the harness injects before the owner types; they hold no owner mention.
CX_INJECTED_PREFIXES = ("# AGENTS.md instructions", "<environment_context>")

SHELF_PREFIX = "shelf-"  # name of a topic shelf (R37)
CATALOG_SWEEP_LIMIT = 10  # more distinct skills read in one Codex session (R25a)
NEW_DAYS = 7  # R24 state `new`
ACTIVE_DAYS = 90  # R24 state `active`
SKILL_MD_PATH_RE = re.compile(r"([A-Za-z0-9_][\w.-]*)[/\\]SKILL\.md$")
SKILL_MD_MENTION_RE = re.compile(r"([A-Za-z0-9_][\w.-]*)/SKILL\.md")
SKILLM_PATH_RE = re.compile(r"skillm\s+path\s+([A-Za-z0-9_][\w.-]*)")
DOLLAR_MENTION_RE = re.compile(r"(?<![\w$])\$([A-Za-z0-9][\w.-]*)")


@dataclass(frozen=True)
class SkillUse:
    """One session that used one skill; `skill` is the name as the log wrote it."""

    skill: str
    harness: str  # "claude" or "codex"
    session: str
    when: datetime  # the newest evidence in the session, else the file's mtime


@dataclass
class UsageStats:
    """What the readers saw, for the page header (R25b)."""

    claude_read: int = 0
    codex_read: int = 0
    codex_compressed: int = 0  # of codex_read
    skipped: int = 0  # files that could not be read, no use of theirs is counted
    bad_lines: int = 0  # malformed lines, skipped inside files that were read
    catalog_sweeps: int = 0  # Codex sessions dropped by the sweep rule (R25a)

    def header(self) -> str:
        return (
            f"Read {self.claude_read} Claude Code transcripts and {self.codex_read} "
            f"Codex sessions ({self.codex_compressed} compressed); skipped "
            f"{self.skipped} as unreadable. Antigravity usage is not counted."
        )


@dataclass
class UsageData:
    uses: list[SkillUse] = field(default_factory=list)
    stats: UsageStats = field(default_factory=UsageStats)


@dataclass
class SkillUsage:
    claude: int = 0
    codex: int = 0
    last_used: datetime | None = None

    @property
    def uses(self) -> int:
        return self.claude + self.codex


def _aware(when: datetime) -> datetime:
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return _aware(datetime.fromisoformat(value))
    except ValueError:
        return None


def _note(found: dict[str, datetime], name: str, when: datetime) -> None:
    if name not in found or when > found[name]:
        found[name] = when


def _json_objects(lines: Iterable[str], stats: UsageStats) -> Iterator[dict]:
    """Parse lines one at a time; a malformed line is counted and skipped."""
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except (ValueError, RecursionError):
            stats.bad_lines += 1
            continue
        if isinstance(obj, dict):
            yield obj
        else:
            stats.bad_lines += 1


def _line_time(obj: dict, fallback: datetime) -> datetime:
    return _parse_time(obj.get(EVENT_TIME_KEY)) or fallback


def _file_mtime(path: Path) -> datetime:
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)


# Claude Code transcripts


def _claude_blocks(obj: dict) -> list[dict]:
    message = obj.get(CC_MESSAGE_KEY)
    content = message.get(CC_CONTENT_KEY) if isinstance(message, dict) else None
    if isinstance(content, str):
        return [{CC_BLOCK_TYPE_KEY: "text", CX_TEXT_KEY: content}]
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    return []


def _claude_skill_names(tool_input: dict) -> list[str]:
    skill = tool_input.get(CC_SKILL_ARG_KEY)
    if not isinstance(skill, str) or not skill:
        return []
    if not skill.startswith(SHELF_PREFIX):
        return [skill]
    args = tool_input.get(CC_SKILL_ARGS_KEY)
    words = args.split() if isinstance(args, str) else []
    return words[:1]


def _claude_tool_names(block: dict) -> list[str]:
    tool_input = block.get(CC_TOOL_INPUT_KEY)
    if not isinstance(tool_input, dict):
        return []
    tool = block.get(CC_TOOL_NAME_KEY)
    if tool == CC_SKILL_TOOL:
        return _claude_skill_names(tool_input)
    if tool == CC_READ_TOOL:
        path = tool_input.get(CC_READ_PATH_KEY)
        match = SKILL_MD_PATH_RE.search(path.strip()) if isinstance(path, str) else None
        return [match.group(1)] if match else []
    return []


def _claude_command_names(text: str) -> list[str]:
    tagged = CC_COMMAND_TAG_RE.findall(text)
    if tagged:
        return tagged
    plain = CC_PLAIN_COMMAND_RE.match(text.strip())
    return [plain.group(1)] if plain else []


def _claude_line_names(obj: dict) -> list[str]:
    names: list[str] = []
    for block in _claude_blocks(obj):
        kind = block.get(CC_BLOCK_TYPE_KEY)
        if kind == "tool_use":
            names += _claude_tool_names(block)
        elif kind == "text" and obj.get(CC_LINE_TYPE_KEY) == "user":
            text = block.get(CX_TEXT_KEY)
            if isinstance(text, str):
                names += _claude_command_names(text)
    return names


def _claude_session_id(obj: dict) -> str:
    value = obj.get(CC_SESSION_ID_KEY)
    return value if isinstance(value, str) else ""


def _read_claude_transcript(path: Path, stats: UsageStats) -> list[SkillUse] | None:
    """The uses in one transcript, one per skill, or None when it is unreadable.

    The session is the lines' `sessionId`, so a subagent's transcript folds into its
    parent session; the file name stands in when no line carries one.
    """
    found: dict[str, datetime] = {}
    session = ""
    try:
        fallback = _file_mtime(path)
        with open(path, encoding="utf-8", errors="replace") as handle:
            for obj in _json_objects(handle, stats):
                session = session or _claude_session_id(obj)
                when = _line_time(obj, fallback)
                for name in _claude_line_names(obj):
                    _note(found, name, when)
    except OSError:
        return None
    session = session or path.stem
    return [SkillUse(n, "claude", session, w) for n, w in found.items()]


def iter_claude_uses(claude_config: Path, stats: UsageStats) -> Iterator[SkillUse]:
    """Skill uses from the transcripts under `projects/` (R25), streamed per file."""
    for path in sorted(claude_config.glob(CLAUDE_TRANSCRIPT_GLOB)):
        if not path.is_file():
            continue
        uses = _read_claude_transcript(path, stats)
        if uses is None:
            stats.skipped += 1
            continue
        stats.claude_read += 1
        yield from uses


# Codex sessions


def _zstd_module():  # noqa: ANN202 - the module only exists on Python 3.14+
    try:
        return importlib.import_module("compression.zstd")
    except ImportError:
        return None


def _zstd_module_lines(zstd, path: Path) -> Iterator[str]:  # noqa: ANN001
    with zstd.open(path, "rt", encoding="utf-8", errors="replace") as handle:
        try:
            yield from handle
        except zstd.ZstdError as exc:
            raise OSError(f"zstd: {exc}") from exc


def _zstdcat_lines(exe: str, path: Path) -> Iterator[str]:
    proc = subprocess.Popen(
        [exe, "-q", "--", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.stdout is None:
        raise OSError("zstdcat gave no output pipe")
    try:
        yield from proc.stdout
    finally:
        proc.stdout.close()
        returncode = proc.wait()
    if returncode != 0:
        raise OSError(f"zstdcat exited {returncode} on {path.name}")


def _codex_lines(path: Path) -> Iterator[str]:
    """Lines of a session, plain or zstd; raises OSError when it cannot be read."""
    if path.suffix != ".zst":
        with open(path, encoding="utf-8", errors="replace") as handle:
            yield from handle
        return
    zstd = _zstd_module()
    if zstd is not None:
        yield from _zstd_module_lines(zstd, path)
        return
    exe = shutil.which("zstdcat")
    if exe is None:
        raise OSError("no zstd support: Python 3.14 or the zstdcat tool is needed")
    yield from _zstdcat_lines(exe, path)


def _codex_call_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict | list):
        return json.dumps(value)
    return ""


def _codex_user_texts(payload: dict) -> list[str]:
    texts: list[object] = []
    ptype = payload.get(CX_PAYLOAD_TYPE_KEY)
    if ptype == CX_USER_EVENT_TYPE:
        texts.append(payload.get(CX_USER_EVENT_KEY))
    elif ptype == CX_MESSAGE_TYPE and payload.get(CX_ROLE_KEY) == CX_USER_ROLE:
        content = payload.get(CX_CONTENT_KEY)
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            texts += [b.get(CX_TEXT_KEY) for b in content if isinstance(b, dict)]
    return [
        t
        for t in texts
        if isinstance(t, str) and not t.lstrip().startswith(CX_INJECTED_PREFIXES)
    ]


def _codex_line_evidence(obj: dict) -> tuple[list[str], list[str]]:
    """The skills a line reads (tool calls) and the ones the owner mentions."""
    payload = obj.get(CX_PAYLOAD_KEY, obj)
    if not isinstance(payload, dict):
        return [], []
    ptype = payload.get(CX_PAYLOAD_TYPE_KEY)
    args_key = CX_CALL_ARGS_KEYS.get(ptype) if isinstance(ptype, str) else None
    if args_key:
        text = _codex_call_text(payload.get(args_key))
        return SKILL_MD_MENTION_RE.findall(text) + SKILLM_PATH_RE.findall(text), []
    mentions: list[str] = []
    for text in _codex_user_texts(payload):
        mentions += [m.rstrip(".-") for m in DOLLAR_MENTION_RE.findall(text)]
    return [], mentions


def _read_codex_session(path: Path, stats: UsageStats) -> list[SkillUse] | None:
    """The uses in one session, one per skill, or None when it is unreadable."""
    reads: dict[str, datetime] = {}
    mentions: dict[str, datetime] = {}
    try:
        fallback = _file_mtime(path)
        for obj in _json_objects(_codex_lines(path), stats):
            when = _line_time(obj, fallback)
            line_reads, line_mentions = _codex_line_evidence(obj)
            for name in line_reads:
                _note(reads, name, when)
            for name in line_mentions:
                _note(mentions, name, when)
    except (OSError, EOFError):
        return None
    if len(reads) > CATALOG_SWEEP_LIMIT:
        stats.catalog_sweeps += 1
        reads = {}
    for name, when in mentions.items():
        _note(reads, name, when)
    session = path.name.removesuffix(".zst").removesuffix(".jsonl")
    return [SkillUse(n, "codex", session, w) for n, w in reads.items()]


def iter_codex_uses(codex_home: Path, stats: UsageStats) -> Iterator[SkillUse]:
    """Skill uses from the sessions under `sessions/` (R25, R25a), per file."""
    paths = {p for pattern in CODEX_SESSION_GLOBS for p in codex_home.glob(pattern)}
    for path in sorted(paths):
        if not path.is_file():
            continue
        uses = _read_codex_session(path, stats)
        if uses is None:
            stats.skipped += 1
            continue
        stats.codex_read += 1
        stats.codex_compressed += path.suffix == ".zst"
        yield from uses


# Counts, state and tokens


def usage_collect(paths: Paths | None = None) -> UsageData:
    """Read every transcript and session once; the uses stay as the logs name them."""
    paths = paths or get_paths()
    data = UsageData()
    data.uses += iter_claude_uses(paths.claude_config, data.stats)
    data.uses += iter_codex_uses(paths.codex_home, data.stats)
    return data


def usage_counts(
    uses: Iterable[SkillUse],
    names: Iterable[str],
    aliases: Mapping[str, str] | None = None,
) -> dict[str, SkillUsage]:
    """Per skill name: sessions per harness and the newest use; zeros when unused.

    `aliases` maps a name as a log wrote it (a folder name) to the skill's name.
    """
    result = {name: SkillUsage() for name in names}
    seen: set[tuple[str, str, str]] = set()
    for use in uses:
        name = (aliases or {}).get(use.skill, use.skill)
        key = (use.harness, use.session, name)
        if name not in result or key in seen:
            continue
        seen.add(key)
        usage = result[name]
        if use.harness == "claude":
            usage.claude += 1
        else:
            usage.codex += 1
        if usage.last_used is None or use.when > usage.last_used:
            usage.last_used = use.when
    return result


def usage_state(
    last_used: datetime | None, installed_at: datetime | None, now: datetime
) -> str:
    """The R24 state: new, active, dormant or unused (D17, D69)."""
    day = 86400
    if (
        installed_at
        and (_aware(now) - _aware(installed_at)).total_seconds() < NEW_DAYS * day
    ):
        return "new"
    if last_used is None:
        return "unused"
    age = (_aware(now) - _aware(last_used)).total_seconds()
    return "active" if age < ACTIVE_DAYS * day else "dormant"


def usage_tokens(skill: Skill, tier: str) -> tuple[int | None, int | None]:
    """(tokens at the current tier, idle cost shown beside it), both estimates (R24).

    Installed: the idle cost, nothing beside it. Shelved: its name in the shelf's
    entries (R13, R24), with its idle cost beside it. Library: no cost, the idle
    cost beside it.
    """
    idle, _ = estimate_tokens(skill)
    if tier == "installed":
        return idle, None
    if tier == "shelved":
        return len(skill.name) // CHARS_PER_TOKEN, idle
    return None, idle


# --- Commands: Security ---


SCANNER_PKG = "cisco-ai-skill-scanner"
SCANNER_BIN = "skill-scanner"


# --- Commands: Infra ---


def cmd_doctor(_args: argparse.Namespace) -> int:
    issues: list[str] = []
    dupes: dict[str, list[str]] = {}

    # 1. Frontmatter checks + collect duplicates
    raw = _scan_all_raw()
    seen_names: dict[str, str] = {}  # name -> first repo label
    skills: list[Skill] = []
    for s in raw:
        repo = skill_repo_name(s)
        if s.name in seen_names:
            if s.name not in dupes:
                dupes[s.name] = [seen_names[s.name]]
            dupes[s.name].append(repo)
            continue
        seen_names[s.name] = repo
        skills.append(s)

    for s in skills:
        if not s.frontmatter.get("name"):
            issues.append(
                f"missing name in frontmatter: {s.name} ({skill_repo_name(s)})"
            )
        if not s.description:
            issues.append(f"missing description: {s.name} ({skill_repo_name(s)})")

    # 2. Broken symlinks in all scopes
    scopes: list[tuple[str, Path, str]] = [("global", get_paths().home, " -g")]
    root = find_project_root()
    if root:
        scopes.append(("project", root, ""))
    for scope, base, flag in scopes:
        for agent, sdir in sorted(detect_agents(base).items()):
            if not sdir.is_dir():
                continue
            for link in sorted(sdir.iterdir()):
                if _is_link(link) and not link.exists():
                    issues.append(
                        f"broken link: {scope}/{agent}/{link.name}"
                        f"  fix: skillm uninstall{flag} {link.name}"
                    )

    # 4. Library dirs with no skills
    library = get_paths().library
    if library.is_dir():
        for d in sorted(library.iterdir()):
            if not d.is_dir():
                continue
            sub = scan_tree(d, max_depth=2)
            if not sub and not find_skill(d):
                issues.append(
                    f"empty library repo: {d.name}  fix: skillm remove {d.name}"
                )

    return _report_doctor(issues, dupes)


def _report_doctor(issues: list[str], dupes: dict[str, list[str]]) -> int:
    """Write the doctor result (text or --json); exit 1 when there are issues."""
    lines = [""]
    if issues:
        lines += [f"{len(issues)} issue(s):", ""]
        lines += [f"  {issue}" for issue in issues]
    else:
        lines.append("No issues found.")
    if dupes:
        lines += [
            "",
            f"Duplicates ({len(dupes)} names across repos, handled by dedup):",
            "",
        ]
        lines += [
            f"  {name}: {', '.join(repos)}" for name, repos in sorted(dupes.items())
        ]
    lines.append("")
    data = {
        "issues": issues,
        "duplicates": [
            {"name": name, "repos": repos} for name, repos in sorted(dupes.items())
        ],
    }
    emit_result(data, "\n".join(lines))
    if not issues:
        return EXIT_OK
    return fail(
        CliError(
            KIND_ISSUES_FOUND,
            f"doctor found {len(issues)} issue(s)",
            hint="Each issue names its fix; run it, then repeat `skillm doctor`",
            context={"issues": len(issues)},
        )
    )


# --- Main ---

# One _add_<cmd>_parser(sub) function per command, registered by the decorator
# in definition order, so a new command adds a function and touches no shared line.
_SubParsers = argparse._SubParsersAction  # the type of parser.add_subparsers()
_PARSER_BUILDERS: list[Callable[[_SubParsers], None]] = []


def _parser_builder(
    fn: Callable[[_SubParsers], None],
) -> Callable[[_SubParsers], None]:
    _PARSER_BUILDERS.append(fn)
    return fn


@_parser_builder
def _add_list_parser(sub: _SubParsers) -> None:
    p = sub.add_parser("list", help="list available skills")
    p.add_argument("query", nargs="?", help="filter by name or description")
    p.add_argument(
        "--installed", action="store_true", help="show only installed skills"
    )
    p.set_defaults(func=cmd_list)


@_parser_builder
def _add_info_parser(sub: _SubParsers) -> None:
    p = sub.add_parser("info", help="show skill details")
    p.add_argument("skill", help="skill name")
    p.add_argument(
        "--from", dest="from_repo", help="show specific library repo version"
    )
    p.set_defaults(func=cmd_info)


@_parser_builder
def _add_install_parser(sub: _SubParsers) -> None:
    p = sub.add_parser("install", help="install skills")
    p.add_argument(
        "-g",
        "--global",
        action="store_true",
        dest="is_global",
        help="install globally",
    )
    p.add_argument(
        "--force", action="store_true", help="skip security scan for library skills"
    )
    p.add_argument(
        "--from", dest="from_repo", help="pick skill from specific library repo"
    )
    p.add_argument("skills", nargs="+", help="skill name(s)")
    p.set_defaults(func=cmd_install)


@_parser_builder
def _add_uninstall_parser(sub: _SubParsers) -> None:
    p = sub.add_parser("uninstall", help="uninstall skills")
    p.add_argument(
        "-g",
        "--global",
        action="store_true",
        dest="is_global",
        help="uninstall globally",
    )
    p.add_argument("skills", nargs="+", help="skill name(s)")
    p.set_defaults(func=cmd_uninstall)


@_parser_builder
def _add_add_parser(sub: _SubParsers) -> None:
    p = sub.add_parser("add", help="add skill repo or single skill to library")
    p.add_argument(
        "source",
        help="git URL, owner/repo, local path, or .md URL (single skill)",
    )
    p.add_argument("--npx", action="store_true", help="delegate to npx skills add")
    p.add_argument("--force", action="store_true", help="overwrite existing")
    p.set_defaults(func=cmd_add)


@_parser_builder
def _add_remove_parser(sub: _SubParsers) -> None:
    p = sub.add_parser("remove", help="remove from library")
    p.add_argument("name", help="repo/folder name in library/")
    p.set_defaults(func=cmd_remove)


@_parser_builder
def _add_update_parser(sub: _SubParsers) -> None:
    p = sub.add_parser("update", help="update library repos")
    p.add_argument("name", nargs="?", help="specific repo (default: all)")
    p.set_defaults(func=cmd_update)


@_parser_builder
def _add_doctor_parser(sub: _SubParsers) -> None:
    p = sub.add_parser("doctor", help="diagnose issues")
    p.set_defaults(func=cmd_doctor)


@_parser_builder
def _add_schema_parser(sub: _SubParsers) -> None:
    p = sub.add_parser(
        SCHEMA_COMMAND,
        help="print the command index or one command's contract as JSON",
        description=(
            "Print JSON only: with no argument the index (conformance claim, "
            "global flags, exit codes, every command); with a command path, "
            "that command's arguments, flags, effects and output schema."
        ),
    )
    p.add_argument(
        "path",
        nargs="*",
        help="command path, for example `doctor`; none prints the index",
    )
    p.set_defaults(func=cmd_schema)


_EPILOG = """\
Library warning:
  The library holds untrusted third-party skills. An agent must not open their
  files: it reaches them only through skillm (list, info, path). install,
  shelve and confirm need the owner's yes before --yes. Without --yes they only
  say what they would do, and an agent must ask the owner in this conversation
  before re-running with --yes.

Discovery:
  list [QUERY]              List available skills, optionally filter
  list --installed          Show installed skills (local + global)
  info SKILL                Show skill details

Install (default: local, -g for global):
  install [-g] SKILL [...]  Install skills (scans library skills first)
  install --from REPO SKILL Disambiguate when skill exists in multiple repos
  uninstall [-g] SKILL [..] Uninstall skills

Library:
  add SOURCE [--npx]        Add skill repo to library (git URL, owner/repo, local path)
  remove NAME               Remove repo from library
  update [NAME]             Update git-based library repos

Infrastructure:
  doctor                    Diagnose issues (--json prints its result as JSON)
  schema [COMMAND]          Print the command index or one command's contract as JSON

Output:
  Text by default, also when piped; --json prints one JSON document on stdout.
  An error is one JSON object on the last stderr line when --json is set or
  stderr is not a terminal. Commands outside the standard's conformance claim
  (see `skillm schema`) still print text under --json.
  Exit codes: 0 success, 1 failure, 2 usage error.

Introspection:
  skillm schema             JSON index of every command, with the conformance claim
  skillm schema COMMAND     JSON contract of one command
  skillm COMMAND --help     Help of one command"""


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="skillm",
        description="Skill manager for AI coding agents.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_EPILOG,
    )
    parser.add_argument(
        "-V", "--version", action="version", version=f"%(prog)s {__version__}"
    )
    _add_global_flags(parser, root=True)
    sub = parser.add_subparsers(dest="command")
    for add_parser in _PARSER_BUILDERS:
        add_parser(sub)
    # Every command accepts the global flags after its name too (D6a).
    for command_parser in set(sub.choices.values()):
        _add_global_flags(command_parser, root=False)
    return parser


def _json_requested(argv: Sequence[str]) -> bool:
    """True when --json appears before `--` (F2b): a usage error must honor it."""
    before = argv[: argv.index("--")] if "--" in argv else argv
    return "--json" in before


def _run(argv: Sequence[str]) -> int:
    parser = build_parser()
    if argcomplete:
        argcomplete.autocomplete(parser)

    args = parser.parse_args(argv)
    set_run_context(
        RunContext(
            json_output=args.json_output,
            yes=args.yes,
            dry_run=args.dry_run,
            argv=tuple(argv),
        )
    )

    if not args.command:
        parser.print_help()
        return EXIT_OK

    refuse_unsupported_dry_run(args.command)
    if args.skills_dir:
        set_sources_dir(args.skills_dir.resolve())

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
    )

    return args.func(args)


def _close_broken_pipe() -> int:
    """A reader closed stdout: stop writing quietly (O8), exit 0."""
    try:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except (OSError, ValueError):
        pass
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    set_run_context(RunContext(json_output=_json_requested(args), argv=tuple(args)))
    try:
        code = _run(args)
        sys.stdout.flush()
        return code
    except CliError as err:
        return emit_error(err)
    except KeyboardInterrupt:
        return emit_error(CliError(KIND_INTERRUPTED, "interrupted by the user"))
    except BrokenPipeError:
        return _close_broken_pipe()


if __name__ == "__main__":
    raise SystemExit(main())
