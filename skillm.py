#!/usr/bin/env python3
"""Skill manager for AI coding agents.

Manages per-project and global skill installation and the skill library.

Discovery:    path, list, info
Install:      install, uninstall, confirm
Shelves:      shelve, unshelve
Library:      add, remove, update
Dashboard:    dashboard
Infra:        doctor, schema
"""
# PYTHON_ARGCOMPLETE_OK

__version__ = "0.1.0"

import argparse
import errno
import hashlib
import importlib
import ipaddress
import itertools
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if sys.platform != "win32":
    import fcntl
from pathlib import Path
from typing import Any, NoReturn, Self
from urllib.parse import parse_qs, quote, urlparse, urlsplit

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

    @property
    def antigravity_conversations(self) -> Path:
        """Antigravity's conversation databases (R24c, read-only)."""
        return self.home / ".gemini" / "antigravity-cli" / "conversations"

    @property
    def usage_cache(self) -> Path:
        """What the usage readers took from each session file, by path, size and
        modification time (R45); safe to delete, it is rebuilt."""
        return self.skillm / "usage-cache.json"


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


def read_action_log() -> list[dict[str, Any]]:
    """The action log's records, oldest first (R26a).

    A missing log is an empty list and a malformed line is skipped. A log that exists
    but cannot be read raises OSError, so a caller that needs every record can refuse.
    """
    try:
        text = get_paths().action_log.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    records: list[dict[str, Any]] = []
    # Records end at a line feed only: a name may hold U+2028 or a lone CR, which
    # `splitlines()` would cut a record at.
    for line in text.split("\n"):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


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
ESTIMATE_READ_MAX = 1024 * 1024  # bytes of a SKILL.md a token estimate reads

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
KIND_SCAN_BLOCKED = "scan_blocked"  # a scan refused the skill; no confirmation helps
KIND_SCAN_FLAGGED = "scan_flagged"  # a warn or incomplete result waits for the owner
KIND_SCAN_FAILED = "scan_failed"  # a scan gave no result; retry, nothing was stored
KIND_NOT_INSTALLED = "not_installed"  # a library skill has no vetted copy yet (R19b)
KIND_VETTED_CHANGED = "vetted_changed"  # a vetted copy fails its hash check (R19b)
KIND_VETTED_MISSING = "vetted_missing"  # a recorded vetted copy is gone (R19c)
TOOL_KINDS = frozenset(
    {
        KIND_ISSUES_FOUND,
        KIND_SCAN_BLOCKED,
        KIND_SCAN_FLAGGED,
        KIND_SCAN_FAILED,
        KIND_NOT_INSTALLED,
        KIND_VETTED_CHANGED,
        KIND_VETTED_MISSING,
    }
)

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
    # JSON because the command's non-TTY default says so and stdout is not a terminal
    # (O2c); it changes the result only, never the error format, which follows stderr.
    json_default: bool = False
    yes: bool = False
    dry_run: bool = False
    argv: tuple[str, ...] = ()


_run_context = RunContext()


def run_context() -> RunContext:
    return _run_context


def set_run_context(ctx: RunContext) -> None:
    global _run_context
    _run_context = ctx


# C0 and C1 controls except LF and TAB, the line and paragraph separators, and the
# bidirectional controls that reorder what a terminal shows.
_CONTROL_CHARS = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028\u2029"
    "\u202a-\u202e\u2066-\u2069]"
)


def _escape_one(char: str) -> str:
    code = ord(char)
    return f"\\x{code:02x}" if code < 0x100 else f"\\u{code:04x}"


def escape_controls(text: str) -> str:
    """Show ESC, C1, bidi and other control characters as text (O3d); keep LF and TAB."""
    return _CONTROL_CHARS.sub(lambda m: _escape_one(m.group()), text)


def scanner_text(text: str) -> str:
    """Text a scanner or a model produced, on one line: every control character,
    newline and bidi mark is a visible escape, so it cannot pass for a line the
    program wrote."""
    return escape_controls(text.replace("\n", "\\n").replace("\t", "\\t"))


def emit_result(data: Mapping[str, object], text: str = "") -> None:
    """Write the result of a command to stdout: JSON with --json, else `text`."""
    ctx = run_context()
    if ctx.json_output or ctx.json_default:
        sys.stdout.write(json.dumps(data, ensure_ascii=True) + "\n")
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
        line = json.dumps(err.document(), ensure_ascii=True)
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

    def parse_known_args(  # type: ignore[override]
        self, args: Sequence[str] | None = None, namespace: Any = None
    ) -> Any:
        given = sys.argv[1:] if args is None else args
        return super().parse_known_args(_confirm_ids_apart(given), namespace)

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
    # O2a: only when the command's default differs from the tool-wide one.
    format_defaults: dict[str, str] | None = None
    retained: str | None = None  # why a non-conforming command stays (B2a)


EFFECTS = ("read_only", "idempotent", "non_idempotent")
COMMAND_META: dict[str, CommandMeta] = {}


def register_command_meta(name: str, meta: CommandMeta) -> None:
    """Describe the command `name` (its full path) for `skillm schema`."""
    if meta.effects not in EFFECTS:
        raise ValueError(f"{name}: effects must be one of {EFFECTS}")
    COMMAND_META[name] = meta


# O2a, O2c: text at a terminal, JSON when stdout is not one, for every command that has
# JSON output (action commands too). A command that differs declares its own pair.
TOOL_FORMAT_DEFAULTS = {"tty": "text", "non_tty": "json"}
TEXT_FORMAT_DEFAULTS = {"tty": "text", "non_tty": "text"}

_FALLBACK_META = CommandMeta(
    effects="non_idempotent",
    conforming=False,
    retained="not described yet: no register_command_meta call",
    format_defaults=TEXT_FORMAT_DEFAULTS,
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
    if meta.format_defaults:
        detail["format_defaults"] = meta.format_defaults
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
        "format_defaults": dict(TOOL_FORMAT_DEFAULTS),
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
    ("add", "non_idempotent"),
    ("remove", "non_idempotent"),
):
    register_command_meta(
        _name,
        CommandMeta(
            effects=_effects,
            conforming=False,
            retained=_PROTOTYPE_TEXT,
            format_defaults=TEXT_FORMAT_DEFAULTS,
        ),
    )

_LINK_RESULT_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["folder", "path", "status"],
    "properties": {
        "folder": {"type": "string"},
        "path": {"type": "string"},
        "status": {"type": "string"},
        "message": {"type": "string"},
    },
}
_LINK_CALL_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["scope", "dry_run", "skills", "failed"],
    "properties": {
        "scope": {"type": "string", "enum": ["global", "project"]},
        "dry_run": {"type": "boolean"},
        "failed": {"type": "integer"},
        "skills": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["skill", "ok", "links"],
                "properties": {
                    "skill": {"type": "string"},
                    "ok": {"type": "boolean"},
                    "target": {"type": "string"},
                    "unshelved_from": {"type": "string"},
                    "notes": {"type": "array", "items": {"type": "string"}},
                    "kept_links": {"type": "array", "items": {"type": "string"}},
                    "links": {"type": "array", "items": _LINK_RESULT_SCHEMA},
                    "error": {
                        "type": "object",
                        "required": ["kind", "message"],
                        "properties": {
                            "kind": {"type": "string"},
                            "message": {"type": "string"},
                            "hint": {"type": "string"},
                        },
                    },
                },
            },
        },
    },
}

register_command_meta(
    "install",
    CommandMeta(
        effects="idempotent",
        confirm=True,
        output=_LINK_CALL_SCHEMA,
        output_description=(
            "One entry per named skill, each with one link result per install "
            "folder (`status`: installed, copied, already_installed, would_install, "
            "replaced, would_replace, not_a_link, failed; `not_a_link` is a "
            "warning, not a failure); also written when a skill failed."
        ),
        exit_codes={
            "1": "failure: at least one named skill failed (R10a), or a library "
            "skill was named without --yes (R46)"
        },
    ),
)
register_command_meta(
    "confirm",
    CommandMeta(
        effects="idempotent",
        confirm=True,
        output={
            "type": "object",
            "required": ["skill", "verdict", "changed", "dry_run"],
            "properties": {
                "skill": {"type": "string"},
                "verdict": {
                    "type": "string",
                    "enum": ["pass", "warn", "block", "incomplete"],
                },
                "confirmed_at": {"type": ["string", "null"]},
                "changed": {"type": "boolean"},
                "dry_run": {"type": "boolean"},
            },
        },
        output_description=(
            "The confirmation of the skill's last stored warn or incomplete scan "
            "result; `changed` is false when it was already confirmed or under "
            "--dry-run."
        ),
        exit_codes={
            "1": "failure: no stored result to confirm, a pass or a block, or no --yes"
        },
    ),
)
register_command_meta(
    "uninstall",
    CommandMeta(
        effects="idempotent",
        output=_LINK_CALL_SCHEMA,
        output_description=(
            "One entry per named skill, each with one link result per install "
            "folder (`status`: removed, would_remove, absent, not_a_link, failed)."
        ),
        exit_codes={
            "1": "failure: the scope has no install folder, or a removal failed"
        },
    ),
)


# --- Data ---

# Skill.source of a skill found only in a project root install folder (R19)
SOURCE_PROJECT = "project"


@dataclass
class Skill:
    name: str
    path: Path
    description: str | None = None
    source: str = "local"
    helpers: list[str] = field(default_factory=list)
    frontmatter: dict[str, str] = field(default_factory=dict)
    shadowed: bool = False  # set by mark_shadowed(): another skill of this name wins
    name_rejected: bool = (
        False  # the frontmatter name was unsafe; the folder name is used
    )

    @property
    def origin(self) -> str:
        """`third-party` for a library skill, `project` for one found only in the
        project root's install folders (a cloned repo controls them, R19), `own` for
        every other (Terms, D99)."""
        if self.source == "library":
            return "third-party"
        return "project" if self.source == SOURCE_PROJECT else "own"


# --- Core ---


# F10: the frontmatter is read from at most this much of a SKILL.md, so a hostile
# file cannot make the parser slow; a block that does not close inside it is no
# frontmatter.
FRONTMATTER_MAX_BYTES = 64 * 1024
FRONTMATTER_MAX_LINES = 1000

_BLOCK_HEADER = re.compile(r"^([|>])[+-]?[0-9]?[+-]?\s*(#.*)?$")


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip())


def _read_block_scalar(
    lines: list[str], i: int, key_indent: int, header: str
) -> tuple[str, int]:
    """Read a YAML block scalar body that starts at lines[i].

    The body is every following blank line or line indented deeper than the key.
    Folded (`>`) joins the lines of a paragraph with a space and keeps a blank
    line as a newline; literal (`|`) keeps the line breaks. Chomping and indent
    indicators are accepted, but trailing newlines are always dropped.
    """
    body: list[str] = []
    while i < len(lines) and (
        not lines[i].strip() or _indent_of(lines[i]) > key_indent
    ):
        body.append(lines[i])
        i += 1
    content = [ln for ln in body if ln.strip()]
    if not content:
        return "", i
    base = min(_indent_of(ln) for ln in content)
    stripped = [ln[base:].rstrip() if ln.strip() else "" for ln in body]
    if header.startswith("|"):
        return "\n".join(stripped).strip("\n"), i
    paragraphs: list[list[str]] = [[]]
    for ln in stripped:
        if ln:
            paragraphs[-1].append(ln)
        elif paragraphs[-1]:
            paragraphs.append([])
    return "\n".join(" ".join(p) for p in paragraphs if p), i


def _find_closing_quote(text: str, quote: str, start: int = 1) -> int:
    """Index of the quote that closes a quoted string, scanning from `start`, or -1.

    `text[0]` is the opening quote when start is 1; a continuation line is scanned
    from 0.
    """
    i = start
    while i < len(text):
        ch = text[i]
        if quote == '"' and ch == "\\":
            i += 2
            continue
        if ch == quote:
            if quote == "'" and text[i + 1 : i + 2] == "'":
                i += 2
                continue
            return i
        i += 1
    return -1


def _read_quoted(lines: list[str], i: int, first: str) -> tuple[str, int]:
    """Join a quoted string that continues past its first line.

    Returns (first, i) unchanged when no later line closes the quote, so a stray
    quote cannot swallow the keys after it. The quotes stay in the result, as for
    a one-line value; find_skill removes them.
    """
    quote = first[0]
    parts = [first]
    for j in range(i, len(lines)):
        part = lines[j].strip()
        parts.append(part)
        if _find_closing_quote(part, quote, 0) != -1:
            return " ".join(p for p in parts if p), j + 1
    return first, i


def unquote(value: str) -> str:
    """Remove one pair of matching quotes around a frontmatter value."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        inner = value[1:-1]
        return inner.replace("''", "'") if value[0] == "'" else inner
    return value


def _frontmatter_lines(content: str) -> list[str] | None:
    """The lines between the opening `---` line and the next line that starts with
    `---`, found in one pass over at most FRONTMATTER_MAX_BYTES and
    FRONTMATTER_MAX_LINES; None when there is no such block inside both limits."""
    pieces = content[:FRONTMATTER_MAX_BYTES].split("\n", FRONTMATTER_MAX_LINES + 1)
    if not pieces or pieces[0].rstrip() != "---":
        return None
    body: list[str] = []
    for piece in pieces[1 : FRONTMATTER_MAX_LINES + 1]:
        line = piece.rstrip("\r")
        if line.startswith("---"):
            return body
        body.append(line)
    return None


def parse_frontmatter(content: str) -> dict[str, str]:
    """Read `key: value` lines of the leading frontmatter block (spec R33).

    A value written as a folded or literal block scalar, or as a quoted string
    over several lines, is read as its full text. A one-line value is returned
    as written, quotes included.
    """
    lines = _frontmatter_lines(content)
    if lines is None:
        return {}
    fm: dict[str, str] = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        value = value.strip()
        header = _BLOCK_HEADER.match(value)
        if header:
            value, i = _read_block_scalar(lines, i, _indent_of(line), header.group(1))
        elif not value:  # a nested mapping: its keys must not set top-level ones
            _, i = _read_block_scalar(lines, i, _indent_of(line), ">")
        elif (
            value.startswith(('"', "'")) and _find_closing_quote(value, value[0]) == -1
        ):
            value, i = _read_quoted(lines, i, value)
        fm[key.strip()] = value
    return fm


_WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$", re.I)


def safe_folder_name(name: str) -> bool:
    """One safe path component, for a skill name and for a folder name alike (F9).

    Not empty, hidden, over 255 characters or ending in a dot or a space; no
    separator, `..`, `:` (drive and stream syntax) or control character; and not
    a Windows reserved device name such as `CON` or `com1.txt`.
    """
    return (
        bool(name)
        and len(name) <= 255
        and not name.startswith(".")
        and not name.endswith((".", " "))
        and ".." not in name
        and not re.search(r"[/\\:\x00-\x1f\x7f]", name)
        and not _WINDOWS_RESERVED.match(name)
    )


def _read_skill_head(skill_file: Path) -> str | None:
    """The first bytes of SKILL.md as text; None when it cannot be read (F10)."""
    try:
        with skill_file.open("rb") as handle:
            head = handle.read(FRONTMATTER_MAX_BYTES)
    except OSError:
        return None
    return head.decode("utf-8", errors="replace")


def _in_library(path: Path) -> bool:
    """True for the library folder and anything below it, by its own path or by where
    it resolves to (a source link into the library counts)."""
    library = get_paths().library
    if Path(os.path.abspath(path)).is_relative_to(os.path.abspath(library)):
        return True
    return path.resolve().is_relative_to(library.resolve())


def library_chain_problem() -> str | None:
    """Why the skillm folder or the library is a link, or has one above it (F11)."""
    paths = get_paths()
    return link_free_problem(paths.skillm, paths.home) or link_free_problem(
        paths.library, paths.home
    )


def managed_folder_problems() -> list[str]:
    """Why a writing command must not touch the library: the skillm folder or the
    library is a link or sits below one, or a clone root in it is a link (F11, F12)."""
    chain = library_chain_problem()
    if chain:
        return [chain]
    library = get_paths().library
    if not library.is_dir():
        return []
    return [f"{e} is a link" for e in sorted(library.iterdir()) if e.is_symlink()]


def find_skill(dir_path: Path) -> Skill | None:
    if _is_git_name(dir_path.name):
        return None
    skill_file = dir_path / "SKILL.md"
    in_library = _in_library(dir_path)
    if in_library and (skill_file.is_symlink() or library_chain_problem()):
        return None
    if not skill_file.is_file():
        return None
    head = _read_skill_head(skill_file)
    if head is None:
        return None
    fm = parse_frontmatter(head)
    declared = unquote(fm.get("name", ""))
    rejected = bool(declared) and not safe_folder_name(declared)
    name = declared if declared and not rejected else dir_path.name
    if not safe_folder_name(name):
        return None  # neither the declared name nor the folder name can be an identity
    desc = unquote(fm["description"]) if fm.get("description") else None
    source = "library" if in_library else "local"
    helpers = sorted(h for h in HELPER_DIRS if (dir_path / h).is_dir())
    return Skill(
        name=name,
        path=dir_path,
        description=desc,
        source=source,
        helpers=helpers,
        frontmatter=fm,
        name_rejected=rejected,
    )


def scan_tree(base: Path, depth: int = 0, max_depth: int = 3) -> list[Skill]:
    """Find skills under `base`. Inside the library a folder link is not a skill and
    is not descended into, so a clone cannot pass an outside folder off as one of
    its skills (F11); elsewhere, links are followed."""
    if depth > max_depth or not base.is_dir():
        return []
    skip_links = _in_library(base)
    if skip_links and library_chain_problem():
        return []
    skills: list[Skill] = []
    for item in sorted(base.iterdir()):
        if not item.is_dir() or item.name in IGNORED_DIRS or item.name.startswith("."):
            continue
        if _is_git_name(item.name):
            continue
        if skip_links and item.is_symlink():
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
    source_rank = {"library": 1, SOURCE_PROJECT: 2}.get(skill.source, 0)
    skill_file = skill.path / "SKILL.md"
    size = skill_file.stat().st_size if skill_file.is_file() else 0
    return (source_rank, -size)


def _scan_all_raw() -> list[Skill]:
    """Scan the three roots of spec R1, no dedup: sources, rescued, library."""
    paths = get_paths()
    return (
        scan_tree(paths.sources) + scan_tree(paths.rescued) + scan_tree(paths.library)
    )


def _group_by_name(raw: list[Skill]) -> dict[str, list[Skill]]:
    """Group skills by name, each group sorted by the shared-name rule (R3)."""
    groups: dict[str, list[Skill]] = {}
    for s in raw:
        groups.setdefault(s.name, []).append(s)
    for copies in groups.values():
        copies.sort(key=_skill_priority)
    return groups


def mark_shadowed(raw: list[Skill]) -> list[Skill]:
    """Set `shadowed` on every skill the shared-name rule (R3) does not pick.

    Returns the same skills in their input order, so `list --json` (R43c) can
    show each of them with the shadowed ones marked.
    """
    for copies in _group_by_name(raw).values():
        copies[0].shadowed = False
        for dup in copies[1:]:
            dup.shadowed = True
            log.debug(
                f"Duplicate '{dup.name}' at {dup.path}, shadowed by {copies[0].path}"
            )
    return raw


def scan_all_marked() -> list[Skill]:
    """Every skill of the three roots, the shadowed ones marked."""
    return mark_shadowed(_scan_all_raw())


def _dedup_skills(raw: list[Skill]) -> list[Skill]:
    """Deduplicate skills by name, keeping the highest-priority one."""
    return [copies[0] for copies in _group_by_name(raw).values()]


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
    paths = get_paths()
    for root in (paths.sources, paths.rescued):
        try:
            rel = skill.path.resolve().relative_to(root.resolve())
        except ValueError:
            continue
        return rel.parts[0] if rel.parts else skill.name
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


def _create_junction(link: Path, target: Path) -> bool:
    """Make an NTFS junction with the system call, never through a shell: a skill name
    can hold `&` or `%`, which `cmd` would read as syntax. False where it cannot be."""
    if sys.platform != "win32":
        return False
    try:
        winapi = importlib.import_module("_winapi")
        winapi.CreateJunction(str(target), str(link))
    except (ImportError, AttributeError, OSError):
        return False
    return True


def _create_link(link: Path, target: Path) -> None:
    """Create a directory link: symlink on Unix, junction on Windows, copy as fallback."""
    # Try symlink first (works everywhere if permissions allow)
    try:
        link.symlink_to(target, target_is_directory=True)
        return
    except OSError:
        pass
    # On Windows, fall back to an NTFS junction (no admin required)
    if _create_junction(link, target):
        return
    # Fallback: copy directory (loses live-edit)
    shutil.copytree(target, link)
    log.warning(f"Copied (no symlink/junction support): {home_short(link)}")


def _is_link(path: Path) -> bool:
    """Check if path is a symlink or junction."""
    return path.is_symlink() or os.path.isjunction(path)


def _remove_link(link: Path) -> None:
    """Remove a symlink, junction, or copied directory."""
    if link.is_symlink():
        link.unlink()
    elif os.path.isjunction(link):
        os.rmdir(link)  # a junction goes without touching what it points to
    elif link.is_dir():
        shutil.rmtree(link)
    elif link.is_file():
        link.unlink()


def home_short(p: Path) -> str:
    return str(p).replace(str(get_paths().home), "~")


# `git@host:owner/repo.git`, the scp-like form of an ssh git URL.
_SCP_LIKE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*@[A-Za-z0-9][A-Za-z0-9.-]*:[^\s-][^\s]*$"
)


def classify_source(source: str) -> tuple[str, str]:
    """Classify add source as git URL, GitHub shorthand, local path, or raw URL."""
    if _SCP_LIKE.match(source):
        return "git", source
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
    idle, active, _approximate = estimate_tokens_marked(skill)
    return idle, active


def estimate_tokens_marked(skill: Skill) -> tuple[int, int, bool]:
    """`estimate_tokens` and whether the active figure is approximate: at most
    ESTIMATE_READ_MAX bytes of `SKILL.md` are read, and a larger file is estimated
    from its size in bytes."""
    skill_file = skill.path / "SKILL.md"
    if not skill_file.is_file():
        return 0, 0, False
    try:
        with skill_file.open("rb") as handle:
            raw = handle.read(ESTIMATE_READ_MAX + 1)
            size = os.fstat(handle.fileno()).st_size
    except OSError:
        return idle_tokens(skill), 0, False
    if len(raw) > ESTIMATE_READ_MAX:
        return idle_tokens(skill), size // CHARS_PER_TOKEN, True
    content = raw.decode("utf-8", errors="replace")
    return idle_tokens(skill), len(content) // CHARS_PER_TOKEN, False


def idle_tokens(skill: Skill) -> int:
    """The cost of a skill's listing line, estimated from what `find_skill` read of
    its frontmatter (a bounded head), never from the whole file."""
    # Reconstruct what agents see on startup (name + description + triggers)
    idle_parts = [f"- {skill.name}"]
    if skill.description:
        idle_parts.append(skill.description)
    return sum(len(p) for p in idle_parts) // CHARS_PER_TOKEN


def repo_name_from_url(url: str) -> str:
    return url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")


def _repo_url(skill: Skill) -> str | None:
    """Get full remote URL for a library skill."""
    repo_name = library_repo_name(skill)
    if not repo_name:
        return None
    repo_dir = get_paths().library / repo_name
    if not (repo_dir / ".git").is_dir():
        return None
    try:
        result = subprocess.run(
            _git_args(repo_dir, "config", "--get", "remote.origin.url"),
            capture_output=True,
            text=True,
            env=_git_env(),
        )
    except (CopyError, OSError):
        return None
    if result.returncode != 0:
        return None
    url = result.stdout.strip()
    if url.endswith(".git"):
        url = url[:-4]
    return url


# --- Commands: Install / Uninstall ---


def resolve_skill(name: str, from_repo: str | None) -> Skill | CliError:
    """Resolve a skill name to one skill by the shared-name rule (R3, R3a, R3b).

    A name no skill has, or a shared name given without `--from`, is returned as a
    CliError that names the way out; the caller skips that skill and goes on.
    """
    all_matches = find_all_by_name(name)
    if not all_matches:
        return CliError(
            KIND_NOT_FOUND,
            f"'{name}' not found. Run 'skillm list' to see available.",
            next_argv=["skillm", "list"],
        )

    if from_repo:
        filtered = [s for s in all_matches if skill_repo_name(s) == from_repo]
        if not filtered:
            repos = [skill_repo_name(s) for s in all_matches]
            return CliError(
                KIND_NOT_FOUND,
                f"'{name}' not found in '{from_repo}'. Available in: {', '.join(repos)}",
            )
        return min(filtered, key=_skill_priority)

    if len(all_matches) > 1:
        return _shared_name_error(name, all_matches)
    return all_matches[0]


def _shared_name_error(name: str, matches: list[Skill]) -> CliError:
    """The R3a refusal: one line per candidate with its top folder."""
    lines: list[str] = []
    candidates: list[dict[str, object]] = []
    for s in sorted(matches, key=_skill_priority):
        _, active = estimate_tokens(s)
        lines.append(
            f"--from {skill_repo_name(s)}  ({s.origin}, ~{active} active "
            f"tokens, {home_short(s.path)})"
        )
        candidates.append(
            {"from": skill_repo_name(s), "origin": s.origin, "path": str(s.path)}
        )
    return CliError(
        KIND_CONFLICT,
        f"'{name}' is shared by {len(matches)} skills, skipped. "
        "Use --from <top folder> to pick one.",
        hint="\n".join(lines),
        context={"candidates": candidates},
    )


@dataclass(frozen=True)
class TargetOptions:
    """What `prepare_target` and the scan gate need from the command line."""

    force: bool = False  # skip both scans (R10, R10b)
    confirm: bool = (
        False  # --confirm[=ID]: confirm a stored flagged result this run reuses
    )
    confirm_id: str | None = None  # --confirm=ID: only the stored result with this id
    eu: bool = False  # --eu: the model scan goes to OpenRouter's EU endpoint (R10e)
    command: str = "install"  # the command a printed `--confirm --yes` repeats
    repeat_flags: tuple[str, ...] = ()  # the flags of this run the repeat carries


def prepare_outcome(skill: Skill, opts: TargetOptions) -> "GateOutcome":
    """The folder an install folder links to, with the notes to show the owner: an own
    skill's resolved real folder (R7); for a library skill its vetted copy, made by
    the scan gate (R10 to R35), with the scan notes (R10h) and the links left out of
    the copy (R10f). A library skill needs `--yes` (R46): the gate refuses without it,
    and the caller asks first with `require_library_yes`."""
    if skill.source == "library":
        return scan_gate(skill, opts)
    return GateOutcome(target=skill.path.resolve())


def prepare_target(skill: Skill, opts: TargetOptions) -> Path | CliError:
    """`prepare_outcome` without the notes, for a caller that wants the folder only."""
    outcome = prepare_outcome(skill, opts)
    return outcome.error or outcome.target  # type: ignore[return-value]


# Harness folders `install` never writes: Claude Code is written by default when
# its folder exists, Codex reads the shared folder instead (R5a, R6a).
_DEFAULT_AGENTS = frozenset({"claude-code", "codex"})


def extra_agent_names() -> list[str]:
    """The harnesses `--agent` accepts: the table minus the ones written by default
    or never (R6a)."""
    return sorted(set(AGENT_CONFIGS) - _DEFAULT_AGENTS)


@dataclass(frozen=True)
class InstallScope:
    """The install folders one call writes, global or of the project root."""

    label: str  # "global" or "project"
    folders: list[Path]


def resolve_scope(
    *, project: bool, agent: str | None = None, for_install: bool = True
) -> InstallScope | CliError:
    """The install folders of the scope (R5, R6, R6a, R9, D103).

    Global: the shared folder, and the Claude Code folder when its parent exists
    (always for `uninstall`, which only reads what is there). Project: the project
    root's `.agents/skills` and `.claude/skills`. `agent` adds one more harness.
    """
    if agent is not None and agent not in extra_agent_names():
        return CliError(
            KIND_INVALID_INPUT,
            f"--agent '{agent}' is not accepted: claude-code and the shared folder "
            "are written by default, and codex is never written (R5a)",
            hint=f"Accepted: {', '.join(extra_agent_names())}",
        )
    paths = get_paths()
    if project:
        root = find_project_root()
        if root is None:
            return CliError(
                KIND_PRECONDITION_FAILED,
                "--project needs a project root: no folder with .git at or above "
                "the working directory (the home folder never counts)",
                hint="Run it inside a git repository, or drop --project for global",
            )
        claude, shared = root / ".claude" / "skills", root / ".agents" / "skills"
        use_claude = True
        extra = root / AGENT_CONFIGS[agent] if agent else None
    else:
        claude, shared = paths.claude_skills, paths.shared_skills
        use_claude = paths.claude_config.is_dir() or not for_install
        extra = _agent_global_dir(agent) if agent else None
    folders = ([claude] if use_claude else []) + [shared] + ([extra] if extra else [])
    return InstallScope("project" if project else "global", folders)


# Per-folder outcomes. Only `failed` is a failure; `not_a_link` is a warning (R8, R9).
LINK_INSTALLED = "installed"
LINK_COPIED = "copied"
LINK_ALREADY = "already_installed"
LINK_WOULD_INSTALL = "would_install"
LINK_REPLACED = "replaced"
LINK_WOULD_REPLACE = "would_replace"
LINK_FAILED = "failed"
LINK_REMOVED = "removed"
LINK_WOULD_REMOVE = "would_remove"
LINK_ABSENT = "absent"
LINK_NOT_A_LINK = "not_a_link"
LINK_STATUSES = (
    LINK_INSTALLED,
    LINK_COPIED,
    LINK_ALREADY,
    LINK_WOULD_INSTALL,
    LINK_REPLACED,
    LINK_WOULD_REPLACE,
    LINK_FAILED,
    LINK_REMOVED,
    LINK_WOULD_REMOVE,
    LINK_ABSENT,
    LINK_NOT_A_LINK,
)
_LINK_FAILURE_KINDS = {LINK_FAILED: KIND_OPERATION_FAILED}


@dataclass(frozen=True)
class LinkResult:
    """What one install folder got for one skill."""

    folder: Path
    path: Path
    status: str
    message: str = ""

    def as_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "folder": str(self.folder),
            "path": str(self.path),
            "status": self.status,
        }
        if self.message:
            data["message"] = self.message
        return data


@dataclass
class SkillResult:
    """What one named skill got: a skill-level error, or one result per folder."""

    skill: str
    target: Path | None = None
    error: CliError | None = None
    links: list[LinkResult] = field(default_factory=list)
    unshelved_from: str | None = None  # the topic a global install took it off (R11d)
    notes: list[str] = field(default_factory=list)  # scan results, left-out links
    kept_links: list[str] = field(default_factory=list)  # R52: links added in sources

    @property
    def failure(self) -> CliError | None:
        """Why this skill counts as failed for the exit rule (R10a), else None."""
        if self.error:
            return self.error
        for link in self.links:
            kind = _LINK_FAILURE_KINDS.get(link.status)
            if kind:
                return CliError(kind, link.message)
        return None

    def as_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "skill": self.skill,
            "ok": self.failure is None,
            "links": [link.as_dict() for link in self.links],
        }
        if self.target is not None:
            data["target"] = str(self.target)
        if self.unshelved_from is not None:
            data["unshelved_from"] = self.unshelved_from
        if self.notes:
            data["notes"] = list(self.notes)
        if self.kept_links:
            data["kept_links"] = list(self.kept_links)
        failure = self.failure
        if failure:
            error: dict[str, object] = {
                "kind": failure.kind,
                "message": failure.message,
            }
            if failure.hint:
                error["hint"] = failure.hint
            data["error"] = error
        return data


def _log_change(
    action: str, skill: str, folder: Path, target: Path | str
) -> str | None:
    """Append the R26a line; the problem text when it cannot be written."""
    try:
        append_action_log(action, skill, os.path.abspath(folder), target)
    except OSError as err:
        return (
            f"{action} of '{skill}' in {home_short(folder)} was made but the action "
            f"log cannot be written: {err.strerror or err}"
        )
    return None


def _replace_link(link: Path, target: Path) -> None:
    """Swap the link `link` for one to `target`: the new link is made beside it and
    renamed over it, so the name never goes missing (R8). A copy or a junction cannot
    be renamed over a link; then the old link goes first."""
    temp = link.with_name(f".{link.name}.skillm-{os.getpid()}")
    if _is_link(temp):
        _remove_link(temp)
    _create_link(temp, target)
    try:
        os.replace(temp, link)
        return
    except OSError:
        pass
    try:
        _remove_link(link)
        os.replace(temp, link)
    except (OSError, subprocess.CalledProcessError):
        if os.path.lexists(temp):
            _remove_link(temp)
        raise


def _link_one(
    name: str, target: Path, folder: Path, dry_run: bool, action: str = "install"
) -> LinkResult:
    """Link `target` as `name` in `folder` (R7, R8): a link to another folder, or a
    broken one, is replaced; a real folder or file is left alone with a warning."""
    link = folder / name
    old = link.resolve() if _is_link(link) else None
    if old is not None and old == target.resolve():
        return LinkResult(folder, link, LINK_ALREADY)
    if old is None and os.path.lexists(link):
        message = f"{home_short(link)} is not a link, skipping"
        return LinkResult(folder, link, LINK_NOT_A_LINK, message)
    was = f"was a link to {home_short(old)}" if old is not None else ""
    if dry_run:
        return LinkResult(
            folder, link, LINK_WOULD_INSTALL if old is None else LINK_WOULD_REPLACE, was
        )
    try:
        folder.mkdir(parents=True, exist_ok=True)
        (_create_link if old is None else _replace_link)(link, target)
    except (OSError, subprocess.CalledProcessError) as err:
        detail = getattr(err, "strerror", None) or err
        message = f"cannot link {home_short(link)}: {detail}"
        return LinkResult(folder, link, LINK_FAILED, message)
    problem = _log_change(action, name, folder, target)
    if problem:
        return LinkResult(folder, link, LINK_FAILED, problem)
    if not _is_link(link):
        return LinkResult(folder, link, LINK_COPIED, was)
    return LinkResult(
        folder, link, LINK_INSTALLED if old is None else LINK_REPLACED, was
    )


def install_into_folders(
    name: str,
    target: Path,
    folders: Sequence[Path],
    *,
    dry_run: bool = False,
    action: str = "install",
) -> list[LinkResult]:
    """Link `target` as `name` into every folder; one result per folder.

    Idempotent (R8): a link to the same folder is `already_installed`; a link to
    another folder, or a broken one, is `replaced` atomically; a real folder or file
    is `not_a_link`, left alone, a warning and no failure. A link that cannot be
    made becomes a copy and the result says `copied` (R7). Every link made is logged
    (R26a) under `action` (`shelve` for the shelf link folder). With `dry_run` nothing
    is written.
    """
    return [_link_one(name, target, folder, dry_run, action) for folder in folders]


def _link_text(link: Path) -> str:
    """Where a link points, as the action log's target."""
    try:
        return os.readlink(link)
    except OSError:
        return str(link)


def _unlink_one(
    name: str, folder: Path, dry_run: bool, action: str = "uninstall"
) -> LinkResult:
    link = folder / name
    if not os.path.lexists(link):
        return LinkResult(folder, link, LINK_ABSENT)
    if not _is_link(link):
        message = f"{home_short(link)} is not a link, skipping"
        return LinkResult(folder, link, LINK_NOT_A_LINK, message)
    if dry_run:
        return LinkResult(folder, link, LINK_WOULD_REMOVE)
    target = _link_text(link)
    try:
        _remove_link(link)
    except (OSError, subprocess.CalledProcessError) as err:
        detail = getattr(err, "strerror", None) or err
        message = f"cannot remove {home_short(link)}: {detail}"
        return LinkResult(folder, link, LINK_FAILED, message)
    problem = _log_change(action, name, folder, target)
    if problem:
        return LinkResult(folder, link, LINK_FAILED, problem)
    return LinkResult(folder, link, LINK_REMOVED)


def uninstall_from_folders(
    name: str,
    folders: Sequence[Path],
    *,
    dry_run: bool = False,
    action: str = "uninstall",
) -> list[LinkResult]:
    """Remove the links named `name` from every folder; one result per folder (R9).

    A real folder or file with that name is left alone (`not_a_link`); a folder
    without the name is `absent`. Every link removed is logged (R26a) under `action`
    (`unshelve` for the shelf link folder).
    """
    return [_unlink_one(name, folder, dry_run, action) for folder in folders]


def _failure_error(command: str, results: list[SkillResult]) -> CliError | None:
    """The one error of the call: None when every skill went through (R10a)."""
    failed = [(r.skill, r.failure) for r in results if r.failure]
    if not failed:
        return None
    if len(failed) == 1:
        return failed[0][1]  # type: ignore[return-value]  # filtered above
    kinds = {err.kind for _, err in failed if err}
    kind = kinds.pop() if len(kinds) == 1 else KIND_OPERATION_FAILED
    return CliError(
        kind,
        f"{command} failed for {len(failed)} of {len(results)} skills",
        hint="\n".join(_failed_lines(failed)),
        context={
            "failed": [
                {
                    "skill": name,
                    "kind": err.kind,
                    "message": err.message,
                    **({"hint": err.hint} if err.hint else {}),
                }
                for name, err in failed
                if err
            ]
        },
    )


def _failed_lines(failed: Sequence[tuple[str, CliError | None]]) -> list[str]:
    """One line per failed skill, with its hint (the findings, the command that
    confirms a flagged result) indented below it."""
    lines: list[str] = []
    for name, err in failed:
        if err is None:
            continue
        lines.append(f"{name}: {err.message}")
        if err.hint:
            lines.extend(f"  {line}" for line in err.hint.splitlines())
    return lines


_LINK_TEXT = {
    LINK_INSTALLED: "installed",
    LINK_COPIED: "installed as a copy (no link support here)",
    LINK_ALREADY: "already installed",
    LINK_WOULD_INSTALL: "would install",
    LINK_REPLACED: "replaced a link to another folder",
    LINK_WOULD_REPLACE: "would replace a link to another folder",
    LINK_FAILED: "failed",
    LINK_REMOVED: "removed",
    LINK_WOULD_REMOVE: "would remove",
    LINK_NOT_A_LINK: "not a link, skipping",
}


def _link_lines(result: SkillResult) -> list[str]:
    lines = []
    for link in result.links:
        text = _LINK_TEXT.get(link.status)
        if text:  # `absent` is data for --json, no line for a person
            lines.append(f"{result.skill}: {home_short(link.folder)} {text}")
    return lines


def _report(
    command: str,
    scope: InstallScope,
    results: list[SkillResult],
    done_word: str,
    done_statuses: tuple[str, ...],
) -> int:
    """Print the result of an install or uninstall call and give the exit code."""
    dry_run = run_context().dry_run
    failure = _failure_error(command, results)
    count = sum(1 for r in results for link in r.links if link.status in done_statuses)
    lines = [line for r in results for line in _link_lines(r)]
    lines += [f"{r.skill}: {note}" for r in results for note in r.notes]
    if count:
        lines.append(f"{done_word} {count} link(s) in the {scope.label} scope")
    elif command == "uninstall":
        lines.append("Nothing to uninstall")
    data = {
        "scope": scope.label,
        "dry_run": dry_run,
        "skills": [r.as_dict() for r in results],
        "failed": sum(1 for r in results if r.failure),
    }
    emit_result(data, "\n".join(lines))
    return fail(failure) if failure else EXIT_OK


def _preview_install(skill: Skill, opts: TargetOptions) -> SkillResult:
    """A `--dry-run` of a library skill: what it would cost, no scanner, no write."""
    preview = scan_preview(skill, opts)
    target = vetted_path(preview.clone, skill.name) if preview.clone else None
    return SkillResult(skill.name, target=target, notes=[preview.dry_run_note()])


def _install_one(
    name: str,
    resolved: Skill | CliError,
    opts: TargetOptions,
    scope: InstallScope,
    dry_run: bool,
) -> SkillResult:
    if isinstance(resolved, CliError):
        return SkillResult(name, error=resolved)
    skill = resolved
    if dry_run and skill.source == "library":
        gated = _preview_install(skill, opts)
        target, notes = gated.target, gated.notes
    else:
        outcome = prepare_outcome(skill, opts)
        target, notes = outcome.target, list(outcome.notes)
        if outcome.error or target is None:
            return SkillResult(name, error=outcome.error, notes=notes)
    if target is None:
        return SkillResult(name, notes=notes)
    off = (
        take_off_shelf(skill.name, target, dry_run) if scope.label == "global" else None
    )
    if isinstance(off, CliError):  # R11d
        return SkillResult(name, error=off, notes=notes)
    links = install_into_folders(skill.name, target, scope.folders, dry_run=dry_run)
    return SkillResult(
        name,
        target=target,
        links=links,
        notes=notes,
        unshelved_from=off.topic if off else None,
    )


def _repeat_flags(args: argparse.Namespace) -> tuple[str, ...]:
    """The flags of this run that the printed `--confirm --yes` command repeats."""
    flags: list[str] = []
    if args.project:
        flags.append("--project")
    if args.agent:
        flags.append(f"--agent={args.agent}")
    if args.eu:
        flags.append("--eu")
    return tuple(flags)


def cmd_install(args: argparse.Namespace) -> int:
    scope = resolve_scope(project=args.project, agent=args.agent)
    if isinstance(scope, CliError):
        return fail(scope)
    opts = TargetOptions(
        force=args.force,
        confirm=args.confirm or args.confirm_id is not None,
        confirm_id=args.confirm_id,
        eu=args.eu,
        repeat_flags=_repeat_flags(args),
    )
    dry_run = run_context().dry_run
    names = list(dict.fromkeys(args.skills))
    resolved = [resolve_skill(name, args.from_repo) for name in names]
    library = [s for s in resolved if isinstance(s, Skill) and s.source == "library"]
    if library:
        require_library_yes("install", library, opts)  # R46, before any change
    results = [
        _install_one(name, skill, opts, scope, dry_run)
        for name, skill in zip(names, resolved, strict=True)
    ]
    done = "Would install" if dry_run else "Installed"
    return _report(
        "install",
        scope,
        results,
        done,
        (
            LINK_INSTALLED,
            LINK_COPIED,
            LINK_WOULD_INSTALL,
            LINK_REPLACED,
            LINK_WOULD_REPLACE,
        ),
    )


def _uninstall_one(name: str, scope: InstallScope, dry_run: bool) -> SkillResult:
    """Remove the links of one skill; an own skill that would be left with no link
    outside the sources folder is linked there first (R52)."""
    kept = keep_own_skill(name, [f / name for f in scope.folders], dry_run)
    if isinstance(kept, CliError):
        return SkillResult(name, error=kept)
    result = SkillResult(
        name, links=uninstall_from_folders(name, scope.folders, dry_run=dry_run)
    )
    result.kept_links = [str(k.link) for k in kept]
    result.notes += [k.text(dry_run) for k in kept]
    return result


def cmd_uninstall(args: argparse.Namespace) -> int:
    names = list(dict.fromkeys(args.skills))
    unsafe = [n for n in names if not safe_folder_name(n)]
    if unsafe:
        return fail(
            CliError(
                KIND_INVALID_INPUT,
                f"'{unsafe[0]}' is not a skill folder name",
                hint="A name is one folder name: no path separator, no leading dot",
            )
        )
    scope = resolve_scope(project=args.project, agent=args.agent, for_install=False)
    if isinstance(scope, CliError):
        return fail(scope)
    dry_run = run_context().dry_run
    results = [_uninstall_one(n, scope, dry_run) for n in names]
    if not dry_run:  # R9a
        for result in results:
            if result.error is None:
                result.notes += release_vetted_copies(result.skill)
    done = "Would remove" if dry_run else "Removed"
    return _report("uninstall", scope, results, done, (LINK_REMOVED, LINK_WOULD_REMOVE))


# --- Commands: Library ---


def cmd_add(args: argparse.Namespace) -> int:
    source_type, url = classify_source(args.source)
    if source_type == "url":
        return _add_url(url, args.force)
    if source_type in ("git", "github"):
        return _add_git(url, args.force)
    return _add_local(args.source, args.force)


# --- Trash and folder names ---


def trash_available() -> bool:
    return find_tool("trash-put") is not None


def require_trash(action: str) -> bool:
    """Log the refusal and return False when there is no trash command (R27b, R41)."""
    if trash_available():
        return True
    log.error(
        f"{action}: no 'trash-put' command found, so nothing was changed. "
        "Install trash-cli (it keeps removed folders restorable)."
    )
    return False


def trash_path(path: Path) -> bool:
    """Send a file, folder or link to the trash. Never deletes for good (R27b)."""
    exe = find_tool("trash-put")  # never one in the current directory
    if exe is None:
        log.error(f"no 'trash-put' command found, so {home_short(path)} stays")
        return False
    result = subprocess.run([exe, "--", str(path)], check=False)
    if result.returncode != 0:
        log.error(f"trash-put failed for {home_short(path)}")
        return False
    return True


def link_free_problem(path: Path, home: Path) -> str | None:
    """Why `path` is not a real folder reached without a link, else None.

    Every component from the home folder down to `path` is looked at with `lstat`;
    a missing component ends the check with None, since nothing is there to follow.
    A path outside the home folder (a `CLAUDE_CONFIG_DIR`, say) is judged by every
    component from the filesystem root down.
    """
    try:
        parts = path.relative_to(home).parts
        chain = [home.joinpath(*parts[:i]) for i in range(1, len(parts) + 1)]
    except ValueError:
        chain = [p for p in reversed(path.parents) if p != Path(p.anchor)] + [path]
    for part in chain:
        try:
            mode = os.lstat(part).st_mode
        except FileNotFoundError:
            return None
        except OSError as err:
            return f"{part}: {err.strerror or err}"
        if stat.S_ISLNK(mode):
            return f"{part} is a link"
        if not stat.S_ISDIR(mode):
            return f"{part} is not a folder"
    return None


def _add_owner_write(fd: int) -> None:
    """Give an open directory or regular file the owner write bit; skip the rest."""
    mode = os.fstat(fd).st_mode
    if stat.S_ISDIR(mode) or stat.S_ISREG(mode):
        os.fchmod(fd, mode | 0o200)


def make_writable(path: Path) -> bool:
    """Give a read-only tree (a vetted copy) the owner write bit so it can be trashed.

    Refuses (False, logged) when `path` or any folder above it below the home
    folder is a link. Modes are changed through descriptors opened without
    following links, so nothing outside the tree can be touched (F6).
    """
    problem = link_free_problem(path, get_paths().home)
    if problem:
        log.error(f"Refusing to change the modes of {home_short(path)}: {problem}")
        return False
    if hasattr(os, "fwalk"):
        _make_writable_fd(path)
    else:
        _make_writable_walk(path)
    return True


def _make_writable_fd(path: Path) -> None:
    """POSIX: change modes through descriptors opened without following links."""
    for _top, _dirs, files, dirfd in os.fwalk(path, follow_symlinks=False):
        _add_owner_write(dirfd)
        for name in files:
            try:
                fd = os.open(
                    name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd
                )
            except OSError:  # a link (ELOOP) or an unreadable file: leave it
                continue
            try:
                _add_owner_write(fd)
            finally:
                os.close(fd)


def _make_writable_walk(path: Path) -> None:
    """Where `os.fwalk` is missing: walk without following links, `lstat` each entry
    and change only real directories and regular files (R41, F13)."""
    for top, dirs, files in os.walk(path, followlinks=False):
        for name in [".", *dirs, *files]:
            entry = os.path.join(top, name)
            mode = os.lstat(entry).st_mode
            if stat.S_ISDIR(mode) or stat.S_ISREG(mode):
                os.chmod(entry, mode | 0o200)


# --- Network (tests replace these two functions with local fixtures) ---

_GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
}
# Git settings that can arrive through the environment and rewrite the clone's
# transport rules or URLs (`url.*.insteadOf`).
_GIT_CONFIG_ENV = re.compile(r"^GIT_CONFIG_(COUNT|PARAMETERS|KEY_\d+|VALUE_\d+)$")


def _git_clone_env() -> dict[str, str]:
    """The environment for the clone: the caller's, minus every injected git setting."""
    kept = {k: v for k, v in os.environ.items() if not _GIT_CONFIG_ENV.match(k)}
    return {**kept, **_GIT_ENV}


def fetch_git_clone(url: str, target: Path) -> tuple[bool, str]:
    """Clone `url` with depth 1 into `target`. Returns (ok, error text).

    The clone never uses the local or file transport, never takes the caller's git
    configuration, runs no hooks and fetches no submodules (F8).
    """
    git = find_tool("git")  # never one in the current directory
    if git is None:
        return False, "git was not found in PATH"
    result = subprocess.run(
        [git, "-c", "protocol.allow=never", "-c", "protocol.https.allow=always"]
        + ["-c", "protocol.ssh.allow=always", "-c", "protocol.file.allow=never"]
        + ["-c", "protocol.ext.allow=never", "-c", f"core.hooksPath={os.devnull}"]
        + ["-c", "core.fsmonitor=false"]
        + ["clone", "--depth", "1"]
        + ["--no-local", "--no-recurse-submodules", "--", url, str(target)],
        capture_output=True,
        text=True,
        env=_git_clone_env(),
        check=False,
    )
    return result.returncode == 0, result.stderr.strip()


def check_download_host(url: str) -> tuple[list[str], str]:
    """Resolve the URL's host; (addresses, "") when all are public, else ([], why).

    Every `getaddrinfo` result must be a global unicast address: loopback,
    link-local, private, shared, unspecified and multicast ones are refused (F7).
    """
    parsed = urlparse(url)
    try:
        host, port = (
            parsed.hostname,
            parsed.port or (443 if parsed.scheme == "https" else 80),
        )
    except ValueError:
        return [], "the URL has an invalid port"
    if not host:
        return [], "the URL has no host"
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as err:
        return [], f"cannot resolve {host}: {err}"
    addresses: list[str] = []
    for info in infos:
        raw = str(info[4][0]).split("%")[0]
        ip = ipaddress.ip_address(raw)
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global or ip.is_multicast:
            return [], f"{host} resolves to {raw}, which is not a public address"
        if raw not in addresses:
            addresses.append(raw)
    return addresses, ""


_STATUS_MARK = "SKILLM-STATUS"


def _curl_resolve_arg(url: str, addresses: list[str]) -> str:
    """`--resolve` value that pins curl to the addresses that passed the check."""
    parsed = urlparse(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    listed = ",".join(f"[{a}]" if ":" in a else a for a in addresses)
    return f"{parsed.hostname}:{port}:{listed}"


def _proxy_variables() -> list[str]:
    """Names of the proxy environment variables that are set (not their values)."""
    names = ("https_proxy", "http_proxy", "all_proxy")
    return [n for n in names if os.environ.get(n) or os.environ.get(n.upper())]


def fetch_url_text(url: str) -> tuple[str | None, str]:
    """Download a small text file over http or https. Returns (text, error text).

    A redirect is not followed: it fails and names where it led, so the owner can
    add that URL directly. The host must resolve to public addresses only, and
    curl is pinned to those (F7).
    """
    addresses, problem = check_download_host(url)
    if problem:
        return None, problem
    curl = find_tool("curl")  # never one in the current directory
    if curl is None:
        return None, "curl was not found in PATH"
    proxies = _proxy_variables()
    if proxies:
        log.debug(
            f"A proxy is set ({', '.join(proxies)}): the proxy resolves the host, "
            "so the address check and pinning do not apply to this download"
        )
    result = subprocess.run(
        [curl, "-q", "--globoff", "-sS", "--proto", "=http,https"]
        + ["--max-redirs", "0"]
        + ["--max-time", "60", "--max-filesize", "1048576"]
        + (["--resolve", _curl_resolve_arg(url, addresses)] if addresses else [])
        + ["-w", f"%{{stderr}}\n{_STATUS_MARK} %{{http_code}} %{{redirect_url}}\n"]
        + ["--url", url],
        capture_output=True,
        check=False,
    )
    err_lines = result.stderr.decode("utf-8", errors="replace").splitlines()
    status = [ln for ln in err_lines if ln.startswith(_STATUS_MARK)]
    if result.returncode != 0 or not status:
        text = " ".join(ln for ln in err_lines if ln and ln not in status)
        return None, escape_controls(text.strip() or "curl failed")
    _, code, location = (status[-1].split(" ", 2) + [""])[:3]
    if code.startswith("3"):
        where = escape_controls(location.strip()) or "another address"
        return None, f"redirected (HTTP {code}) to {where}; add that URL directly"
    if not code.startswith("2"):
        return None, f"HTTP {code}"
    try:
        return result.stdout.decode("utf-8"), ""
    except UnicodeDecodeError:
        return None, "the file is not UTF-8 text"


# --- Commands: add ---


def url_slug(url: str) -> str:
    """Library folder name for a downloaded skill: host and path, plus a short hash.

    The same URL always gives the same name; the hash of the whole URL keeps two
    URLs that spell alike after the cleanup (`/a/b.md`, `/a-b.md`) apart.
    """
    parsed = urlparse(url)
    text = re.sub(
        r"\.md$", "", f"{parsed.hostname or ''}{parsed.path}", flags=re.IGNORECASE
    )
    words = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60].strip("-")
    key = f"{parsed.scheme}://{parsed.netloc}{parsed.path}?{parsed.query}"
    return f"{words or 'skill'}-{hashlib.sha256(key.encode()).hexdigest()[:8]}"


def _replace_existing(target: Path, name: str, force: bool, where: str) -> bool:
    """Handle a name that is already taken: fail without force, else trash it."""
    if not (target.exists() or _is_link(target)):
        return True
    if not force:
        log.error(f"'{name}' already exists in {where}. Use --force to replace it.")
        return False
    if not require_trash("add --force"):
        return False
    log.info(f"Moving the existing '{name}' to the trash...")
    return trash_path(target)


def allowed_git_url(url: str) -> bool:
    """Only https and ssh remotes: `https://`, `ssh://` and `git@host:path` (F8)."""
    if re.search(r"[\x00-\x20\x7f]", url):
        return False
    if url.startswith(("https://", "ssh://")):
        try:
            host = urlparse(url).hostname
        except ValueError:
            return False
        return bool(host) and not host.startswith("-")
    return bool(_SCP_LIKE.match(url))


def _add_git(url: str, force: bool = False) -> int:
    if not allowed_git_url(url):
        return fail(
            CliError(
                KIND_INVALID_INPUT,
                f"git URL not allowed: {url}",
                hint="Use https://..., ssh://..., git@host:path or owner/repo.",
            )
        )
    name = repo_name_from_url(url)
    if not safe_folder_name(name):
        log.error(f"Cannot make a library folder name from '{url}'")
        return 1
    library = get_paths().library
    target = library / name
    if not _replace_existing(target, name, force, "the library"):
        return 1

    library.mkdir(parents=True, exist_ok=True)
    log.info(f"Cloning {url} -> library/{name}/")
    ok, error = fetch_git_clone(url, target)
    if not ok:
        log.error(f"git clone failed: {error}")
        return 1

    skills = skills_in_folder(target)
    if skills:
        log.info(f"Found {len(skills)} skill(s): {', '.join(s.name for s in skills)}")
    else:
        log.warning(f"No SKILL.md files found in {name}")
    return 0


def plan_local_link(source: Path, force: bool = False) -> CliError | Path:
    """What `add <folder>` checks (R4): the link it would make in the sources folder,
    or why it cannot. Changes nothing, so R52 can ask before it uninstalls."""
    name = source.name
    if not safe_folder_name(name):
        return CliError(
            KIND_INVALID_INPUT, f"Cannot make a sources folder name from '{source}'"
        )
    sources = get_paths().sources
    link = sources / name
    if os.path.lexists(link) and not force:
        return CliError(
            KIND_CONFLICT,
            f"'{name}' already exists in {home_short(sources)}.",
            hint="Use --force to replace it.",  # only `add` has --force
        )
    return link


def link_local_folder(source: Path, force: bool = False) -> CliError | Path:
    """What `add <folder>` does (R4): link `source` into the sources folder; the link
    made, or the error."""
    link = plan_local_link(source, force)
    if isinstance(link, CliError):
        return link
    sources = get_paths().sources
    if not _replace_existing(link, source.name, force, home_short(sources)):
        return CliError(
            KIND_OPERATION_FAILED, f"'{source.name}' in {home_short(sources)} stays"
        )
    sources.mkdir(parents=True, exist_ok=True)
    _create_link(link, source)
    return link


def _add_local(path_str: str, force: bool = False) -> int:
    source = Path(path_str).expanduser().resolve()
    if not source.is_dir():
        log.error(f"'{path_str}' is not a directory")
        return 1
    link = link_local_folder(source, force)
    if isinstance(link, CliError):
        log.error(f"{link.message} {link.hint or ''}".rstrip())
        return 1
    log.info(f"Linked {link.name} -> {home_short(source)}")
    return 0


def _skill_folder_name(url: str, content: str) -> str:
    """Folder for the downloaded SKILL.md: the frontmatter name when it is one safe
    component, else the URL's file name (F9)."""
    declared = unquote(parse_frontmatter(content).get("name", ""))
    # Slashes are flattened first, so a path-like name still gives one component.
    flattened = re.sub(r"[/\\]", "-", declared).strip(".-")
    if safe_folder_name(flattened):
        return flattened
    stem = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1].removesuffix(".md")
    reason = "unsafe" if declared else "missing"
    log.warning(f"The frontmatter name is {reason}, using '{stem}' from the URL")
    return stem


def _add_url(url: str, force: bool = False) -> int:
    """Download a single SKILL.md into the library; it counts as third-party (R4)."""
    if urlparse(url).scheme not in ("http", "https"):
        log.error(f"Only http and https URLs can be downloaded: {url}")
        return 1
    library = get_paths().library
    folder = library / url_slug(url)
    if not _replace_existing(folder, folder.name, force, "the library"):
        return 1

    log.info(f"Downloading {url}")
    content, error = fetch_url_text(url)
    if content is None:
        log.error(f"Download failed: {url}{f' ({error})' if error else ''}")
        return 1
    name = _skill_folder_name(url, content)
    if not safe_folder_name(name):
        log.error("Could not determine a valid skill name from URL or frontmatter")
        return 1
    target = folder / name
    if not target.resolve().is_relative_to(library.resolve()):
        log.error(f"Refusing to write outside the library: {target}")
        return 1

    target.mkdir(parents=True, exist_ok=True)
    (target / "SKILL.md").write_text(content, encoding="utf-8")
    skill = find_skill(target)
    if skill:
        log.info(
            f"Added third-party skill '{skill.name}': "
            f"{skill.description or '(no description)'}"
        )
    else:
        log.info(f"Saved to {home_short(target)}/SKILL.md")
    return 0


# --- Own skill kept in sources (R52) ---
# An own skill that is linked into an install folder from a folder skillm does not
# know would vanish from skillm with its last link. Before `uninstall`, `apply` to
# `library` or the dashboard's move to `library` removes that link, the folder is
# linked into the sources folder as `add <folder>` does.


@dataclass(frozen=True)
class KeptLink:
    """A link `skillm` added (or would add) in the sources folder for R52."""

    link: Path
    folder: Path

    def text(self, dry_run: bool = False) -> str:
        verb = "would link" if dry_run else "linked"
        return (
            f"{verb} {home_short(self.link)} to {home_short(self.folder)} so skillm "
            "keeps the skill"
        )


def _link_candidates(name: str, removing: Sequence[Path]) -> list[Path]:
    """The folders the links in `removing` lead to that are an own skill `name` and
    outside the skillm folder (library, vetted copies, rescued folder, shelf links)."""
    inside = Path(os.path.realpath(get_paths().skillm))
    found: dict[str, Path] = {}
    for entry in removing:
        if not _is_link(entry):
            continue
        folder = Path(os.path.realpath(entry))
        skill = find_skill(folder) if folder.is_dir() else None
        if skill is None or skill.name != name or skill.source == "library":
            continue
        if not folder.is_relative_to(inside):
            found[str(folder)] = folder
    return list(found.values())


def _still_linked(name: str, folder: Path, gone: set[str]) -> bool:
    """Whether a link to `folder` stays in an install folder or on the shelf."""
    paths = get_paths()
    for root in dict.fromkeys((paths.claude_skills, paths.shared_skills)):
        entry = root / name
        if os.path.abspath(entry) not in gone and _is_link(entry):
            if _same_folder(entry, folder):
                return True
    state = load_shelf_state()
    shelved = state.entries.get(name) if isinstance(state, ShelfState) else None
    entry = paths.shelf_links / name
    return (
        shelved is not None
        and os.path.abspath(entry) not in gone
        and _same_folder(shelved.folder, folder)
    )


def own_folders_to_keep(name: str, removing: Sequence[Path]) -> list[Path]:
    """R52: the own skill folders that removing the entries `removing` (install-folder
    links and the shelf link of `name`) would leave with no link and no place in the
    sources folder, the rescued folder or the library."""
    folders = _link_candidates(name, removing)
    if not folders:
        return []
    known = {os.path.realpath(s.path) for s in find_all_by_name(name)}
    gone = {os.path.abspath(p) for p in removing}
    return [
        f for f in folders if str(f) not in known and not _still_linked(name, f, gone)
    ]


def keep_own_skill(
    name: str, removing: Sequence[Path], dry_run: bool = False
) -> list[KeptLink] | CliError:
    """R52: link every own folder the removal would orphan into the sources folder, as
    `add <folder>` does, before the caller removes anything. When any of those links
    cannot be made, nothing is changed and the error comes back."""
    folders = own_folders_to_keep(name, removing)
    plans: list[KeptLink] = []
    for folder in folders:
        link = plan_local_link(folder)
        if isinstance(link, CliError):
            return CliError(
                link.kind,
                f"'{name}' is linked from {home_short(folder)}, outside the sources "
                f"folder, and skillm cannot keep it there: {link.message} "
                "Nothing was changed.",
            )
        plans.append(KeptLink(link, folder))
    if dry_run:
        return plans
    for plan in plans:
        made = link_local_folder(plan.folder)
        if isinstance(made, CliError):
            return made
    return plans


# --- Commands: remove ---


def _logged_install_folders() -> tuple[list[Path], list[str]]:
    """Install folders the action log recorded (R26a), project ones included (F4).

    A missing log is fine; one that exists but cannot be read is reported, since
    the check would otherwise miss the projects it names.
    """
    try:
        records = read_action_log()
    except OSError as err:
        log_file = get_paths().action_log
        return [], [
            f"  cannot read the action log {home_short(log_file)}: {err.strerror}"
        ]
    folders: list[Path] = []
    for record in records:
        folder = record.get("folder")
        if record.get("action") == "install" and isinstance(folder, str):
            if os.path.isabs(folder):
                folders.append(Path(os.path.normpath(folder)))
    return folders, []


def _install_folders_to_check() -> tuple[list[Path], list[str]]:
    """Every folder whose links can reach a skill, and the problems met finding them:
    the global install folders, the shelf link folder, the current project's install
    folders and every project install folder in the action log (F3, F4). A folder
    that does not exist is still returned; reading it decides."""
    paths = get_paths()
    found = [paths.claude_skills, paths.shared_skills, paths.shelf_links]
    root = find_project_root()
    if root:
        found += [root / ".claude" / "skills", root / ".agents" / "skills"]
    logged, problems = _logged_install_folders()
    unique = dict.fromkeys(Path(os.path.normpath(f)) for f in found + logged)
    return list(unique), problems


def _is_link_entry(entry: Path) -> bool:
    """A symlink, or on Windows a junction."""
    return entry.is_symlink() or os.path.isjunction(entry)


def _link_target(entry: Path) -> Path:
    """Where a link points by its own text, from its folder; nothing is followed."""
    text = os.readlink(entry)
    base = os.path.realpath(entry.parent)
    return Path(os.path.normpath(os.path.join(base, text)))


def _normalized_roots(roots: Iterable[Path]) -> list[Path]:
    seen: dict[Path, None] = {}
    for root in roots:
        seen[Path(os.path.normpath(root))] = None
        seen[Path(os.path.realpath(root))] = None
    return list(seen)


def _removal_roots(entry: Path, vetted: Path | None) -> list[Path]:
    """The places a link must not point into when `entry` is removed: the clone or
    source, where a source link leads, and the clone's vetted copies."""
    roots = [entry]
    if entry.is_symlink():
        roots.append(_link_target(entry))
    if vetted is not None:
        roots.append(vetted)
    return _normalized_roots(roots)


def _state_strings(value: object) -> set[str]:
    """Every string, key or value, inside a parsed JSON document."""
    if isinstance(value, str):
        return {value}
    if isinstance(value, dict):
        found: set[str] = set()
        for key, item in value.items():
            found |= {str(key)} | _state_strings(item)
        return found
    if isinstance(value, list):
        return set().union(*(_state_strings(item) for item in value))
    return set()


def _shelf_state_strings() -> set[str] | None:
    """Strings of the shelf state file; empty without a file, None when unreadable."""
    state = get_paths().shelf_state
    if not state.is_file():
        return set()
    try:
        return _state_strings(json.loads(state.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


def _is_inside(target: Path, roots: list[Path]) -> bool:
    return any(target.is_relative_to(root) for root in roots)


def _entry_leads_into(entry: Path, roots: list[Path]) -> bool:
    """True when the link `entry` leads into `roots`: by its own target text (also
    when it dangles), or, when it resolves, by its real path (F14)."""
    if _is_inside(_link_target(entry), roots):
        return True
    return os.path.exists(entry) and _is_inside(Path(os.path.realpath(entry)), roots)


def _folder_blockers(folder: Path, roots: list[Path], kind: str) -> list[str]:
    """Links in `folder` that lead into `roots`; a folder that cannot be read blocks."""
    try:
        entries = sorted(folder.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as err:
        return [f"  cannot read {home_short(folder)}: {err.strerror}"]
    blockers: list[str] = []
    for entry in entries:
        try:
            leads_in = _is_link_entry(entry) and _entry_leads_into(entry, roots)
        except OSError as err:
            blockers.append(
                f"  cannot read the link {home_short(entry)}: {err.strerror}"
            )
            continue
        if leads_in:
            name = escape_controls(entry.name)
            blockers.append(f"  '{name}' is {kind} ({home_short(folder)})")
    return blockers


def _remove_blockers(roots: list[Path], shelf_strings: set[str]) -> list[str]:
    """One line per link, or shelf state entry, that leads into `roots`, and per
    folder that could not be checked.

    Links are judged by where they lead, never by a skill's frontmatter name (F3):
    every link directly inside the folders of `_install_folders_to_check`.
    """
    shelf_links = get_paths().shelf_links
    folders, blockers = _install_folders_to_check()
    for folder in folders:
        kind = "shelved" if folder == shelf_links else "installed"
        blockers += _folder_blockers(folder, roots, kind)
    for text in sorted(shelf_strings):
        if os.path.isabs(text) and _is_inside(Path(os.path.normpath(text)), roots):
            blockers.append(f"  {escape_controls(text)} is on a shelf (shelf state)")
    return blockers


def skills_in_folder(folder: Path) -> list[Skill]:
    """The skills inside one top-level entry of a root: itself, or those below it (R1)."""
    if _is_git_name(folder.name) or (folder.is_symlink() and _in_library(folder)):
        return []
    own = find_skill(folder)
    return [own] if own else scan_tree(folder, max_depth=2)


def _find_removable(name: str) -> tuple[Path, Path, bool] | None:
    """(entry, root, is_clone) for a name in the sources folder, else the library."""
    paths = get_paths()
    for root, is_clone in ((paths.sources, False), (paths.library, True)):
        entry = root / name
        if entry.exists() or _is_link(entry):
            return entry, root, is_clone
    return None


def _in_use(name: str, roots: list[Path]) -> bool | None:
    """True, after logging why, when a link or shelf entry leads into `roots`; None
    when the shelf state cannot be read (also logged)."""
    shelf_strings = _shelf_state_strings()
    if shelf_strings is None:
        log.error("remove: the shelf state cannot be read; nothing changed")
        return None
    blockers = _remove_blockers(roots, shelf_strings)
    if blockers:
        log.error(f"Refusing to remove '{name}' while its skills are in use:")
        for line in blockers:
            log.error(line)
    return bool(blockers)


def _vetted_skills_of(clone: str) -> list[str]:
    """The skill folders under `vetted/<clone>`, listed without following a link."""
    vetted = _open_vetted_root(create=False)
    if vetted is None:
        return []
    with vetted:
        try:
            clone_dir = vetted.sub(clone)
        except FileNotFoundError:
            return []
        with clone_dir:
            return sorted(clone_dir.names())


def _drop_clone_extras(clone: str) -> None:
    """Drop the clone's vetted copies, then its lock entries, in one locked step (R50).

    The lock file is saved last, so a failure keeps every entry and its scan results;
    a crash between the two can leave entries for copies already gone, which a rerun
    of `remove` drops. Raises CopyError, LockFileError or OSError, leaving the lock file
    as it was.
    """
    _check_name(clone, "clone")
    with locked_lock() as lock:
        for skill in _vetted_skills_of(clone):
            drop_vetted_copy(clone, skill)
        for key in [k for k in lock.skills if k.partition("/")[0] == clone]:
            del lock.skills[key]
        try:
            os.rmdir(get_paths().vetted / clone)
        except OSError:
            pass


def cmd_remove(args: argparse.Namespace) -> int:
    """Remove a source link or a library clone, refusing while it is in use (R50)."""
    name = args.name
    found = None
    if safe_folder_name(name) and not _is_git_name(name):
        found = _find_removable(name)
    if not found:
        log.error(f"'{name}' not found in the sources folder or the library")
        return 1
    entry, root, is_clone = found
    if not require_trash("remove"):
        return 1

    vetted = get_paths().vetted / name if is_clone else None
    try:
        if is_clone:
            load_lock()  # an unreadable lock file stops remove before any change
    except LockFileError as err:
        log.error(f"remove: {err}; nothing changed")
        return 1
    skills = skills_in_folder(entry)
    if _in_use(name, _removal_roots(entry, vetted)) is not False:
        return 1
    names = [s.name for s in skills] or [name]
    # Extras first: a failure then leaves the clone in place, so a rerun finds it.
    if is_clone:
        try:
            _drop_clone_extras(name)
        except (CopyError, LockFileError, OSError) as err:
            log.error(f"remove: {err}; the clone is kept")
            return 1
    if not trash_path(entry):
        return 1
    for skill_name in names:
        append_action_log("remove", skill_name, root, entry)
    kind = "the library" if is_clone else "the sources folder"
    log.info(f"Removed '{name}' from {kind}")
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
    # Distinct Claude Code sessions in the transcripts read: a session's subagent
    # transcripts share its id, so this is smaller than `claude_read` (R25b).
    claude_session_ids: set[str] = field(default_factory=set)
    codex_read: int = 0
    codex_compressed: int = 0  # of codex_read
    skipped: int = 0  # files that could not be read, no use of theirs is counted
    bad_lines: int = 0  # malformed lines, skipped inside files that were read
    catalog_sweeps: int = 0  # Codex sessions dropped by the sweep rule (R25a)

    def header(self) -> str:
        return (
            f"Read {self.claude_read} Claude Code transcripts "
            f"({len(self.claude_session_ids)} sessions) and {self.codex_read} "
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


def _object_shaped(raw: str) -> bool:
    """Whether a line at least looks like one JSON object (a fast look, then a strip)."""
    if raw[0] == "{" and raw.endswith(("}\n", "}")):
        return True
    raw = raw.strip()
    return raw.startswith("{") and raw.endswith("}")


def _json_objects(
    lines: Iterable[str],
    stats: UsageStats,
    wanted: Callable[[str], object] | None = None,
    always: Callable[[], bool] | None = None,
) -> Iterator[dict]:
    """Parse lines one at a time; a malformed line is counted and skipped.

    With `wanted`, a line it rejects is not parsed (unless `always()` says the reader
    still needs every line): it cannot hold a skill use. It counts as malformed only
    when it is not shaped like an object, so a truncated line is still counted.
    """
    for raw in lines:
        if not raw or raw.isspace():
            continue
        if wanted is not None and not wanted(raw) and not (always and always()):
            if not _object_shaped(raw):
                stats.bad_lines += 1
            continue
        raw = raw.strip()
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


# Files, the per-file cache and progress


HARNESS_CLAUDE = "claude"
HARNESS_CODEX = "codex"
# False reads every line of a log (the tests compare it with the cheap line filter).
USAGE_LINE_FILTER = True
# A plain `/skill` command: a user text that starts with a slash and a name. The
# regex finds it in the raw line, whitespace before it being literal or escaped.
CC_PLAIN_COMMAND_LINE_RE = re.compile(
    r'"(?:content|text)"\s*:\s*"(?:\s|\\[nrtfb]|\\u[0-9a-fA-F]{4})*/[A-Za-z0-9]'
)
CX_DOLLAR_LINE_RE = re.compile(r"\$[A-Za-z0-9]")  # a `$skill` mention, in a user line
USAGE_CACHE_VERSION = 1  # bump when what the readers extract changes (R45)
USAGE_CACHE_MAX_BYTES = 256 * 1024 * 1024  # a larger cache file is ignored
PROGRESS_SINK_SECONDS = 0.1  # the terminal line is redrawn at most this often


@dataclass(frozen=True)
class _SessionFile:
    """One transcript or session file as the listing saw it."""

    path: Path
    size: int
    mtime_ns: int

    @property
    def modified(self) -> datetime:
        """The time a line without a timestamp gets: the file's modification time."""
        return datetime.fromtimestamp(self.mtime_ns / 1e9, tz=timezone.utc)

    @property
    def key(self) -> str:
        return os.path.abspath(self.path)


@dataclass
class _FileRead:
    """What the reader took from one file: all the cache keeps of it (R45)."""

    session: str  # the session id of a transcript; a session's file name
    uses: list[tuple[str, datetime]]  # skill name as logged, newest evidence
    bad_lines: int = 0
    sweep: bool = False  # a Codex session dropped by the catalog sweep rule (R25a)


def _session_files(root: Path, patterns: Sequence[str]) -> list[_SessionFile]:
    """The regular files under `root` that match `patterns`, sorted by path."""
    found = sorted({p for pattern in patterns for p in root.glob(pattern)})
    files: list[_SessionFile] = []
    for path in found:
        try:
            info = os.stat(path)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            files.append(_SessionFile(path, info.st_size, info.st_mtime_ns))
    return files


class UsageCache:
    """Per session file, what the readers took from it, in `usage-cache.json` (R45).

    An entry holds for a file whose path, size and modification time are as stored; a
    changed file is read again. The file is optional: one that is missing, corrupt, too
    large or of another version is ignored and written anew, never an error, and only
    files seen in the last run keep an entry.
    """

    def __init__(self, path: Path | None, old: dict[str, dict[str, Any]]) -> None:
        self.path = path
        self._old = old
        self._kept: dict[str, dict[str, Any]] = {}
        self._stored = False

    @classmethod
    def load(cls, path: Path | None) -> Self:
        """The cache stored at `path`; empty for None (a cold read) or an unusable file."""
        if path is None:
            return cls(None, {})
        try:
            info = os.stat(path)
            if not stat.S_ISREG(info.st_mode) or info.st_size > USAGE_CACHE_MAX_BYTES:
                return cls(path, {})
            with open(path, "rb") as handle:
                data = json.loads(handle.read())
        except (OSError, ValueError, RecursionError):
            return cls(path, {})
        files = data.get("files") if isinstance(data, dict) else None
        if not isinstance(files, dict) or data.get("version") != USAGE_CACHE_VERSION:
            return cls(path, {})
        return cls(path, {k: v for k, v in files.items() if isinstance(v, dict)})

    def read(
        self,
        harness: str,
        file: _SessionFile,
        reader: Callable[[Path, datetime], _FileRead | None],
    ) -> _FileRead | None:
        """The file's data from the cache, else from `reader`, which is then stored."""
        key = file.key
        cached = _cached_read(self._old.get(key), harness, file)
        if cached is not None:
            self._kept[key] = self._old[key]
            return cached
        fresh = reader(file.path, file.modified)
        if fresh is not None and self.path is not None:
            self._kept[key] = _cache_entry(harness, file, fresh)
            self._stored = True
        return fresh

    def save(self) -> None:
        """Write the cache when it changed, owner-only and atomically; a skillm
        folder that is a link, or a write that fails, leaves the cache unwritten."""
        if self.path is None or not (
            self._stored or self._kept.keys() != self._old.keys()
        ):
            return
        document = {"version": USAGE_CACHE_VERSION, "files": self._kept}
        try:
            if library_chain_problem():
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(self.path, json.dumps(document, separators=(",", ":")), 0o600)
        except OSError as err:
            log.debug(f"The usage cache was not written: {err}")


def _cache_entry(harness: str, file: _SessionFile, read: _FileRead) -> dict[str, Any]:
    return {
        "harness": harness,
        "size": file.size,
        "mtime_ns": file.mtime_ns,
        "session": read.session,
        "uses": [[name, when.isoformat()] for name, when in read.uses],
        "bad_lines": read.bad_lines,
        "sweep": read.sweep,
    }


def _cached_read(
    entry: dict[str, Any] | None, harness: str, file: _SessionFile
) -> _FileRead | None:
    """The stored read of `file`, or None when there is none, it is for another file
    state, or it is not shaped as this version writes it."""
    if entry is None or (entry.get("harness"), entry.get("size")) != (
        harness,
        file.size,
    ):
        return None
    if entry.get("mtime_ns") != file.mtime_ns:
        return None
    session, bad, sweep = (
        entry.get("session"),
        entry.get("bad_lines"),
        entry.get("sweep"),
    )
    pairs = entry.get("uses")
    if not isinstance(session, str) or not isinstance(pairs, list):
        return None
    if not isinstance(bad, int) or bad < 0 or not isinstance(sweep, bool):
        return None
    uses = _cached_uses(pairs)
    return None if uses is None else _FileRead(session, uses, bad, sweep)


def _cached_uses(pairs: list[Any]) -> list[tuple[str, datetime]] | None:
    """Stored [name, time] pairs as a cold read gives them (a text name, a time with a
    zone), or None when one is not."""
    uses: list[tuple[str, datetime]] = []
    for pair in pairs:
        name, when = pair if isinstance(pair, list) and len(pair) == 2 else (None, None)
        if not isinstance(name, str) or not isinstance(when, str):
            return None
        try:
            moment = datetime.fromisoformat(when)
        except ValueError:
            return None
        if moment.tzinfo is None:
            return None
        uses.append((name, moment))
    return uses


def _spaced(number: int) -> str:
    return f"{number:,}".replace(",", " ")


class Progress:
    """What a long read is doing and how far (R45): a label, and `done` of `total`.

    The dashboard page polls `document()`; a terminal gets the same text on one
    redrawn line through `sink`, which is given None when the work ends.
    """

    def __init__(self, sink: Callable[[str | None], None] | None = None) -> None:
        self.label = ""
        self.done = 0
        self.total = 0
        self.running = False
        self._sink = sink
        self._drawn = 0.0

    def update(self, label: str, done: int = 0, total: int = 0) -> None:
        self.label, self.done, self.total, self.running = label, done, total, True
        if self._sink is not None:
            now = time.monotonic()
            if now - self._drawn >= PROGRESS_SINK_SECONDS or done == total:
                self._drawn = now
                self._sink(self.text())

    def finish(self) -> None:
        self.running = False
        if self._sink is not None:
            self._sink(None)

    def text(self) -> str:
        if not self.total:
            return self.label
        return f"{self.label}: {_spaced(self.done)} of {_spaced(self.total)}"

    def document(self) -> dict[str, object]:
        label, done, total = self.label, self.done, self.total
        return {
            "running": self.running,
            "label": label,
            "done": done,
            "total": total,
            "text": self.text() if self.running else "",
        }


def stderr_progress_sink() -> Callable[[str | None], None] | None:
    """A redrawn progress line on stderr, or None when stderr is not a terminal."""
    if not sys.stderr.isatty():
        return None

    def sink(text: str | None) -> None:
        sys.stderr.write("\r" + (text or "") + "\x1b[K")
        sys.stderr.flush()

    return sink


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


def _claude_wanted(raw: str) -> bool:
    """Whether a transcript line can hold a skill use (the markers of the parsers):
    a Skill tool call, a path ending in SKILL.md, or, in a user line, a command."""
    if '"Skill"' in raw or "SKILL.md" in raw:
        return True
    return '"user"' in raw and (
        "command-name" in raw or bool(CC_PLAIN_COMMAND_LINE_RE.search(raw))
    )


def _read_claude_transcript(path: Path, modified: datetime) -> _FileRead | None:
    """The uses in one transcript, one per skill, or None when it is unreadable.

    The session is the lines' `sessionId`, so a subagent's transcript folds into its
    parent session; the file name stands in when no line carries one. Every line is
    parsed until a session id is found, the rest only when `_claude_wanted` says so.
    """
    found: dict[str, datetime] = {}
    session = ""
    stats = UsageStats()
    wanted = _claude_wanted if USAGE_LINE_FILTER else None
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for obj in _json_objects(handle, stats, wanted, lambda: not session):
                session = session or _claude_session_id(obj)
                when = _line_time(obj, modified)
                for name in _claude_line_names(obj):
                    _note(found, name, when)
    except OSError:
        return None
    return _FileRead(session or path.stem, list(found.items()), stats.bad_lines)


def iter_claude_uses(
    files: Iterable[_SessionFile], stats: UsageStats, cache: UsageCache, tick: Callable
) -> Iterator[SkillUse]:
    """Skill uses from the transcripts under `projects/` (R25), streamed per file."""
    for file in files:
        read = cache.read(HARNESS_CLAUDE, file, _read_claude_transcript)
        tick()
        if read is None:
            stats.skipped += 1
            continue
        stats.claude_read += 1
        stats.bad_lines += read.bad_lines
        stats.claude_session_ids.add(read.session)
        yield from (SkillUse(n, HARNESS_CLAUDE, read.session, w) for n, w in read.uses)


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


def _codex_lines(path: Path) -> Generator[str, None, None]:
    """Lines of a session, plain or zstd; raises OSError when it cannot be read."""
    if path.suffix != ".zst":
        with open(path, encoding="utf-8", errors="replace") as handle:
            yield from handle
        return
    zstd = _zstd_module()
    if zstd is not None:
        yield from _zstd_module_lines(zstd, path)
        return
    exe = find_tool("zstdcat")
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


def _codex_wanted(raw: str) -> bool:
    """Whether a session line can hold a skill use (the markers of the parsers)."""
    return (
        "SKILL.md" in raw
        or "skillm" in raw
        or ("user" in raw and bool(CX_DOLLAR_LINE_RE.search(raw)))
    )


def _read_codex_session(path: Path, modified: datetime) -> _FileRead | None:
    """The uses in one session, one per skill, or None when it is unreadable."""
    reads: dict[str, datetime] = {}
    mentions: dict[str, datetime] = {}
    stats = UsageStats()
    wanted = _codex_wanted if USAGE_LINE_FILTER else None
    try:
        for obj in _json_objects(_codex_lines(path), stats, wanted):
            when = _line_time(obj, modified)
            line_reads, line_mentions = _codex_line_evidence(obj)
            for name in line_reads:
                _note(reads, name, when)
            for name in line_mentions:
                _note(mentions, name, when)
    except (OSError, EOFError):
        return None
    sweep = len(reads) > CATALOG_SWEEP_LIMIT
    if sweep:
        reads = {}
    for name, when in mentions.items():
        _note(reads, name, when)
    session = path.name.removesuffix(".zst").removesuffix(".jsonl")
    return _FileRead(session, list(reads.items()), stats.bad_lines, sweep)


def iter_codex_uses(
    files: Iterable[_SessionFile], stats: UsageStats, cache: UsageCache, tick: Callable
) -> Iterator[SkillUse]:
    """Skill uses from the sessions under `sessions/` (R25, R25a), per file."""
    for file in files:
        read = cache.read(HARNESS_CODEX, file, _read_codex_session)
        tick()
        if read is None:
            stats.skipped += 1
            continue
        stats.codex_read += 1
        stats.codex_compressed += file.path.suffix == ".zst"
        stats.bad_lines += read.bad_lines
        stats.catalog_sweeps += read.sweep
        yield from (SkillUse(n, HARNESS_CODEX, read.session, w) for n, w in read.uses)


# Counts, state and tokens


def usage_collect(
    paths: Paths | None = None,
    use_cache: bool = True,
    progress: Progress | None = None,
) -> UsageData:
    """Read every transcript and session once; the uses stay as the logs name them.

    A file unchanged since the last read (path, size, modification time) comes from
    the cache in the skillm folder, not from the file (R45); `use_cache=False` reads
    every file and leaves the cache alone. `progress` is told how many files are done.
    """
    paths = paths or get_paths()
    progress = progress or Progress()
    progress.update("Listing session files")
    claude = _session_files(paths.claude_config, (CLAUDE_TRANSCRIPT_GLOB,))
    codex = _session_files(paths.codex_home, CODEX_SESSION_GLOBS)
    cache = UsageCache.load(paths.usage_cache if use_cache else None)
    total, done = len(claude) + len(codex), [0]

    def tick() -> None:
        done[0] += 1
        progress.update("Reading sessions", done[0], total)

    progress.update("Reading sessions", 0, total)
    data = UsageData()
    data.uses += iter_claude_uses(claude, data.stats, cache, tick)
    data.uses += iter_codex_uses(codex, data.stats, cache, tick)
    cache.save()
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
    idle = idle_tokens(skill)
    if tier == "installed":
        return idle, None
    if tier == "shelved":
        return len(skill.name) // CHARS_PER_TOKEN, idle
    return None, idle


# --- Copies and lock ---

# Safety ceilings for one scanned copy. Nothing is dropped to fit: a skill over a
# ceiling fails with an error, because the hash covers every file (spec R32b).
COPY_MAX_FILES = 20_000
COPY_MAX_BYTES = 512 * 1024 * 1024
COPY_MAX_ENTRIES = 100_000  # every tree entry, copied or not
COPY_MAX_PATH = 4096  # bytes in one path inside the clone
COPY_MAX_DEPTH = 64  # folder levels inside the clone
GIT_DEADLINE_SECONDS = 300.0  # all git work for one scanned copy
LOCK_MAX_BYTES = 64 * 1024 * 1024
SCAN_OUTPUT_MAX_BYTES = 256 * 1024  # stored scanner output per record
_LINK_HOPS = 40
_LINK_TEXT_MAX = 64 * 1024
_CHUNK = 1024 * 1024
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_O_BINARY = getattr(os, "O_BINARY", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
LOCK_VERSION = 1


class CopyError(Exception):
    """A scanned or vetted copy could not be made, checked or removed safely."""


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


# Names: one portable path component (R34, R35)

_WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", re.I)
# Unicode default-ignorable code points: file systems that drop them make `.g‌it`
# the same name as `.git`.
_IGNORABLE = (
    (0xAD, 0xAD),
    (0x34F, 0x34F),
    (0x61C, 0x61C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x206F),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)


def _drop_ignorable(text: str) -> str:
    return "".join(c for c in text if not any(a <= ord(c) <= b for a, b in _IGNORABLE))


def _is_git_name(part: str) -> bool:
    """True for every spelling macOS or Windows treats as the folder `.git`.

    Ignorable code points, trailing dots and spaces, case, Unicode compatibility
    forms (NFKC, which includes NFC) and the 8.3 short name `git~1` are all folded.
    """
    text = _drop_ignorable(unicodedata.normalize("NFKC", _drop_ignorable(part)))
    return text.rstrip(". ").casefold() in (".git", "git~1")


def _portable_problem(part: str) -> str | None:
    """Why `part` is not one portable path component, or None when it is."""
    if part in ("", ".", ".."):
        return "empty or a dot name"
    if any(c in part for c in "/\\:") or any(
        ord(c) < 32 or ord(c) == 127 for c in part
    ):
        return "holds a separator, a colon, NUL or a control character"
    if part[-1] in ". ":
        return "ends with a dot or a space"
    if _WINDOWS_RESERVED.match(part):
        return "is a reserved Windows name"
    return None


def _check_component(part: str, what: str) -> str:
    problem = _portable_problem(part)
    if problem:
        raise CopyError(f"refusing the {what} {part!r}: it {problem}")
    return part


def _check_name(value: str, what: str) -> str:
    """A clone or skill name: one portable component, no leading dot, not `.git`."""
    _check_component(value, f"{what} name")
    if value[0] == "." or _is_git_name(value):
        raise CopyError(
            f"refusing the {what} name {value!r}: it starts with a dot or names git"
        )
    return value


def _check_relpath(rel: str) -> None:
    for part in rel.split("/"):
        _check_component(part, "path component")


# Open folders: every step goes through a descriptor, so no link is ever followed

_DIR_FD = all(
    f in os.supports_dir_fd
    for f in (os.open, os.stat, os.mkdir, os.unlink, os.rmdir, os.rename, os.readlink)
)
_is_junction = getattr(os.path, "isjunction", lambda _p: False)


def _writable(mode: int) -> bool:
    return os.name == "posix" and bool(mode & 0o222)


class _Dir:
    """An open folder. On POSIX each operation is relative to its descriptor with
    `O_NOFOLLOW`, so a link swapped into a path cannot redirect it; platforms without
    descriptor-relative calls use checked paths instead (not tested off Linux)."""

    def __init__(self, path: Path, fd: int | None) -> None:
        self.path = path
        self.fd = fd

    def __enter__(self) -> "_Dir":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def _t(self, name: str) -> str:
        return name if self.fd is not None else str(self.path / name)

    def _kw(self) -> dict[str, Any]:
        return {"dir_fd": self.fd} if self.fd is not None else {}

    @staticmethod
    def _plain_folder_error(path: Path) -> CopyError:
        return CopyError(f"{path} must be a plain folder, not a link or a file")

    @classmethod
    def open_root(cls, path: Path) -> "_Dir":
        path = Path(path)
        if not _DIR_FD:
            st = os.lstat(path)
            if not stat.S_ISDIR(st.st_mode) or _is_junction(path):
                raise cls._plain_folder_error(path)
            return cls(path, None)
        try:
            fd = os.open(path, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EMLINK):
                raise cls._plain_folder_error(path) from exc
            raise
        return cls(path, fd)

    def sub(self, name: str) -> "_Dir":
        child = self.path / name
        if self.fd is None:
            return _Dir.open_root(child)
        try:
            fd = os.open(name, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=self.fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EMLINK):
                raise self._plain_folder_error(child) from exc
            raise
        return _Dir(child, fd)

    def make_sub(self, name: str, mode: int = 0o700) -> "_Dir":
        os.mkdir(self._t(name), mode, **self._kw())
        return self.sub(name)

    def create(self, name: str, mode: int) -> int:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_BINARY
        return os.open(self._t(name), flags, mode, **self._kw())

    def open_read(self, name: str) -> int:
        flags = os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_BINARY
        fd = os.open(self._t(name), flags, **self._kw())
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise CopyError(f"{self.path / name} is not a regular file")
        return fd

    def stat(self, name: str) -> os.stat_result:
        return os.stat(self._t(name), follow_symlinks=False, **self._kw())

    def names(self) -> list[str]:
        """The folder's entries, listed through a fresh descriptor.

        On Btrfs a descriptor opened before a file was created can keep listing the
        old (empty) state, so a listing never reuses `self.fd`.
        """
        if self.fd is None:
            return sorted(os.listdir(self.path))
        fresh = os.open(".", os.O_RDONLY | _O_DIRECTORY, dir_fd=self.fd)
        try:
            return sorted(os.listdir(fresh))
        finally:
            os.close(fresh)

    def readlink(self, name: str) -> str:
        return os.readlink(self._t(name), **self._kw())

    def unlink(self, name: str) -> None:
        os.unlink(self._t(name), **self._kw())

    def rmdir(self, name: str) -> None:
        os.rmdir(self._t(name), **self._kw())

    def rename(self, name: str, dest: "_Dir", new_name: str) -> None:
        if self.fd is None or dest.fd is None:
            os.rename(self.path / name, dest.path / new_name)
        else:
            os.rename(name, new_name, src_dir_fd=self.fd, dst_dir_fd=dest.fd)

    def mode(self) -> int:
        st = os.fstat(self.fd) if self.fd is not None else os.lstat(self.path)
        return st.st_mode

    def chmod_self(self, mode: int) -> None:
        if self.fd is not None:
            os.fchmod(self.fd, mode)
        else:
            os.chmod(self.path, mode)

    def chmod_file(self, name: str, mode: int) -> None:
        fd = self.open_read(name)
        try:
            os.fchmod(fd, mode) if hasattr(os, "fchmod") else os.chmod(
                self.path / name, mode
            )
        finally:
            os.close(fd)


def _remove_at(parent: _Dir, name: str, depth: int = 0) -> None:
    """Remove an entry of an open folder; a link is unlinked, never followed.

    Read-only folders are made writable through their own descriptors, so nothing
    outside the tree is ever chmod-ed.
    """
    if depth > COPY_MAX_DEPTH * 2:
        raise CopyError(f"{parent.path / name} is nested too deeply to remove")
    try:
        st = parent.stat(name)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(st.st_mode):
        parent.unlink(name)
        return
    with parent.sub(name) as child:
        child.chmod_self(0o700)
        for entry in child.names():
            _remove_at(child, entry, depth + 1)
    parent.rmdir(name)


def _remove_tree(path: Path, ignore_errors: bool = False) -> None:
    """Remove a folder, link or file at `path` (the parent's own links are trusted)."""
    parent_path = Path(os.path.realpath(path.parent))
    try:
        with _Dir.open_root(parent_path) as parent:
            _remove_at(parent, path.name)
    except (OSError, CopyError):
        if not ignore_errors:
            raise


def _make_read_only_dir(folder: _Dir, depth: int = 0) -> None:
    """Files 0444 (0555 when executable), folders 0555, each folder after its content."""
    if depth > COPY_MAX_DEPTH * 2:
        raise CopyError(f"{folder.path} is nested too deeply")
    for name in folder.names():
        st = folder.stat(name)
        if stat.S_ISDIR(st.st_mode):
            with folder.sub(name) as child:
                _make_read_only_dir(child, depth + 1)
        elif stat.S_ISREG(st.st_mode):
            folder.chmod_file(name, 0o555 if st.st_mode & 0o100 else 0o444)
    folder.chmod_self(0o555)


def _make_read_only(path: Path) -> None:
    with _Dir.open_root(path) as folder:
        _make_read_only_dir(folder)


# Folder hash for the vetted copy (R32a); stdlib only, no skilljudge


def hash_folder(folder: Path, require_read_only: bool = False) -> str:
    """SHA-256 over a folder's names, kinds, executable bits and file bytes.

    Links are hashed by their target text and never followed. Any added, removed,
    renamed or edited file, link or folder, and a changed executable bit, changes it;
    timestamps do not. With `require_read_only`, a writable file or folder (POSIX)
    raises CopyError, which is how the vetted copy's read-only mode is checked (R35).
    """
    with _Dir.open_root(folder) as top:
        if require_read_only and _writable(top.mode()):
            raise CopyError(f"{folder} is writable")
        records: list[tuple[str, bytes]] = []
        _hash_dir(top, "", records, require_read_only, 0)
    outer = hashlib.sha256()
    for path, payload in sorted(
        records, key=lambda r: r[0].encode("utf-8", "surrogateescape")
    ):
        raw = path.encode("utf-8", "surrogateescape")
        outer.update(len(raw).to_bytes(8, "big") + raw + payload)
    return outer.hexdigest()


def _hash_dir(
    folder: _Dir,
    prefix: str,
    records: list[tuple[str, bytes]],
    read_only: bool,
    depth: int,
) -> None:
    if depth > COPY_MAX_DEPTH * 2:
        raise CopyError(f"{folder.path} is nested too deeply to hash")
    for name in folder.names():
        path = f"{prefix}/{name}" if prefix else name
        st = folder.stat(name)
        if stat.S_ISLNK(st.st_mode):
            target = folder.readlink(name).encode("utf-8", "surrogateescape")
            records.append((path, b"L" + hashlib.sha256(target).digest()))
            continue
        if read_only and _writable(st.st_mode):
            raise CopyError(f"{folder.path / name} is writable")
        if stat.S_ISDIR(st.st_mode):
            records.append((path, b"D" + b"\0" * 32))
            with folder.sub(name) as child:
                _hash_dir(child, path, records, read_only, depth + 1)
        elif stat.S_ISREG(st.st_mode):
            tag = b"X" if st.st_mode & 0o100 else b"F"
            records.append((path, tag + _hash_file(folder, name)))
        else:
            records.append((path, b"O" + b"\0" * 32))


def _hash_file(folder: _Dir, name: str) -> bytes:
    inner = hashlib.sha256()
    fd = folder.open_read(name)
    try:
        while chunk := os.read(fd, _CHUNK):
            inner.update(chunk)
    finally:
        os.close(fd)
    return inner.digest()


def scan_fingerprint(tree_hash: str, links: Sequence[tuple[str, str]]) -> str:
    """skillm's own fingerprint of a scanned copy: its tree hash plus the link list.

    Every part is length-prefixed, so no two different copies share a fingerprint
    through the way names and bytes are joined. Reuse of a stored scan result needs
    this to match as well as the `skilljudge` hash (R32c, R32e).
    """
    digest = hashlib.sha256(b"skillm-scan-fingerprint-v1\0")

    def part(raw: str) -> None:
        data = raw.encode("utf-8", "surrogateescape")
        digest.update(len(data).to_bytes(8, "big") + data)

    part(tree_hash)
    digest.update(len(links).to_bytes(8, "big"))
    for path, target in sorted(links):
        part(path)
        part(target)
    return digest.hexdigest()


# Scanned copy (R34, R10f, R10g)


@dataclass(frozen=True)
class _TreeEntry:
    kind: str  # "file", "link" or "odd"
    executable: bool = False
    size: int = 0
    sha: str = ""  # git object id; empty for a plain folder
    target: str = ""  # a link's target text, for a plain folder


def _split_target(text: str) -> list[str] | None:
    """Parts of a relative link target, or None for one that is not relative.

    Every part other than `.` and `..` must be one portable component, so a target
    such as `..\\..\\x` or `C:x` never resolves to a file.
    """
    drive = len(text) >= 2 and text[1] == ":" and text[0].isalpha()
    if not text or text[0] in "/\\" or "\0" in text or drive:
        return None
    parts = text.split("/")
    for part in parts:
        if part not in ("", ".", "..") and _portable_problem(part):
            return None
    return parts


class _Budget:
    """One byte budget for a copy: link targets read and file contents written, each
    reserved before it is allocated, plus the file count."""

    def __init__(self) -> None:
        self.files = 0
        self.size = 0

    def add_file(self) -> None:
        self.files += 1
        if self.files > COPY_MAX_FILES:
            raise CopyError(f"the skill has more than {COPY_MAX_FILES} files")

    def reserve(self, nbytes: int) -> None:
        self.size += nbytes
        if self.size > COPY_MAX_BYTES:
            raise CopyError(f"the skill is larger than {COPY_MAX_BYTES} bytes")

    def sink(self, fd: int, reserved: int) -> Callable[[bytes], None]:
        """Write chunks to `fd`; bytes beyond the `reserved` size are reserved first."""
        written = 0

        def write(chunk: bytes) -> None:
            nonlocal written, reserved
            written += len(chunk)
            if written > reserved:
                self.reserve(written - reserved)
                reserved = written
            _write_all(fd, chunk)

        return write


class _Snapshot:
    """An index of one clone's files as they will be copied; never follows a link.

    Subclasses fill it in `__init__` with `_index`. Every entry and folder is checked
    for duplicates, leaf-versus-folder conflicts and the size ceilings as it arrives.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.budget = _Budget()
        self._entries: dict[str, _TreeEntry] = {}
        self._dirs = {""}
        self._git_paths: list[str] = []
        self._seen = 0
        self._targets: dict[str, str] = {}

    def _count(self, path: str) -> None:
        """The ceilings on count, length and depth, for every tree record, including
        the ones under a git folder that are dropped afterwards."""
        self._seen += 1
        if self._seen > COPY_MAX_ENTRIES:
            raise CopyError(f"the clone has more than {COPY_MAX_ENTRIES} entries")
        if len(os.fsencode(path)) > COPY_MAX_PATH or path.count("/") >= COPY_MAX_DEPTH:
            raise CopyError(f"the path {path[:80]!r}... is too long or too deep")

    def _add(self, path: str, entry: _TreeEntry | None) -> None:
        """Add a leaf (`entry`) or a folder (None) at `path`."""
        parts = path.split("/")
        for i in range(1, len(parts)):
            prefix = "/".join(parts[:i])
            if prefix in self._entries:
                raise CopyError(f"{prefix!r} is both a file or link and a folder")
            self._dirs.add(prefix)
        if path in self._entries or (entry is not None and path in self._dirs):
            raise CopyError(f"{path!r} appears twice in the tree")
        if entry is None:
            self._dirs.add(path)
        else:
            self._entries[path] = entry

    def _index(self, path: str, entry: _TreeEntry | None) -> bool:
        """Count `path`, then `_add` it, except that a path with a `.git` component is
        only noted.

        Returns False when the path was dropped, so a walk does not descend into it.
        """
        self._count(path)
        parts = path.split("/")
        hit = next((i for i, p in enumerate(parts) if _is_git_name(p)), None)
        if hit is None:
            self._add(path, entry)
            return True
        dropped = "/".join(parts[: hit + 1])
        if dropped not in self._git_paths:
            self._git_paths.append(dropped)
        return False

    def kind_of(self, rel: str) -> str | None:
        """ "dir", "file", "link", "odd", or None when nothing is there."""
        found = self._entries.get(rel)
        if found is not None:
            return found.kind
        return "dir" if rel in self._dirs else None

    def entry(self, rel: str) -> _TreeEntry:
        return self._entries[rel]

    def paths_under(self, rel: str) -> list[str]:
        """Every non-folder path under the folder `rel`, without git folders."""
        prefix = rel + "/" if rel else ""
        return sorted(p for p in self._entries if p.startswith(prefix))

    def dropped_under(self, rel: str) -> list[str]:
        prefix = rel + "/" if rel else ""
        return sorted(p for p in self._git_paths if p.startswith(prefix))

    def readlink(self, rel: str) -> str:
        """A link's target text; its size is reserved before it is read."""
        found = self._entries[rel]
        if found.size > _LINK_TEXT_MAX:
            raise CopyError(f"the link {rel} has an unreasonably long target")
        if rel not in self._targets:
            self.budget.reserve(found.size)
            self._targets[rel] = self._read_target(rel)
        return self._targets[rel]

    def _read_target(self, rel: str) -> str:
        raise NotImplementedError

    def copy_file(self, rel: str, sink: Callable[[bytes], None]) -> None:
        raise NotImplementedError

    def close(self) -> None:
        return None

    def resolve_to_file(self, link_rel: str) -> str | None:
        """The clone-relative path of the regular file a link reaches inside the clone.

        None when the link is absolute, leaves the clone, dangles, loops, reaches a
        folder or a git folder, or ends in anything but a regular file.
        """
        todo = _split_target(self.readlink(link_rel))
        resolved = link_rel.split("/")[:-1]
        hops = 0
        while todo:
            part = todo.pop(0)
            if part in ("", ".", ".."):
                if not self._dot_step(part, resolved):
                    return None
                continue
            path = "/".join([*resolved, part])
            kind = self.kind_of(path)
            if kind == "link":
                hops += 1
                more = self._link_parts(path, hops)
                if more is None:
                    return None
                todo = more + todo
                continue
            if _blocks_walk(part, kind, todo):
                return None
            resolved.append(part)
        return self._file_or_none("/".join(resolved))

    def _dot_step(self, part: str, resolved: list[str]) -> bool:
        """Apply `..`, `.` or an empty part; False when it cannot lead to a file.

        `..` above the clone fails; `.` or an empty part (a trailing slash, a `//`)
        demands a folder, so after a file or link it never resolves to a regular file.
        """
        if part == "..":
            if not resolved:
                return False
            resolved.pop()
            return True
        return self.kind_of("/".join(resolved)) == "dir"

    def _link_parts(self, rel: str, hops: int) -> list[str] | None:
        if hops > _LINK_HOPS:
            return None
        return _split_target(self.readlink(rel))

    def _file_or_none(self, rel: str) -> str | None:
        return rel if self.kind_of(rel) == "file" else None


def _blocks_walk(part: str, kind: str | None, todo: list[str]) -> bool:
    """A step that cannot lead to a regular file inside the clone."""
    if _is_git_name(part) or kind is None:
        return True
    return kind != "dir" and any(p not in ("", ".") for p in todo)


# Git, hardened: the clone's own metadata is not trusted (R34)


class _Deadline:
    """One overall time limit for the git work of a scanned copy; kills the process
    group of every git process it watches when the time is up."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.expired = False
        self._procs: list[subprocess.Popen[bytes]] = []
        self._timer = threading.Timer(seconds, self._fire)
        self._timer.daemon = True
        self._timer.start()

    def watch(self, proc: subprocess.Popen[bytes]) -> None:
        self._procs.append(proc)
        if self.expired:
            _kill(proc)

    def _fire(self) -> None:
        self.expired = True
        for proc in self._procs:
            _kill(proc)

    def check(self) -> None:
        if self.expired:
            raise CopyError(f"git did not finish within {self.seconds:g} seconds")

    def cancel(self) -> None:
        self._timer.cancel()


def _kill(proc: subprocess.Popen[bytes]) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _git_env() -> dict[str, str]:
    """The environment of every git call: no inherited GIT_* variable, no user or system
    config, no replace objects, no lazy fetch, no prompt."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
    )
    return env


def _git_exe() -> str:
    """The absolute path of `git`, found in the absolute directories of PATH only."""
    exe = find_tool("git")
    if exe is None:
        raise CopyError("git was not found in PATH")
    return exe


def _git_args(root: Path, *args: str) -> list[str]:
    return [
        _git_exe(),
        "-c",
        "protocol.allow=never",
        "-c",
        "core.fsmonitor=false",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-C",
        str(root),
        *args,
    ]


def _git_popen(
    root: Path,
    args: Sequence[str],
    stdin: int | None = None,
    stdout: int | None = None,
    stderr: int | None = None,
) -> subprocess.Popen[bytes]:
    try:
        return subprocess.Popen(
            _git_args(root, *args),
            env=_git_env(),
            start_new_session=os.name == "posix",
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
        )
    except OSError as exc:
        raise CopyError(f"cannot run git for {root}: {exc}") from exc


def _git_out(root: Path, args: Sequence[str], deadline: _Deadline) -> bytes:
    proc = _git_popen(root, args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline.watch(proc)
    out, err = proc.communicate()
    deadline.check()
    if proc.returncode != 0:
        detail = err.decode("utf-8", "replace").strip()[:300]
        raise CopyError(f"git {args[0]} failed in {root}: {detail}")
    return out


_BAD_CONFIG_KEYS = ("include.", "includeif.")


def _config_problem(key: str) -> str | None:
    if key.startswith(_BAD_CONFIG_KEYS):
        return "includes another config file"
    if key in ("extensions.partialclone", "core.worktree"):
        return f"sets {key}"
    if key.startswith("remote.") and key.endswith((".promisor", ".partialclonefilter")):
        return "is a partial clone"
    return None


def _check_git_metadata(clone_root: Path, deadline: _Deadline) -> None:
    """Refuse a clone whose git metadata could send git outside the clone.

    The `.git` entry must be a real folder (a gitfile or link can name another
    repository), with no alternates, no replace refs, no promisor setup, no shared
    `commondir` and no linked core entries.
    """
    gitdir = clone_root / ".git"
    if not stat.S_ISDIR(os.lstat(gitdir).st_mode):
        raise CopyError(f"{gitdir} is not a real folder (a link or gitfile)")
    _check_git_entries(gitdir)
    _check_packed_state(gitdir)
    listing = _git_out(
        clone_root, ("config", "--local", "--list", "-z", "--no-includes"), deadline
    )
    for record in listing.split(b"\0"):
        key = record.split(b"\n", 1)[0].decode("utf-8", "replace").lower()
        problem = _config_problem(key)
        if problem:
            raise CopyError(f"{gitdir / 'config'} {problem} ({key})")


def _check_git_entries(gitdir: Path) -> None:
    linkable = ("HEAD", "config", "objects", "refs", "packed-refs", "shallow", "info")
    for name in (*linkable, "objects/info", "objects/pack"):
        if os.path.islink(gitdir / name):
            raise CopyError(f"{gitdir / name} is a link")
    borrowed = ("objects/info/alternates", "objects/info/http-alternates", "commondir")
    for name in borrowed:
        if os.path.lexists(gitdir / name):
            raise CopyError(
                f"{gitdir / name} exists: the clone borrows objects elsewhere"
            )
    if os.path.lexists(gitdir / "refs" / "replace"):
        raise CopyError(
            f"{gitdir / 'refs' / 'replace'} exists: replace refs are refused"
        )


def _check_packed_state(gitdir: Path) -> None:
    pack = gitdir / "objects" / "pack"
    if os.path.isdir(pack) and any(n.endswith(".promisor") for n in os.listdir(pack)):
        raise CopyError(f"{pack} holds a promisor pack: a partial clone is refused")
    try:
        fd = os.open(gitdir / "packed-refs", os.O_RDONLY | _O_NOFOLLOW | _O_BINARY)
    except FileNotFoundError:
        return
    try:
        data = os.read(fd, 16 * 1024 * 1024)
    finally:
        os.close(fd)
    if b"refs/replace/" in data:
        raise CopyError(f"{gitdir / 'packed-refs'} holds replace refs")


def _resolve_commit(clone_root: Path, commit: str | None, deadline: _Deadline) -> str:
    """The full id of `commit` (default HEAD); a value starting with `-` is refused."""
    if commit is None:
        spec = "HEAD^{commit}"
    else:
        if commit.startswith("-") or not commit or any(ord(c) < 33 for c in commit):
            raise CopyError(f"refusing the commit {commit!r}")
        spec = f"{commit}^{{commit}}"
    out = _git_out(clone_root, ("rev-parse", "--verify", "--quiet", spec), deadline)
    sha = out.decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        raise CopyError(f"git gave no commit id for {commit or 'HEAD'}")
    return sha


def _git_entry(mode: str, size: str, sha: str) -> _TreeEntry:
    fmt = stat.S_IFMT(int(mode, 8))
    if fmt == stat.S_IFREG:
        return _TreeEntry("file", bool(int(mode, 8) & 0o111), int(size), sha)
    if fmt == stat.S_IFLNK:
        return _TreeEntry("link", False, int(size), sha)
    return _TreeEntry("odd", False, 0, sha)


class _GitSnapshot(_Snapshot):
    """The committed tree of a clone, read with git plumbing and never checked out."""

    def __init__(self, root: Path, commit: str, deadline: _Deadline) -> None:
        super().__init__(root)
        self.commit = commit
        self._deadline = deadline
        self._cat: subprocess.Popen[bytes] | None = None
        self._load()

    def _load(self) -> None:
        """Stream `git ls-tree`, checking every record against the ceilings."""
        args = ("ls-tree", "-r", "-t", "-z", "-l", "--full-tree", self.commit)
        proc = _git_popen(
            self.root, args, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        self._deadline.watch(proc)
        assert proc.stdout is not None and proc.stderr is not None
        try:
            pending = b""
            while chunk := os.read(proc.stdout.fileno(), 65536):
                *records, pending = (pending + chunk).split(b"\0")
                for record in records:
                    self._parse(record)
                if len(pending) > COPY_MAX_PATH + 200:
                    raise CopyError("a tree entry is unreasonably long")
            if pending:
                self._parse(pending)
            err = proc.stderr.read(300)
            proc.wait()
        except BaseException:
            _kill(proc)
            proc.wait()
            raise
        finally:
            proc.stdout.close()
            proc.stderr.close()
        self._deadline.check()
        if proc.returncode != 0:
            detail = err.decode("utf-8", "replace").strip()
            raise CopyError(f"git ls-tree failed in {self.root}: {detail}")

    def _parse(self, record: bytes) -> None:
        meta, _, name = record.partition(b"\t")
        fields = meta.split()
        if len(fields) != 4:
            raise CopyError("git ls-tree gave an entry skillm cannot read")
        mode, kind, sha, size = fields
        if kind == b"tree":
            self._index(os.fsdecode(name), None)
            return
        size_text = size.decode() if size != b"-" else "0"
        entry = _git_entry(mode.decode(), size_text, sha.decode())
        self._index(os.fsdecode(name), entry)

    def _blob(self, sha: str, size: int, sink: Callable[[bytes], None]) -> None:
        if self._cat is None:
            self._cat = _git_popen(
                self.root,
                ("cat-file", "--batch"),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            self._deadline.watch(self._cat)
        proc = self._cat
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(sha.encode() + b"\n")
            proc.stdin.flush()
            header = proc.stdout.readline().split()
        except OSError:
            header = []
        if len(header) != 3 or header[1] != b"blob" or int(header[2]) != size:
            self._deadline.check()
            raise CopyError(f"git returned an unexpected object for {sha}")
        remaining = size
        while remaining:
            chunk = proc.stdout.read(min(_CHUNK, remaining))
            if not chunk:
                self._deadline.check()
                raise CopyError(f"git ended early while reading {sha}")
            sink(chunk)
            remaining -= len(chunk)
        proc.stdout.read(1)

    def _read_target(self, rel: str) -> str:
        found = self._entries[rel]
        parts: list[bytes] = []
        self._blob(found.sha, found.size, parts.append)
        return os.fsdecode(b"".join(parts))

    def copy_file(self, rel: str, sink: Callable[[bytes], None]) -> None:
        found = self._entries[rel]
        self._blob(found.sha, found.size, sink)

    def close(self) -> None:
        if self._cat is not None:
            if self._cat.stdin is not None:
                self._cat.stdin.close()
            _kill(self._cat)
            self._cat.wait()
            if self._cat.stdout is not None:
                self._cat.stdout.close()
            self._cat = None


class _PlainSnapshot(_Snapshot):
    """The current files of a downloaded skill's folder, read through folder
    descriptors so no link, not even one swapped in during the walk, is followed."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self._top = _Dir.open_root(root)
        try:
            self._walk(self._top, "")
        except BaseException:
            self._top.close()
            raise

    def _walk(self, folder: _Dir, prefix: str) -> None:
        for name in folder.names():
            path = f"{prefix}/{name}" if prefix else name
            st = folder.stat(name)
            if stat.S_ISDIR(st.st_mode):
                if self._index(path, None):
                    with folder.sub(name) as child:
                        self._walk(child, path)
            elif stat.S_ISLNK(st.st_mode):
                target = folder.readlink(name)
                if len(target) > _LINK_TEXT_MAX:
                    raise CopyError(f"the link {path} has an unreasonably long target")
                self.budget.reserve(len(target))
                self._index(path, _TreeEntry("link", size=len(target), target=target))
                self._targets[path] = target
            else:
                kind = "file" if stat.S_ISREG(st.st_mode) else "odd"
                self._index(
                    path, _TreeEntry(kind, bool(st.st_mode & 0o100), st.st_size)
                )

    def _read_target(self, rel: str) -> str:
        return self._entries[rel].target

    def copy_file(self, rel: str, sink: Callable[[bytes], None]) -> None:
        *folders, name = rel.split("/")
        opened: list[_Dir] = []
        try:
            current = self._top
            for part in folders:
                current = current.sub(part)
                opened.append(current)
            fd = current.open_read(name)
            try:
                while chunk := os.read(fd, _CHUNK):
                    sink(chunk)
            finally:
                os.close(fd)
        finally:
            for folder in opened:
                folder.close()

    def close(self) -> None:
        self._top.close()


@dataclass
class ScannedCopy:
    """A private, read-only copy of one library skill's files, ready for the scans (R34).

    The copy never holds a link. A link it resolves inside the clone became a copy of
    its file; every other link is left out of the tree and recorded in `links` as
    (path, target text), and the caller marks the result `incomplete` with the reason
    `symlink_outside` whenever `links` is not empty (R10f, `scan_forced_incomplete`).
    """

    path: Path  # the skill's folder inside `root`, named like the source folder
    root: Path  # the private temporary folder; cleanup() removes it
    commit: str | None  # the commit the files come from; None for a downloaded skill
    links: list[tuple[str, str]] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # left out, with the reason
    file_count: int = 0
    tree_hash: str = ""  # hash_folder() of `path`, taken right after it was built
    fingerprint: str = ""  # scan_fingerprint(tree_hash, links)

    def cleanup(self) -> None:
        _remove_tree(self.root, ignore_errors=True)

    def __enter__(self) -> "ScannedCopy":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.cleanup()


def scan_forced_incomplete(copy: ScannedCopy) -> str | None:
    """The `incomplete_reason` skillm must give a result whatever the judge said.

    A scanned copy that lost links gives `symlink_outside` (R10f); None otherwise.
    """
    return "symlink_outside" if copy.links else None


def _locate_clone(skill_dir: Path, clone_root: Path | None) -> tuple[Path, str]:
    """The clone folder and the skill's path inside it (posix, "" for the root)."""
    if clone_root is None:
        library = Path(os.path.abspath(get_paths().library))
        try:
            parts = skill_dir.relative_to(library).parts
        except ValueError:
            raise CopyError(
                f"{skill_dir} is not inside the library {library}; pass clone_root"
            ) from None
        if not parts:
            raise CopyError(f"{skill_dir} is the library itself, not a skill")
        clone_root = library / parts[0]
    else:
        clone_root = Path(os.path.abspath(clone_root))
    try:
        rel = skill_dir.relative_to(clone_root).as_posix()
    except ValueError:
        raise CopyError(f"{skill_dir} is not inside the clone {clone_root}") from None
    return clone_root, "" if rel == "." else rel


def _open_snapshot(
    clone_root: Path, commit: str | None, deadline: _Deadline
) -> tuple[_Snapshot, str | None]:
    try:
        st = os.lstat(clone_root)
    except FileNotFoundError:
        raise CopyError(f"the clone folder {clone_root} does not exist") from None
    if not stat.S_ISDIR(st.st_mode):
        raise CopyError(f"the clone {clone_root} must be a plain folder, not a link")
    if not os.path.lexists(clone_root / ".git"):
        if commit is not None:
            raise CopyError(f"{clone_root} has no git history to read {commit!r} from")
        return _PlainSnapshot(clone_root), None
    _check_git_metadata(clone_root, deadline)
    sha = _resolve_commit(clone_root, commit, deadline)
    return _GitSnapshot(clone_root, sha, deadline), sha


def _require_real_dir(snap: _Snapshot, rel: str) -> None:
    """Every folder from the clone root to the skill is a real folder, not a link."""
    parts = rel.split("/") if rel else []
    for i in range(1, len(parts) + 1):
        prefix = "/".join(parts[:i])
        if snap.kind_of(prefix) != "dir":
            raise CopyError(
                f"{prefix} is not a plain folder in the clone (link or missing)"
            )


class _DirTree:
    """The folders of a copy being written, each made once and held open."""

    def __init__(self, root: _Dir) -> None:
        self.root = root
        self.base = os.path.realpath(root.path)
        self._open: dict[str, _Dir] = {"": root}

    def folder(self, rel: str) -> _Dir:
        found = self._open.get(rel)
        if found is None:
            parent_rel, _, name = rel.rpartition("/")
            found = self.folder(parent_rel).make_sub(name)
            self._open[rel] = found
        return found

    def check_inside(self, sub: str) -> None:
        real = os.path.realpath(self.root.path / sub)
        if not real.startswith(self.base + os.sep):
            raise CopyError(f"{sub} would be written outside the copy")

    def close(self) -> None:
        for rel, folder in self._open.items():
            if rel:
                folder.close()


def _copy_one(
    snap: _Snapshot, src: str, tree: _DirTree, sub: str, budget: _Budget
) -> None:
    budget.add_file()
    found = snap.entry(src)
    budget.reserve(found.size)
    executable = found.executable
    parent_rel, _, name = sub.rpartition("/")
    fd = tree.folder(parent_rel).create(name, 0o700 if executable else 0o600)
    try:
        snap.copy_file(src, budget.sink(fd, found.size))
    finally:
        os.close(fd)
    tree.check_inside(sub)


def _fill_copy(snap: _Snapshot, rel: str, dest: _Dir, copy: ScannedCopy) -> None:
    _require_real_dir(snap, rel)
    cut = len(rel) + 1 if rel else 0
    budget = snap.budget
    pending: list[str] = []
    tree = _DirTree(dest)
    try:
        for path in snap.paths_under(rel):
            sub = path[cut:]
            _check_relpath(sub)
            kind = snap.kind_of(path)
            if kind == "file":
                _copy_one(snap, path, tree, sub, budget)
            elif kind == "link":
                pending.append(path)
            else:
                copy.skipped.append(f"{sub}: not a regular file or link, left out")
        for path in pending:
            sub = path[cut:]
            target = snap.resolve_to_file(path)
            if target is not None:
                _copy_one(snap, target, tree, sub, budget)
            else:
                copy.links.append((sub, snap.readlink(path)))
    finally:
        tree.close()
    copy.skipped.extend(
        f"{d[cut:]}: git folder left out" for d in snap.dropped_under(rel)
    )
    copy.file_count = budget.files


def make_scanned_copy(
    skill_dir: Path, clone_root: Path | None = None, commit: str | None = None
) -> ScannedCopy:
    """Copy a library skill's files into a new private, read-only folder for the scans.

    Files come from the clone's checked-out commit, or from `commit` when given
    (R44a, R31c), read with hardened git plumbing and never from the working tree; a
    downloaded skill, which has no git folder, is read through folder descriptors from
    its current files. A relative link that resolves, inside the clone, to a regular
    file becomes a copy of that file. Every other link is left out and recorded in
    `links` (R10f); no link is ever created, and no git folder is copied (R10g). A file
    that is neither regular nor a link is left out and named in `skipped`. `clone_root`
    defaults to the first folder under the library that holds `skill_dir`. The copy is
    made read-only before this returns, with `tree_hash` and `fingerprint` recorded, so
    a scanner that writes into it is caught when the vetted copy is made. The caller
    removes the copy with `cleanup()`.
    """
    skill_dir = Path(os.path.abspath(skill_dir))
    root_dir, rel = _locate_clone(skill_dir, clone_root)
    _check_component(skill_dir.name, "skill folder name")
    deadline = _Deadline(GIT_DEADLINE_SECONDS)
    snap: _Snapshot | None = None
    root = Path(tempfile.mkdtemp(prefix="skillm-scan-"))
    copy = ScannedCopy(root / skill_dir.name, root, None)
    try:
        snap, copy.commit = _open_snapshot(root_dir, commit, deadline)
        with _Dir.open_root(root) as top, top.make_sub(skill_dir.name) as dest:
            _fill_copy(snap, rel, dest, copy)
        copy.tree_hash = hash_folder(copy.path)
        copy.fingerprint = scan_fingerprint(copy.tree_hash, copy.links)
        _make_read_only(copy.path)
    except (OSError, ValueError) as exc:
        copy.cleanup()
        raise CopyError(f"cannot copy {skill_dir}: {exc}") from exc
    except BaseException:
        copy.cleanup()
        raise
    finally:
        if snap is not None:
            snap.close()
        deadline.cancel()
    return copy


# Writer lock: one per skillm folder, shared by the lock file and the vetted tree


class _FileLock:
    """An exclusive lock between threads (an RLock) and processes (`flock` on a sidecar
    file), reentrant in a thread so a caller may hold it around skillm's own calls."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._rlock = threading.RLock()
        self._depth = 0
        self._fd: int | None = None

    def __enter__(self) -> "_FileLock":
        self._rlock.acquire()
        try:
            if self._depth == 0:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(self.path, os.O_RDWR | os.O_CREAT | _O_NOFOLLOW, 0o600)
                try:
                    if sys.platform != "win32":
                        fcntl.flock(fd, fcntl.LOCK_EX)
                except BaseException:
                    os.close(fd)
                    raise
                self._fd = fd
            self._depth += 1
        except BaseException:
            self._rlock.release()
            raise
        return self

    def __exit__(self, *_exc: object) -> None:
        self._depth -= 1
        if self._depth == 0 and self._fd is not None:
            os.close(self._fd)  # closing the file releases the flock
            self._fd = None
        self._rlock.release()


_FILE_LOCKS: dict[str, _FileLock] = {}
_FILE_LOCKS_GUARD = threading.Lock()


def _file_lock(path: Path) -> _FileLock:
    with _FILE_LOCKS_GUARD:
        return _FILE_LOCKS.setdefault(str(path), _FileLock(path))


def _lock_sidecar(path: Path) -> Path:
    return path.with_name(path.name + ".flock")


def _writer_lock() -> _FileLock:
    """The lock that orders every writer of the lock file and the vetted tree."""
    return _file_lock(_lock_sidecar(get_paths().lock_file))


def _fsync_dir(path: Path) -> None:
    if os.name != "posix":
        return
    try:
        fd = os.open(path, os.O_RDONLY | _O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


# Vetted copy (R35, R9a)

_TMP = ".tmp"  # work folders under vetted/; no skill name can start with a dot


def vetted_path(clone: str, skill: str) -> Path:
    """`vetted/<clone>/<skill>` in the skillm folder; both names are one folder name."""
    _check_name(clone, "clone")
    _check_name(skill, "skill")
    return get_paths().vetted / clone / skill


def vetted_path_for_key(key: str) -> Path:
    """The vetted folder of a lock key; the lock file never says where a copy lives."""
    clone, _, skill = key.partition("/")
    return vetted_path(clone, skill)


@dataclass(frozen=True)
class VettedCopy:
    path: Path
    sha256: str  # hash_folder() of the finished copy, for the lock file
    left_out: list[str]  # links of the scanned copy that the vetted copy does not hold


def _open_vetted_root(create: bool) -> _Dir | None:
    """The vetted folder, opened without following a link; None when absent."""
    path = get_paths().vetted
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.mkdir(path, 0o755)
        except FileExistsError:
            pass
    try:
        return _Dir.open_root(path)
    except FileNotFoundError:
        return None


def _sub_or_make(parent: _Dir, name: str) -> _Dir:
    try:
        return parent.sub(name)
    except FileNotFoundError:
        pass
    try:
        parent.make_sub(name, 0o755).close()
    except FileExistsError:
        pass
    return parent.sub(name)


def _copy_tree_into(
    src: _Dir, dst: _Dir, left_out: list[str], prefix: str = "", depth: int = 0
) -> None:
    """Copy regular files and folders; links are left out and listed by path."""
    if depth > COPY_MAX_DEPTH * 2:
        raise CopyError(f"{src.path} is nested too deeply to copy")
    for name in src.names():
        path = f"{prefix}/{name}" if prefix else name
        st = src.stat(name)
        if _is_git_name(name):
            raise CopyError(f"{path}: a git folder in a copy that is to be vetted")
        if stat.S_ISLNK(st.st_mode):
            left_out.append(path)
        elif stat.S_ISDIR(st.st_mode):
            with src.sub(name) as s, dst.make_sub(name) as d:
                _copy_tree_into(s, d, left_out, path, depth + 1)
        elif stat.S_ISREG(st.st_mode):
            _copy_regular(src, dst, name, bool(st.st_mode & 0o100))
        else:
            raise CopyError(f"{path}: neither a regular file, a folder nor a link")


def _copy_regular(src: _Dir, dst: _Dir, name: str, executable: bool) -> None:
    src_fd = src.open_read(name)
    try:
        dest_fd = dst.create(name, 0o700 if executable else 0o600)
        try:
            while chunk := os.read(src_fd, _CHUNK):
                _write_all(dest_fd, chunk)
        finally:
            os.close(dest_fd)
    finally:
        os.close(src_fd)


def _renameat2_exchange(
    first: _Dir, first_name: str, second: _Dir, second_name: str
) -> bool:
    """Swap two entries in one atomic step (Linux `renameat2` with RENAME_EXCHANGE).

    False when this platform or kernel cannot; the caller then uses two renames.
    """
    if sys.platform != "linux" or first.fd is None or second.fd is None:
        return False
    import ctypes

    try:
        func = ctypes.CDLL(None, use_errno=True).renameat2
    except (OSError, AttributeError):
        return False
    func.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    func.restype = ctypes.c_int
    rename_exchange = 2
    ok = func(
        first.fd,
        os.fsencode(first_name),
        second.fd,
        os.fsencode(second_name),
        rename_exchange,
    )
    if ok == 0:
        return True
    err = ctypes.get_errno()
    if err in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EPERM):
        return False
    raise OSError(err, os.strerror(err))


def _publish(txn: _Dir, clone_dir: _Dir, skill: str) -> None:
    """Put `txn/new` at `clone_dir/skill` so a reader never sees a half-written copy.

    With no earlier copy: one rename. With one: an atomic exchange where the platform
    has it (the old copy then sits in `txn/new`), else the old copy is parked as
    `txn/old`, which the next run puts back if the published path is missing. A folder
    that changes parent needs its own write bit, so the top folders are made writable
    for the owner just for the move and read-only again right after; the files inside
    stay read-only throughout.
    """
    with txn.sub("new") as new:
        try:
            old = clone_dir.sub(skill)
        except FileNotFoundError:
            old = None
        try:
            new.chmod_self(0o755)
            if old is not None:
                old.chmod_self(0o755)
            _move_into_place(txn, clone_dir, skill, old is not None)
        except BaseException:
            if old is not None:
                old.chmod_self(0o555)  # the old copy is back at the published path
            raise
        finally:
            if old is not None:
                old.close()
        new.chmod_self(0o555)


def _move_into_place(txn: _Dir, clone_dir: _Dir, skill: str, replacing: bool) -> None:
    if not replacing:
        txn.rename("new", clone_dir, skill)
    elif not _renameat2_exchange(txn, "new", clone_dir, skill):
        clone_dir.rename(skill, txn, "old")
        try:
            txn.rename("new", clone_dir, skill)
        except OSError:
            txn.rename("old", clone_dir, skill)
            raise


def _read_meta(folder: _Dir) -> tuple[str, str]:
    """The (clone, skill) a work folder belongs to, from its JSON `meta` record.

    The names are taken exactly as written (no stripping) and validated like any name;
    anything else raises CopyError.
    """
    fd = folder.open_read("meta")
    try:
        raw = os.read(fd, 4096)
    finally:
        os.close(fd)
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
        clone, skill = data["clone"], data["skill"]
    except (ValueError, KeyError, TypeError) as exc:
        raise CopyError(f"the work folder's meta record is unreadable: {exc}") from exc
    if not (isinstance(clone, str) and isinstance(skill, str)) or len(data) != 2:
        raise CopyError("the work folder's meta record is not a clone and a skill")
    return _check_name(clone, "clone"), _check_name(skill, "skill")


def _recover_tmp(vetted: _Dir) -> None:
    """Under the writer lock: finish or discard what an interrupted run left behind.

    A work folder that parked an old copy as `old` while its published path is gone
    gets the old copy back, read-only again. A work folder is removed only when it
    holds no parked copy, or the published path is confirmed present; otherwise it
    stays, since it may hold the only copy.
    """
    try:
        tmp = vetted.sub(_TMP)
    except FileNotFoundError:
        return
    with tmp:
        for token in tmp.names():
            try:
                with tmp.sub(token) as txn:
                    safe = _restore_parked(vetted, txn)
            except (OSError, CopyError):
                continue
            if not safe:
                continue
            try:
                _remove_at(tmp, token)
            except (OSError, CopyError):
                pass


def _restore_parked(vetted: _Dir, txn: _Dir) -> bool:
    """Put a parked old copy back if its published path is missing; True when the work
    folder can be removed (nothing parked, or the published path now exists)."""
    if "old" not in txn.names():
        return True
    if "meta" not in txn.names():
        return False
    clone, skill = _read_meta(txn)
    with _sub_or_make(vetted, clone) as clone_dir:
        try:
            clone_dir.stat(skill)
        except FileNotFoundError:
            txn.rename("old", clone_dir, skill)
            with clone_dir.sub(skill) as restored:
                restored.chmod_self(0o555)
        try:
            return stat.S_ISDIR(clone_dir.stat(skill).st_mode)
        except FileNotFoundError:
            return False


def make_vetted_copy(
    source: "ScannedCopy | Path",
    clone: str,
    skill: str,
    expected_hash: str | None = None,
) -> VettedCopy:
    """Make `vetted/<clone>/<skill>` from a scanned copy that passed (R35).

    The copy is built in a work folder under `vetted/.tmp/`, from the scanned copy's own
    files (not from the clone), made read-only, checked against the hash taken when the
    scanned copy was built (`expected_hash`, or a ScannedCopy's `tree_hash`; a mismatch
    means a scanner or another process changed the files and fails the call), then
    published in one atomic step, replacing any earlier vetted copy of the skill (see
    `_publish`). Links of the source are left out and named in `left_out` (R10f). On
    any failure the earlier copy stays. Runs under the writer lock.
    """
    if isinstance(source, ScannedCopy):
        source_path = source.path
        expected_hash = expected_hash or source.tree_hash or None
        known_links = [path for path, _ in source.links]
    else:
        source_path, known_links = Path(source), []
    dest = vetted_path(clone, skill)
    try:
        with _writer_lock():
            digest, left_out = _build_and_publish(
                source_path, clone, skill, expected_hash
            )
    except OSError as exc:
        raise CopyError(f"cannot make the vetted copy {dest}: {exc}") from exc
    return VettedCopy(dest, digest, sorted({*left_out, *known_links}))


def _check_alias(parent: _Dir, name: str) -> None:
    """Refuse `name` when another entry of `parent` is, or on some filesystems would be,
    the same folder: a name equal after case folding, or the same device and inode.
    Otherwise a second lock key could replace the files a first key's installs show."""
    wanted = name.casefold()
    try:
        mine = parent.stat(name)
    except FileNotFoundError:
        mine = None
    for other in parent.names():
        if other == name:
            continue
        same_inode = False
        if mine is not None:
            theirs = parent.stat(other)
            same_inode = (theirs.st_dev, theirs.st_ino) == (mine.st_dev, mine.st_ino)
        if other.casefold() == wanted or same_inode:
            raise CopyError(
                f"{name!r} would share its folder with {other!r} in {parent.path}: "
                "two keys must not name one place"
            )


def check_key_free(lock: "Lock", clone: str, skill: str) -> str:
    """The lock key for the pair, unless another key names the same vetted folder
    (equal after case folding). Call it under `locked_lock` before recording."""
    key = lock_key(clone, skill)
    for other in lock.skills:
        if other != key and other.casefold() == key.casefold():
            raise CopyError(
                f"the key {key!r} collides with {other!r}: same vetted folder"
            )
    return key


def _build_and_publish(
    source: Path, clone: str, skill: str, expected_hash: str | None
) -> tuple[str, list[str]]:
    vetted = _open_vetted_root(create=True)
    assert vetted is not None
    with vetted:
        _recover_tmp(vetted)
        _check_alias(vetted, clone)
        with (
            _sub_or_make(vetted, _TMP) as tmp,
            _sub_or_make(vetted, clone) as clone_dir,
        ):
            _check_alias(clone_dir, skill)
            token = os.urandom(8).hex()
            txn = tmp.make_sub(token)
            try:
                with txn:
                    digest, left_out = _stage(source, txn, clone, skill, expected_hash)
                    _publish(txn, clone_dir, skill)
            finally:
                try:
                    _remove_at(tmp, token)
                except (OSError, CopyError):
                    pass
        _fsync_dir(vetted.path / clone)
    return digest, left_out


def _stage(
    source: Path, txn: _Dir, clone: str, skill: str, expected_hash: str | None
) -> tuple[str, list[str]]:
    """Write `txn/new` (the copy, read-only, hash checked) and `txn/meta`."""
    fd = txn.create("meta", 0o600)
    try:
        _write_all(fd, json.dumps({"clone": clone, "skill": skill}).encode())
    finally:
        os.close(fd)
    left_out: list[str] = []
    with _Dir.open_root(source) as src, txn.make_sub("new") as new:
        _copy_tree_into(src, new, left_out)
        _make_read_only_dir(new)
    digest = hash_folder(txn.path / "new", require_read_only=True)
    if expected_hash is not None and digest != expected_hash:
        raise CopyError(
            "the scanned copy changed after it was built (a scanner or another "
            "process wrote to it): the vetted copy is not made"
        )
    return digest, sorted(left_out)


def drop_vetted_copy(clone: str, skill: str) -> bool:
    """Remove a skill's vetted copy; True when one was there (R9a).

    Refuses when `vetted/` or `vetted/<clone>` is a link, and removes through folder
    descriptors only, so nothing outside the vetted tree is touched. It does not touch
    the lock file: the caller calls `clear_vetted` on the lock entry, which keeps the
    scan results, preferably first, so a crash leaves an orphan folder rather than a
    lock entry for a missing copy. Runs under the writer lock.
    """
    vetted_path(clone, skill)
    with _writer_lock():
        vetted = _open_vetted_root(create=False)
        if vetted is None:
            return False
        with vetted:
            _recover_tmp(vetted)
            try:
                clone_dir = vetted.sub(clone)
            except FileNotFoundError:
                return False
            with clone_dir:
                existed = skill in clone_dir.names()
                try:
                    _remove_at(clone_dir, skill)
                except OSError as exc:
                    raise CopyError(
                        f"cannot remove the vetted copy of {skill}: {exc}"
                    ) from exc
            return existed


def check_vetted_copy(path: Path, expected_hash: str) -> str:
    """R32a: "ok", "changed" or "missing", from the stdlib hash alone.

    A file or folder that is writable counts as changed: the copy must stay read-only.
    """
    try:
        actual = hash_folder(path, require_read_only=True)
    except FileNotFoundError:
        return "missing"
    except (OSError, CopyError):
        return "changed"
    return "ok" if actual == expected_hash else "changed"


# Lock file (R32, R32e, R10h)


class LockFileError(Exception):
    """The lock file cannot be read; skillm never resets it on its own."""


VERDICTS = ("pass", "warn", "block", "incomplete")
# `incomplete_reason` values of a gap or a model refusal, which are stored (R10i).
STORABLE_INCOMPLETE_REASONS = frozenset(
    {
        "oversize",
        "symlink_outside",
        "nested_git",
        "unreadable",
        "missing_skill_md",
        "refusal",
    }
)
_HEX64 = re.compile(r"[0-9a-f]{64}")


def cap_scan_output(text: str) -> str:
    """Scanner output as stored: at most SCAN_OUTPUT_MAX_BYTES including a marker, so
    one noisy scan cannot push the lock file past the size `load_lock` accepts. A
    capped text is within the limit, so capping it again changes nothing."""
    raw = text.encode("utf-8", "surrogatepass")
    if len(raw) <= SCAN_OUTPUT_MAX_BYTES:
        return text
    marker = f"\n[truncated by skillm: {len(raw)} bytes in all]"
    room = SCAN_OUTPUT_MAX_BYTES - len(marker.encode())
    return raw[:room].decode("utf-8", "ignore") + marker


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _is_iso_time(text: Any) -> bool:
    if not isinstance(text, str) or not text:
        return False
    try:
        datetime.fromisoformat(text)
    except ValueError:
        return False
    return True


@dataclass
class RuleScanRecord:
    """The rule-based scanner's result for one scanned copy (R32e)."""

    skill_sha256: str
    passed: bool
    version: str
    output: str
    time: str
    commit: str | None = None
    fingerprint: str = ""  # scan_fingerprint() of the scanned copy it ran on

    def __post_init__(self) -> None:
        self.output = cap_scan_output(self.output)


@dataclass
class ModelScanRecord:
    """One stored `skilljudge scan` result and the owner's confirmation of it (R32c)."""

    skill_sha256: str
    verdict: str
    prompt_hash: str
    skilljudge_version: str
    arms: dict[str, dict[str, Any]]
    time: str
    commit: str | None = None
    confirmed_at: str | None = None
    fingerprint: str = ""  # scan_fingerprint() of the scanned copy it ran on

    @property
    def findings(self) -> list[Any]:
        return [f for arm in self.arms.values() for f in arm["findings"]]

    @property
    def notes(self) -> list[Any]:
        return [n for arm in self.arms.values() for n in arm["notes"]]

    @property
    def incomplete_reasons(self) -> list[str]:
        return [r for arm in self.arms.values() if (r := arm["incomplete_reason"])]


@dataclass
class VettedRecord:
    """The vetted copy's hash; its folder is derived from the lock key, never stored."""

    sha256: str
    time: str
    commit: str | None = None
    # `skilljudge hash` of the scanned copy the vetted copy came from; `update` (R31)
    # compares a new scanned copy with it, since the stored model scan can be newer.
    skill_sha256: str | None = None


@dataclass
class LockEntry:
    """Everything stored for one library skill; each part is None until it exists."""

    repo_url: str | None = None
    rule_scan: RuleScanRecord | None = None
    model_scan: ModelScanRecord | None = None
    vetted: VettedRecord | None = None


@dataclass
class Lock:
    skills: dict[str, LockEntry] = field(default_factory=dict)


def lock_key(clone: str, skill: str) -> str:
    """The lock entry key, `<clone>/<skill>`, the same pair as the vetted path."""
    return f"{_check_name(clone, 'clone')}/{_check_name(skill, 'skill')}"


def _bad(where: str, why: str) -> LockFileError:
    return LockFileError(f"the lock file is corrupt: {where}: {why}")


def _get(
    data: dict[str, Any],
    key: str,
    kinds: tuple[type, ...],
    where: str,
    empty_ok: bool = False,
) -> Any:
    value = data.get(key)
    if not isinstance(value, kinds) or (kinds == (str,) and not value and not empty_ok):
        names = "/".join(k.__name__ for k in kinds)
        raise _bad(f"{where}.{key}", f"expected {names}, found {value!r}")
    return value


def _strict(data: Any, allowed: set[str], where: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise _bad(where, "expected an object")
    extra = set(data) - allowed
    if extra:
        raise _bad(where, f"unknown field(s) {sorted(extra)}")
    return data


def _arms_from_json(value: Any, where: str) -> dict[str, dict[str, Any]]:
    if not isinstance(value, dict):
        raise _bad(where, "expected an object")
    arms: dict[str, dict[str, Any]] = {}
    for name, arm in value.items():
        spot = f"{where}.{name}"
        _strict(arm, {"findings", "notes", "incomplete_reason"}, spot)
        reason = arm.get("incomplete_reason")
        if reason is not None and not isinstance(reason, str):
            raise _bad(f"{spot}.incomplete_reason", "expected string or null")
        arms[name] = {
            "findings": _get(arm, "findings", (list,), spot),
            "notes": _get(arm, "notes", (list,), spot),
            "incomplete_reason": reason,
        }
    return arms


def _opt_str(data: dict[str, Any], key: str, where: str) -> str | None:
    value = data.get(key)
    if value is not None and not isinstance(value, str):
        raise _bad(f"{where}.{key}", "expected string or null")
    return value


def _rule_from_json(data: Any, where: str) -> RuleScanRecord:
    data = _strict(data, set(RuleScanRecord.__dataclass_fields__), where)
    return RuleScanRecord(
        _get(data, "skill_sha256", (str,), where),
        _get(data, "passed", (bool,), where),
        _get(data, "version", (str,), where),
        _get(data, "output", (str,), where, empty_ok=True),
        _get(data, "time", (str,), where),
        _opt_str(data, "commit", where),
        _get(data, "fingerprint", (str,), where),
    )


def model_record_problem(record: ModelScanRecord) -> str | None:
    """Why a model-scan record is invalid, or None; one check for load, save, confirm."""
    if record.verdict not in VERDICTS:
        return f"unknown verdict {record.verdict!r}"
    if record.verdict == "incomplete" and not incomplete_is_storable(record.arms):
        return "an incomplete result needs a gap or refusal reason (R10i)"
    if record.confirmed_at is not None:
        if record.verdict not in ("warn", "incomplete"):
            return f"a {record.verdict} result cannot be confirmed"
        if not _is_iso_time(record.confirmed_at):
            return f"confirmed_at {record.confirmed_at!r} is not an ISO timestamp"
    return None


def _model_from_json(data: Any, where: str) -> ModelScanRecord:
    data = _strict(data, set(ModelScanRecord.__dataclass_fields__), where)
    record = ModelScanRecord(
        _get(data, "skill_sha256", (str,), where),
        _get(data, "verdict", (str,), where),
        _get(data, "prompt_hash", (str,), where),
        _get(data, "skilljudge_version", (str,), where),
        _arms_from_json(data.get("arms"), f"{where}.arms"),
        _get(data, "time", (str,), where),
        _opt_str(data, "commit", where),
        _opt_str(data, "confirmed_at", where),
        _get(data, "fingerprint", (str,), where),
    )
    problem = model_record_problem(record)
    if problem:
        raise _bad(where, problem)
    return record


def _vetted_from_json(data: Any, where: str) -> VettedRecord:
    data = _strict(data, set(VettedRecord.__dataclass_fields__), where)
    return VettedRecord(
        _get(data, "sha256", (str,), where),
        _get(data, "time", (str,), where),
        _opt_str(data, "commit", where),
        _opt_str(data, "skill_sha256", where),
    )


def _entry_from_json(data: Any, where: str) -> LockEntry:
    names = {"repo_url", "rule_scan", "model_scan", "vetted"}
    data = _strict(data, names, where)
    parsers = {
        "rule_scan": _rule_from_json,
        "model_scan": _model_from_json,
        "vetted": _vetted_from_json,
    }
    parts = {
        key: (parse(data[key], f"{where}.{key}") if data.get(key) is not None else None)
        for key, parse in parsers.items()
    }
    return LockEntry(_opt_str(data, "repo_url", where), **parts)


def lock_from_json(data: Any) -> Lock:
    """Parse and validate the lock file's JSON; every defect names its place."""
    data = _strict(data, {"version", "skills"}, "top level")
    if data.get("version") != LOCK_VERSION:
        raise _bad("version", f"expected {LOCK_VERSION}, found {data.get('version')!r}")
    skills = _get(data, "skills", (dict,), "top level")
    lock = Lock()
    for key, raw in skills.items():
        clone, _, skill = key.partition("/")
        try:
            lock_key(clone, skill)
        except CopyError:
            raise _bad(f"skills.{key}", "the key must be <clone>/<skill>") from None
        lock.skills[key] = _entry_from_json(raw, f"skills.{key}")
    folded: dict[str, str] = {}
    for key in lock.skills:
        other = folded.setdefault(key.casefold(), key)
        if other != key:
            raise _bad(f"skills.{key}", f"names the same vetted folder as {other!r}")
    return lock


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for key, value in pairs:
        if key in found:
            raise ValueError(f"duplicate key {key!r}")
        found[key] = value
    return found


def _read_lock_bytes(path: Path) -> bytes | None:
    """The lock file's bytes; None when absent. A link, a special file, a file of
    another user or an oversize file is refused."""
    flags = os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_BINARY
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise LockFileError(
            f"cannot open the lock file {path} (a link is refused): {exc}"
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise LockFileError(f"the lock file {path} is not a regular file")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise LockFileError(f"the lock file {path} belongs to another user")
        if st.st_size > LOCK_MAX_BYTES:
            raise LockFileError(f"the lock file {path} is larger than {LOCK_MAX_BYTES}")
        chunks = []
        while chunk := os.read(fd, _CHUNK):
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def load_lock(path: Path | None = None) -> Lock:
    """Read the lock file; a missing file is an empty lock, a corrupt one an error."""
    path = path or get_paths().lock_file
    raw = _read_lock_bytes(path)
    if raw is None:
        return Lock()
    try:
        return lock_from_json(json.loads(raw, object_pairs_hook=_no_duplicate_keys))
    except (ValueError, LockFileError) as exc:
        raise LockFileError(
            f"{path}: {exc}. skillm does not reset it: repair the file, or move it "
            f"aside (its scan results are then paid for again) and run the command again"
        ) from exc


def save_lock(lock: Lock, path: Path | None = None) -> None:
    """Write the lock file atomically: a temporary file beside it, then a rename.

    The same validation as `load_lock` runs first, so an invalid record never reaches
    the file; the folder is synced after the rename.
    """
    path = path or get_paths().lock_file
    payload = {
        "version": LOCK_VERSION,
        "skills": {key: asdict(entry) for key, entry in sorted(lock.skills.items())},
    }
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    try:
        lock_from_json(json.loads(text))
    except LockFileError as exc:
        raise LockFileError(f"refusing to save an invalid lock: {exc}") from exc
    size = len(text.encode("utf-8"))
    if size > LOCK_MAX_BYTES:
        raise LockFileError(
            f"refusing to save the lock: {size} bytes is more than the {LOCK_MAX_BYTES} "
            "that skillm reads back; the old file is kept"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".lock-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass
        raise
    _fsync_dir(path.parent)


@contextmanager
def locked_lock(path: Path | None = None) -> Iterator[Lock]:
    """Load the lock file under the writer lock, yield it, save it on a clean exit
    when it changed (an unchanged lock, or a missing file left empty, is not written).

    The lock is held on a sidecar file, since `save_lock` replaces the lock file itself;
    it orders skillm processes and threads (the CLI and the dashboard), is reentrant in
    a thread, and is the same lock `make_vetted_copy` and `drop_vetted_copy` take, so a
    caller can publish a vetted copy and record it in one locked step. It is a no-op
    across processes off POSIX. Keep the block short: never run a scan while holding it.
    """
    path = path or get_paths().lock_file
    with _file_lock(_lock_sidecar(path)):
        lock = load_lock(path)
        before = asdict(lock)
        yield lock
        if asdict(lock) != before:
            save_lock(lock, path)


def _normalize_arms(arms: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The fields skillm keeps from each arm of a `skilljudge scan` result (R10h)."""
    kept: dict[str, dict[str, Any]] = {}
    for name, arm in arms.items():
        kept[name] = {
            "findings": list(arm.get("findings") or []),
            "notes": list(arm.get("notes") or []),
            "incomplete_reason": arm.get("incomplete_reason"),
        }
    return kept


def incomplete_is_storable(arms: dict[str, dict[str, Any]]) -> bool:
    """R10i: an `incomplete` is stored only with at least one reason, all of them a gap
    or a refusal; a failed call (`transport`, ...) or no reason at all is not."""
    reasons = [r for arm in arms.values() if (r := arm.get("incomplete_reason"))]
    return bool(reasons) and all(r in STORABLE_INCOMPLETE_REASONS for r in reasons)


def record_model_scan(
    entry: LockEntry,
    *,
    skill_sha256: str,
    verdict: str,
    prompt_hash: str,
    skilljudge_version: str,
    arms: dict[str, Any],
    fingerprint: str,
    commit: str | None = None,
) -> ModelScanRecord:
    """Store a new model-scan result on `entry`; an earlier confirmation is dropped (R32c).

    `fingerprint` is the scanned copy's `scan_fingerprint`. An invalid result, such as
    an `incomplete` from a failed call (R10i), raises ValueError and stores nothing.
    """
    record = ModelScanRecord(
        skill_sha256,
        verdict,
        prompt_hash,
        skilljudge_version,
        _normalize_arms(arms),
        _now(),
        commit,
        None,
        fingerprint,
    )
    problem = model_record_problem(record)
    if problem or not fingerprint:
        raise ValueError(problem or "a model-scan result needs the copy's fingerprint")
    entry.model_scan = record
    return record


def confirm_model_scan(entry: LockEntry, when: str | None = None) -> None:
    """Store the owner's confirmation of the last stored `warn` or `incomplete` (R10j)."""
    record = entry.model_scan
    if record is None or record.verdict not in ("warn", "incomplete"):
        raise ValueError("only a stored warn or incomplete result can be confirmed")
    stamp = when or _now()
    if not _is_iso_time(stamp):
        raise ValueError(f"{stamp!r} is not an ISO timestamp")
    candidate = ModelScanRecord(**{**asdict(record), "confirmed_at": stamp})
    problem = model_record_problem(candidate)
    if problem:
        raise ValueError(problem)
    record.confirmed_at = stamp


def record_vetted(
    entry: LockEntry,
    copy: VettedCopy,
    commit: str | None = None,
    skill_sha256: str | None = None,
) -> None:
    entry.vetted = VettedRecord(copy.sha256, _now(), commit, skill_sha256)


def clear_vetted(entry: LockEntry) -> None:
    """R9a: the vetted copy is gone; the scan results and confirmation stay."""
    entry.vetted = None


# Reuse predicates (R32c as revised, R32e): pure, no I/O


def rule_scan_reusable(
    record: RuleScanRecord | None,
    skill_sha256: str,
    scanner_version: str,
    fingerprint: str,
) -> bool:
    """A stored rule-scan result, passing or not, while the files, skillm's fingerprint
    and the scanner version all match."""
    return (
        record is not None
        and bool(fingerprint)
        and record.skill_sha256 == skill_sha256
        and record.fingerprint == fingerprint
        and record.version == scanner_version
    )


def model_scan_reusable(
    record: ModelScanRecord | None,
    skill_sha256: str,
    prompt_hash: str,
    skilljudge_version: str,
    fingerprint: str,
) -> bool:
    """A `pass` while the files match (both hashes); any other verdict only while the
    prompt and version do too."""
    if record is None or not fingerprint or record.fingerprint != fingerprint:
        return False
    if record.skill_sha256 != skill_sha256:
        return False
    if record.verdict == "pass":
        return True
    return (
        record.prompt_hash == prompt_hash
        and record.skilljudge_version == skilljudge_version
    )


def model_scan_cleared(record: ModelScanRecord | None) -> bool:
    """True when the stored result lets the skill in: a `pass`, or a confirmed flag (R10j)."""
    if record is None or model_record_problem(record):
        return False
    if record.verdict == "pass":
        return True
    return record.verdict in ("warn", "incomplete") and record.confirmed_at is not None


# Scanner processes: where they come from, and bounded output (R10i)


def find_tool(name: str) -> str | None:
    """The absolute path of `name` found in the absolute directories of PATH only.

    An empty or relative entry never counts, and the current directory is never
    searched, on any system: a skill clone the command runs in must not supply the
    scanner. On Windows the PATHEXT suffixes are tried."""
    suffixes = [""]
    if sys.platform == "win32" and not os.path.splitext(name)[1]:
        suffixes = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").lower().split(";")
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        for suffix in suffixes:
            candidate = os.path.join(entry, name + suffix)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


TOOL_STDOUT_MAX_BYTES = 1024 * 1024
TOOL_STDERR_MAX_BYTES = 256 * 1024
_READ_CHUNK = 64 * 1024


class ToolRunError(Exception):
    """A tool did not run to its end within its limits: it could not start, ran past
    its time, or printed more than its byte caps; the process group was killed."""


@dataclass(frozen=True)
class ToolRun:
    returncode: int
    stdout: str
    stderr: str


class _Capture(threading.Thread):
    """Read one pipe up to `cap` bytes, keeping the head; `over` is set at the first
    byte past the cap and the reader stops, so the caller can kill the process."""

    def __init__(self, stream: Any, cap: int) -> None:
        super().__init__(daemon=True)
        self.stream = stream
        self.cap = cap
        self.data = bytearray()
        self.over = threading.Event()

    def run(self) -> None:
        try:
            while chunk := self.stream.read1(_READ_CHUNK):
                room = self.cap - len(self.data)
                self.data += chunk[: max(room, 0)]
                if len(chunk) > room:
                    self.over.set()
                    return
        except (OSError, ValueError):
            return


def _wait_for_tool(
    proc: "subprocess.Popen[bytes]",
    readers: Sequence[_Capture],
    timeout: float,
    name: str,
) -> None:
    """Wait for the process; kill its group on the time limit or a byte cap."""
    end = time.monotonic() + timeout
    while True:
        try:
            proc.wait(timeout=0.05)
            for reader in readers:  # a last burst may still be in the pipe
                reader.join(1)
            return
        except subprocess.TimeoutExpired:
            pass
        if any(r.over.is_set() for r in readers):
            _kill(proc)
            proc.wait()
            raise ToolRunError(f"{name} printed more than its output limit")
        if time.monotonic() >= end:
            _kill(proc)
            proc.wait()
            raise ToolRunError(f"{name} did not finish within {timeout:.0f} s")


def _end_tool(proc: "subprocess.Popen[bytes]", readers: Sequence[_Capture]) -> None:
    """Leave no process of the tool behind and wait a bounded time for the pipes.

    The group dies after a byte cap even when the main process already exited (a
    child may still hold a pipe), and after a pipe that stays open for a second. A
    pipe whose reader is still blocked is not closed here: closing it would wait for
    that reader."""
    if any(r.over.is_set() for r in readers):
        _kill(proc)
    for reader in readers:
        reader.join(1)
    if any(r.is_alive() for r in readers):
        _kill(proc)
        for reader in readers:
            reader.join(2)
    for stream, reader in ((proc.stdout, readers[0]), (proc.stderr, readers[1])):
        if stream is not None and not reader.is_alive():
            stream.close()


def run_tool(command: Sequence[str], timeout: float, name: str) -> ToolRun:
    """Run a tool with the caller's environment and no input, reading stdout up to 1
    MiB and stderr up to 256 KiB. A tool that goes past a cap or the time limit is
    killed with its process group and raises ToolRunError; text is decoded leniently,
    since it echoes a hostile skill."""
    try:
        proc = subprocess.Popen(
            list(command),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=os.name == "posix",
        )
    except OSError as exc:
        raise ToolRunError(f"cannot run {name}: {exc}") from exc
    assert proc.stdout is not None and proc.stderr is not None
    readers = [
        _Capture(proc.stdout, TOOL_STDOUT_MAX_BYTES),
        _Capture(proc.stderr, TOOL_STDERR_MAX_BYTES),
    ]
    for reader in readers:
        reader.start()
    try:
        _wait_for_tool(proc, readers, timeout, name)
    finally:
        _end_tool(proc, readers)
    if any(r.over.is_set() for r in readers):
        raise ToolRunError(f"{name} printed more than its output limit")
    out, err = (bytes(r.data).decode("utf-8", "replace") for r in readers)
    return ToolRun(proc.returncode, out, err)


# skilljudge hash (R32b)


class SkillHashError(Exception):
    """`skilljudge hash` could not give a hash."""


@dataclass(frozen=True)
class SkillHash:
    skill_sha256: str
    prompt_hash: str
    version: str


def skill_hash(folder: Path, timeout: float = 120.0) -> SkillHash:
    """Run `skilljudge hash <folder>` from PATH (no model call, no `--source-root`).

    Both hashes must be 64 lowercase hex digits and the version a short printable
    string, else the output is refused.
    """
    exe = find_tool("skilljudge")
    if exe is None:
        raise SkillHashError(
            "skilljudge is not on PATH (version 0.3.0 or later has `hash`)"
        )
    try:
        done = run_tool([exe, "hash", str(folder)], timeout, "skilljudge hash")
    except ToolRunError as exc:
        raise SkillHashError(f"skilljudge hash failed to run: {exc}") from exc
    if done.returncode == 4:
        detail = scanner_text(done.stderr.strip()[:300])
        raise SkillHashError(
            f"skilljudge hash rejected {folder} (exit 4: bad input): {detail}"
        )
    if done.returncode != 0:
        raise SkillHashError(f"skilljudge hash exited {done.returncode} for {folder}")
    try:
        data = json.loads(done.stdout, object_pairs_hook=_no_duplicate_keys)
        sha, prompt, version = (
            data[k] for k in ("skill_sha256", "prompt_hash", "version")
        )
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise SkillHashError(
            f"skilljudge hash printed no usable JSON hash line: {exc}"
        ) from exc
    hashes_ok = all(isinstance(h, str) and _HEX64.fullmatch(h) for h in (sha, prompt))
    version_ok = (
        isinstance(version, str) and 0 < len(version) <= 64 and version.isprintable()
    )
    if not (hashes_ok and version_ok):
        raise SkillHashError(
            "skilljudge hash printed an invalid hash line: skill_sha256 and "
            "prompt_hash must be 64 lowercase hex digits and version short printable text"
        )
    return SkillHash(sha, prompt, version)


# --- Scan gate (R10 to R10k, R32c, R32e, R35, R46, R9a) ---

RULE_SCANNER_PACKAGE = "cisco-ai-skill-scanner"
# One exact release (D100): 2.3.2 was the newest one the owner's intake rule accepts
# when this slice was built; 2.3.3 was two days old.
RULE_SCANNER_VERSION = "2.3.2"
RULE_SCANNER_COMMAND = "skill-scanner"
EU_BASE_URL = "https://eu.openrouter.ai"
GLOBAL_BASE_URL = "https://openrouter.ai"  # skilljudge's default; shown, never sent
RULE_SCAN_TIMEOUT = 900.0  # seconds; the first run may fetch the pinned package
# The two lines of the scanner's `--format summary` report on stdout (R32e), each at
# the start of a line once colour codes are gone. Only these lines count, the last of
# each: a finding's text that quotes them cannot decide the result.
RULE_SCAN_TOTAL = re.compile(r"^Total Findings:[ \t]*(\d{1,9})[ \t]*\r?$", re.MULTILINE)
RULE_SCAN_MAX = re.compile(
    r"^Max Severity:[ \t]*([A-Za-z]{2,10})[ \t]*\r?$", re.MULTILINE
)
_ANSI_CODES = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
# Severity levels from the lowest; `--fail-on-severity medium` fails on MEDIUM and up.
RULE_SCAN_LEVELS = ("NONE", "SAFE", "INFO", "LOW", "MEDIUM", "HIGH", "CRITICAL")
RULE_SCAN_FAIL_FROM = RULE_SCAN_LEVELS.index("MEDIUM")
MODEL_SCAN_TIMEOUT = 900.0
MODEL_OUTPUT_MAX_BYTES = 1024 * 1024
MODEL_ARMS_MAX = 16
# skilljudge's exit codes and the verdict each one means (R10c).
MODEL_EXIT_VERDICTS = {0: "pass", 1: "warn", 2: "block", 3: "incomplete"}
_FINDING_CHARS = 400
_FINDINGS_SHOWN = 20
_ERROR_OUTPUT_CHARS = 4000


class ScanToolError(Exception):
    """A scanner gave no usable result: the skill fails, the owner retries, and nothing
    is stored (R10i)."""


@dataclass(frozen=True)
class GateOutcome:
    """What the scan gate made of one library skill: its vetted copy, or why not."""

    target: Path | None = None
    error: CliError | None = None
    notes: tuple[str, ...] = ()


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + " [cut]"


def _read_text_fd(fd: int, shown: Path) -> tuple[str | None, str]:
    """(text, problem) of an open file as text: a regular file only, at most
    DASHBOARD_TEXT_MAX bytes, `[cut]` marking a longer one (R24d, R29). Closes `fd`."""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None, f"{home_short(shown)} is not a regular file"
        with os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read(DASHBOARD_TEXT_MAX + 1)
    except OSError as err:
        return None, f"{home_short(shown)} cannot be read ({err.strerror})"
    finally:
        os.close(fd)
    text = raw[:DASHBOARD_TEXT_MAX].decode("utf-8", errors="replace")
    return text + ("\n[cut]" if len(raw) > DASHBOARD_TEXT_MAX else ""), ""


def _read_text_limited(path: Path) -> tuple[str | None, str]:
    """A `SKILL.md` of a private copy skillm made, read as text; the last component is
    never followed as a link."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as err:
        return None, f"{home_short(path)} cannot be read ({err.strerror})"
    return _read_text_fd(fd, path)


def _read_skill_md_below(folder: str) -> tuple[str | None, str]:
    """The `SKILL.md` of a skill folder given as a fully resolved path, read by walking
    down from the root with `O_NOFOLLOW` on every component (slice 5's `_Dir`), so a
    link swapped in after the path was approved is refused, not followed (R24d)."""
    shown = Path(folder) / "SKILL.md"
    try:
        with ExitStack() as stack:
            here = stack.enter_context(_Dir.open_root(Path(Path(folder).anchor)))
            for part in Path(folder).parts[1:]:
                here = stack.enter_context(here.sub(part))
            fd = here.open_read("SKILL.md")
    except (OSError, CopyError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) else str(exc)
        return None, f"{home_short(shown)} cannot be read ({reason})"
    return _read_text_fd(fd, shown)


# The text of a scanned SKILL.md that waits for the owner's decision (R24e): a bounded
# copy taken from the scanned snapshot, kept by the id of the result it belongs to, so
# what the owner reads is what the scanner read. Only the last few are kept.
SCANNED_TEXTS_KEPT = 16
_scanned_texts: dict[str, str] = {}
_scanned_texts_lock = threading.Lock()


def remember_scanned_text(key: str, copy_path: Path) -> None:
    """Keep a bounded copy of the scanned `SKILL.md` under `key` (a result id)."""
    text, problem = _read_text_limited(copy_path / "SKILL.md")
    shown = text if text is not None else f"SKILL.md cannot be shown: {problem}"
    with _scanned_texts_lock:
        _scanned_texts.pop(key, None)
        _scanned_texts[key] = shown
        while len(_scanned_texts) > SCANNED_TEXTS_KEPT:
            del _scanned_texts[next(iter(_scanned_texts))]


def scanned_text(key: str) -> str | None:
    """The kept text of a pending result, or None when it is gone."""
    with _scanned_texts_lock:
        return _scanned_texts.get(key)


def _as_text(value: object) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


# The two scanners


def run_rule_scanner(folder: Path) -> tuple[bool, str]:
    """Run the pinned rule-based scanner on a scanned copy (R10): (passed, output).

    A scanner that cannot run, times out, is killed, prints past its byte caps or ends
    without its summary is a failed call (nothing stored, R32e); with the summary, the
    exit code is its verdict.
    """
    exe = find_tool("uvx")
    if exe is None:
        raise ScanToolError(
            "uvx is not on PATH, so the rule-based scanner cannot run (install uv)"
        )
    command = [
        exe,
        "--from",
        f"{RULE_SCANNER_PACKAGE}=={RULE_SCANNER_VERSION}",
        RULE_SCANNER_COMMAND,
        "scan",
        str(folder),
        "--fail-on-severity",
        "medium",
        "--format",
        "summary",
    ]
    try:
        done = run_tool(command, RULE_SCAN_TIMEOUT, "the rule-based scanner")
    except ToolRunError as exc:
        raise ScanToolError(str(exc)) from exc
    if done.returncode < 0:
        raise ScanToolError(
            f"the rule-based scanner was killed (signal {-done.returncode})"
        )
    output = (done.stdout + done.stderr).strip()
    problem = rule_report_problem(done.stdout, done.returncode)
    if problem:
        raise ScanToolError(
            f"the rule-based scanner {problem} "
            f"({scanner_text(_clip(output, 300)) or 'no output'})"
        )
    return done.returncode == 0, cap_scan_output(output)


def rule_report_problem(stdout: str, code: int) -> str | None:
    """Why the scanner's report cannot be trusted with exit code `code`, or None.

    R32e: a result is stored only when the report is whole and says what the exit code
    says for `--fail-on-severity medium`: exit 0 with no finding or none of MEDIUM or
    above, a non-zero exit with a finding of MEDIUM or above. No report, or one that
    disagrees, came from `uvx`, a crash or a hostile skill, not from a verdict."""
    text = _ANSI_CODES.sub("", stdout)
    totals, levels = RULE_SCAN_TOTAL.findall(text), RULE_SCAN_MAX.findall(text)
    if not totals or not levels:
        return f"exited {code} without its summary"
    total, level = int(totals[-1]), levels[-1].upper()
    if level not in RULE_SCAN_LEVELS:
        return f"reported the unknown severity {scanner_text(level)!r}"
    refuses = RULE_SCAN_LEVELS.index(level) >= RULE_SCAN_FAIL_FROM
    if refuses and total == 0:
        return "reported a severity but no finding"
    if code == 0 and refuses:
        return f"exited 0 but reported {level}"
    if code != 0 and not refuses:
        return f"exited {code} but reported {level} with {total} finding(s)"
    return None


_VERDICT_RANK = {"pass": 0, "warn": 1, "incomplete": 2, "block": 3}
MODEL_DEPTH_MAX = 12


def _deeper_than(value: Any, limit: int) -> bool:
    """True when JSON `value` nests more than `limit` levels (no recursion)."""
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if depth > limit:
            return True
        children = (
            item.values()
            if isinstance(item, dict)
            else item
            if isinstance(item, list)
            else ()
        )
        stack.extend((child, depth + 1) for child in children)
    return False


def _checked_arm(name: str, arm: Any) -> str:
    """One arm of a scan result must hold what skilljudge 0.3.0 writes for it: one of
    the four verdicts, lists `findings` and `notes`, a string or null reason (R10h).
    Returns the arm's verdict."""
    where = f"skilljudge scan arm {scanner_text(_clip(name, _LABEL_CHARS))!r}"
    if not isinstance(arm, dict):
        raise ScanToolError(f"{where} is not an object")
    verdict = arm.get("verdict")
    if not isinstance(verdict, str) or verdict not in _VERDICT_RANK:
        raise ScanToolError(f"{where} has no valid verdict")
    for key in ("findings", "notes"):
        if not isinstance(arm.get(key), list):
            raise ScanToolError(f"{where}: {key} is not a list")
    reason = arm.get("incomplete_reason")
    if reason is not None and not isinstance(reason, str):
        raise ScanToolError(f"{where}: bad incomplete_reason")
    # An incomplete arm needs a gap or a refusal as its reason, and only an incomplete
    # arm has one: so a failed call in one arm can never ride on another arm's reason
    # into a result the owner may confirm (R10i).
    if verdict == "incomplete":
        if reason not in STORABLE_INCOMPLETE_REASONS:
            shown = scanner_text(_clip(reason, 64)) if reason else "no reason given"
            raise ScanToolError(f"the model call failed ({shown})")
    elif reason is not None:
        raise ScanToolError(f"{where}: a reason on a {verdict} arm")
    return verdict


def _checked_arms(value: Any) -> tuple[dict[str, dict[str, Any]], str]:
    """The arms of a scan result, validated, and the worst of their verdicts (block >
    incomplete > warn > pass, as skilljudge combines them)."""
    if not isinstance(value, dict) or not value or len(value) > MODEL_ARMS_MAX:
        raise ScanToolError("skilljudge scan printed no usable `arms` object")
    verdicts = [_checked_arm(str(name), arm) for name, arm in value.items()]
    arms = _normalize_arms(value)
    if _deeper_than(arms, MODEL_DEPTH_MAX):
        raise ScanToolError("skilljudge scan printed findings nested too deeply")
    return arms, max(verdicts, key=_VERDICT_RANK.__getitem__)


def _model_json(stdout: str, code: int) -> dict[str, Any]:
    """The one JSON object of a scan whose exit code is 0 to 3 (R10i)."""
    if code not in MODEL_EXIT_VERDICTS:
        raise ScanToolError(
            f"skilljudge scan exited {code}"
            + (" (bad input, a missing key or no credit)" if code == 4 else "")
        )
    if len(stdout.encode("utf-8", "replace")) > MODEL_OUTPUT_MAX_BYTES:
        raise ScanToolError("skilljudge scan printed more than 1 MiB")
    try:
        data = json.loads(stdout, object_pairs_hook=_no_duplicate_keys)
    except (ValueError, RecursionError):
        raise ScanToolError("skilljudge scan did not print one JSON result") from None
    if not isinstance(data, dict):
        raise ScanToolError("skilljudge scan did not print one JSON object")
    return data


def parse_model_output(
    stdout: str, code: int, expected: SkillHash
) -> tuple[str, dict[str, dict[str, Any]]]:
    """Check one `skilljudge scan --json` result (R10h, R10i): (verdict, arms).

    Anything unusable raises ScanToolError, so nothing is stored: an exit code other
    than 0 to 3, output that is not one JSON object, a verdict that disagrees with the
    exit code or from the worst of its arms' verdicts, hashes other than the ones
    `skilljudge hash` gave for this copy, and an arm that is `incomplete` for any
    reason but a gap or a refusal.
    """
    data = _model_json(stdout, code)
    verdict = data.get("verdict")
    if verdict != MODEL_EXIT_VERDICTS[code]:
        shown = scanner_text(_clip(str(verdict), 40))
        raise ScanToolError(
            f"the verdict {shown!r} disagrees with skilljudge's exit code {code}"
        )
    if data.get("skill_sha256") != expected.skill_sha256:
        raise ScanToolError("skilljudge scanned other files than the copy skillm made")
    if data.get("prompt_hash") != expected.prompt_hash:
        raise ScanToolError("skilljudge changed its prompt between hash and scan")
    arms, worst_arm = _checked_arms(data.get("arms"))
    if verdict != worst_arm:
        raise ScanToolError(
            f"the verdict {verdict!r} is not the worst arm verdict ({worst_arm!r})"
        )
    return str(verdict), arms


def run_model_scan(
    folder: Path, eu: bool, expected: SkillHash
) -> tuple[str, dict[str, dict[str, Any]]]:
    """Run `skilljudge scan <folder> --json` from PATH with the caller's environment
    (R10b, R10e), so `OPENROUTER_API_KEY` reaches it and skillm never reads it."""
    exe = find_tool("skilljudge")
    if exe is None:
        raise ScanToolError("skilljudge is not on PATH")
    command = [exe, "scan", str(folder), "--json"]
    if eu:
        command += ["--base-url", EU_BASE_URL]
    try:
        done = run_tool(command, MODEL_SCAN_TIMEOUT, "skilljudge scan")
    except ToolRunError as exc:
        raise ScanToolError(str(exc)) from exc
    try:
        return parse_model_output(done.stdout, done.returncode, expected)
    except ScanToolError as exc:
        if done.returncode == 4 and done.stderr.strip():
            detail = scanner_text(done.stderr.strip()[:300])
            raise ScanToolError(f"{exc}: {detail}") from None
        raise


def apply_link_rule(
    verdict: str, arms: dict[str, dict[str, Any]], copy: ScannedCopy
) -> tuple[str, dict[str, dict[str, Any]]]:
    """R10f: a scanned copy that lost links is `incomplete` with `symlink_outside`
    whatever the judge said, since the judge never saw those links. An attack the
    judge found stays a `block`: the rule only ever adds a doubt."""
    reason = scan_forced_incomplete(copy)
    if reason is None or verdict == "block":
        return verdict, arms
    forced = dict(arms)
    name = "skillm"
    while name in forced:
        name += "_"
    forced[name] = {
        "findings": [f"link left out of the copy: {p} -> {t}" for p, t in copy.links],
        "notes": [],
        "incomplete_reason": reason,
    }
    return "incomplete", forced


# What the owner reads


def result_id(record: ModelScanRecord) -> str:
    """The short name of one stored result (R10k): the first 12 hex digits of the hash
    of its file hash, its prompt hash and the time it was stored, so a new scan of the
    same files is another result and needs its own confirmation. A printed confirm
    command carries it, so it can only confirm the result that was shown."""
    text = f"{record.skill_sha256}\n{record.prompt_hash}\n{record.time}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


_LABEL_CHARS = 64  # of an arm's name
_ENTRIES_SHOWN = 50  # of one arm's findings, and of its notes
_RENDER_MAX_CHARS = 64 * 1024  # of all the scanner text one refusal shows


def _data_line(label: str, value: object) -> str:
    """One line of scanner or model text, escaped and prefixed so it cannot pass for a
    line the program wrote."""
    return f"{label}: {scanner_text(_clip(_as_text(value), _FINDING_CHARS))}"


def _arm_label(kind: str, arm: str) -> str:
    return f"{kind} ({scanner_text(_clip(arm, _LABEL_CHARS))})"


def _bounded(lines: list[str]) -> list[str]:
    """`lines` cut at the render limit, with a line that says so."""
    total, kept = 0, []
    for line in lines:
        total += len(line) + 1
        if total > _RENDER_MAX_CHARS:
            return [*kept, "... output cut: too much scanner text"]
        kept.append(line)
    return kept


def _arm_lines(kind: str, arms: dict[str, dict[str, Any]], key: str) -> list[str]:
    """The entries of `key` of every arm as lines, no more than `_ENTRIES_SHOWN` of
    one arm's list, and nothing is rendered beyond that."""
    lines: list[str] = []
    for arm, data in arms.items():
        entries = data[key]
        label = _arm_label(kind, arm)
        lines += [_data_line(label, e) for e in entries[:_ENTRIES_SHOWN]]
        if len(entries) > _ENTRIES_SHOWN:
            lines.append(f"{label}: ... and {len(entries) - _ENTRIES_SHOWN} more")
    return lines


def _finding_lines(arms: dict[str, dict[str, Any]]) -> list[str]:
    lines = _arm_lines("finding", arms, "findings")
    for arm, data in arms.items():
        if data["incomplete_reason"]:
            label = _arm_label("incomplete reason", arm)
            lines.append(_data_line(label, data["incomplete_reason"]))
    if len(lines) > _FINDINGS_SHOWN:
        extra = len(lines) - _FINDINGS_SHOWN
        lines = lines[:_FINDINGS_SHOWN] + [f"... and {extra} more"]
    return _bounded(lines)


def _note_lines(arms: dict[str, dict[str, Any]]) -> list[str]:
    return _bounded(_arm_lines("note", arms, "notes"))


def repeat_argv(skill: Skill, opts: TargetOptions, record_id: str) -> list[str]:
    """The argument list that repeats the run with the shown result confirmed (R10j,
    R10k): options first, then `--from=<top folder>` when the name is shared (R3a),
    then `--` and the name, so a name such as `--help` still selects the skill.
    `update` has no confirm flag: its list is `confirm`, after which `update` goes
    on (R31)."""
    if opts.command == "update":
        argv = ["skillm", "confirm", "--yes"]
        if len(find_all_by_name(skill.name)) > 1:
            argv.append(f"--from={skill_repo_name(skill)}")
        return [*argv, "--", skill.name, record_id]
    argv = ["skillm", opts.command, *opts.repeat_flags]
    argv += [f"--confirm={record_id}", "--yes"]
    if len(find_all_by_name(skill.name)) > 1:
        argv.append(f"--from={skill_repo_name(skill)}")
    return [*argv, "--", skill.name]


_WINDOWS_SAFE = re.compile(r"[A-Za-z0-9._=/:\\-]+")


def render_command(argv: Sequence[str]) -> str | None:
    """`argv` as one line to paste into the owner's shell, or None when no safe line
    exists. POSIX shells get `shlex.quote`. On Windows the owner may paste into `cmd`,
    PowerShell or Git Bash, which expand different characters inside double quotes
    (`%`, `!`, `$`, a backtick), so a line is made only when every argument holds
    letters, digits and `._=/:\\-` alone, with no final backslash (it would escape the
    closing quote); each goes in double quotes."""
    if sys.platform != "win32":
        return " ".join(shlex.quote(a) for a in argv)
    if not all(_WINDOWS_SAFE.fullmatch(a) and not a.endswith("\\") for a in argv):
        return None
    return " ".join(f'"{a}"' for a in argv)


def repeat_command(skill: Skill, opts: TargetOptions, record_id: str) -> str | None:
    """The paste-ready command of `repeat_argv`, or None (see `render_command`). The
    program writes it on a line of its own; no scanner text goes into it."""
    return render_command(repeat_argv(skill, opts, record_id))


# The reuse preview of R46 (no scanner runs, nothing is written)


@dataclass(frozen=True)
class ScanPreview:
    skill: str
    clone: str  # "" when the skill is not in a clone
    source: str
    paid: bool
    detail: str

    @property
    def item(self) -> str:
        return f"{self.skill} (from {self.source}): {self.detail}"

    def dry_run_note(self) -> str:
        return f"would scan: {self.detail}"


def _stored_need(record: ModelScanRecord | None, fingerprint: str) -> tuple[bool, str]:
    """(paid scan needed, why) from the stored result alone: `skilljudge` is not asked
    before the owner's yes, so a stored non-pass counts as paid, because only a changed
    prompt or version decides, and a stored pass is reused whatever changed (R32c)."""
    if record is None or record.fingerprint != fingerprint:
        return True, "needs a paid model scan"
    if record.verdict == "pass":
        return False, "no paid scan: a stored pass covers these files"
    return True, (
        f"no paid scan if skilljudge is unchanged: a stored {record.verdict} covers "
        "these files"
    )


def scan_preview(skill: Skill, opts: TargetOptions) -> ScanPreview:
    """What installing a library skill would cost, from local files only (R46)."""
    clone = library_repo_name(skill) or ""
    if opts.force:
        return ScanPreview(skill.name, clone, clone, False, "no scan (--force)")
    paid, detail, source = True, "needs a paid model scan", clone
    try:
        with make_scanned_copy(skill.path) as copy:
            origin = library_repo_origin(skill)
            source = f"{clone}, {origin}" if origin else clone
            entry = load_lock().skills.get(lock_key(clone, skill.name))
            record = entry.model_scan if entry else None
            paid, detail = _stored_need(record, copy.fingerprint)
    except (CopyError, LockFileError, OSError):
        pass  # the gate names the cause when the owner says yes
    return ScanPreview(skill.name, clone, source, paid, detail)


def require_library_yes(
    action: str, skills: Sequence[Skill], opts: TargetOptions
) -> bool:
    """The R46 gate for the library skills of a command: True with `--yes`, False under
    `--dry-run`, else a `confirmation_required` refusal that lists the skills, their
    sources and which of them need a paid scan. No scanner runs and nothing is written
    before it."""
    ctx = run_context()
    if ctx.dry_run:
        return False
    if ctx.yes:
        return True
    previews = [scan_preview(s, opts) for s in skills]
    paid = sum(1 for p in previews if p.paid)
    note = (
        f"{paid} of {len(previews)} skill(s) need a paid model scan "
        "(OpenRouter, the owner's key)"
    )
    return require_yes(action, note, [p.item for p in previews])


# The gate


@dataclass
class ChangeSteps:
    """What the running dashboard change reports about its work (R24e, D109): each step
    goes to the page's progress poll and is kept for the result, so a step that ends
    between two polls is still shown."""

    progress: Progress
    texts: list[str] = field(default_factory=list)
    reused: bool = False  # a stored scan stood in for a model call

    def report(self, text: str, reused: bool = False) -> None:
        self.texts.append(text)
        self.reused = self.reused or reused
        self.progress.update(text)


_CHANGE_STEPS: ContextVar[ChangeSteps | None] = ContextVar(
    "skillm_change_steps", default=None
)
STEP_SCAN_REUSED = "stored scan reused, nothing sent, no cost"
SCAN_COST_TEXT = "about 0,22 cent"


def report_step(text: str, reused: bool = False) -> None:
    """Tell the dashboard change that runs on this thread what it is doing now; a
    command line run has none and this does nothing."""
    steps = _CHANGE_STEPS.get()
    if steps is not None:
        steps.report(text, reused)


def _scan_failed(skill: str, cause: object) -> CliError:
    return CliError(
        KIND_SCAN_FAILED,
        f"'{skill}': {scanner_text(str(cause))}. Nothing was stored; retry",
        retryable=True,
    )


class _ScanGate:
    """One library skill through the rule scan, the model scan and the owner's
    confirmation into its vetted copy."""

    def __init__(
        self, skill: Skill, clone: str, copy: ScannedCopy, opts: TargetOptions
    ) -> None:
        self.skill = skill
        self.clone = clone
        self.copy = copy
        self.opts = opts
        self.notes: list[str] = []
        self.repo_url = _repo_url(skill)
        self.hashes = SkillHash("", "", "")

    def run(self) -> GateOutcome:
        if self.opts.force:
            self.notes.append("--force: no scan was run")
            return self._publish()
        self.hashes = skill_hash(self.copy.path)
        refusal = self._rule_scan()
        if refusal:
            return GateOutcome(error=refusal)
        record, reused = self._model_scan()
        return self._decide(record, reused)

    def _stored(self) -> LockEntry:
        found = load_lock().skills.get(lock_key(self.clone, self.skill.name))
        return found or LockEntry()

    def _update(self, change: Callable[[LockEntry], None]) -> None:
        """Change this skill's lock entry in one short locked step (never a scan)."""
        with locked_lock() as lock:
            key = check_key_free(lock, self.clone, self.skill.name)
            entry = lock.skills.setdefault(key, LockEntry())
            if self.repo_url:
                entry.repo_url = self.repo_url
            change(entry)

    def _rule_scan(self) -> CliError | None:
        record = self._stored().rule_scan
        sha = self.hashes.skill_sha256
        if rule_scan_reusable(record, sha, RULE_SCANNER_VERSION, self.copy.fingerprint):
            assert record is not None
            passed, output = record.passed, record.output
            self.notes.append("rule-based scan: stored result reused")
        else:
            passed, output = run_rule_scanner(self.copy.path)
            self._update(lambda e: self._store_rule(e, passed, output))
            self.notes.append(f"rule-based scan: {'pass' if passed else 'refused'}")
        if passed:
            return None
        text_id = "rule-" + sha[:12]
        remember_scanned_text(text_id, self.copy.path)
        return CliError(
            KIND_SCAN_BLOCKED,
            f"'{self.skill.name}': the rule-based scanner refused it "
            "(medium severity or higher), skipped",
            hint="\n".join(
                f"rule scanner: {scanner_text(line)}"
                for line in _clip(output, _ERROR_OUTPUT_CHARS).split("\n")
            )
            if output
            else None,
            context={"scanner": "rule", "text_id": text_id},
        )

    def _store_rule(self, entry: LockEntry, passed: bool, output: str) -> None:
        entry.rule_scan = RuleScanRecord(
            self.hashes.skill_sha256,
            passed,
            RULE_SCANNER_VERSION,
            output,
            _now(),
            self.copy.commit,
            self.copy.fingerprint,
        )

    def _reusable(self, record: ModelScanRecord | None) -> bool:
        if record is None:
            return False
        h = self.hashes
        if not model_scan_reusable(
            record, h.skill_sha256, h.prompt_hash, h.version, self.copy.fingerprint
        ):
            return False
        # A copy that lost links never counts as a clean result, whatever is stored.
        return not (
            scan_forced_incomplete(self.copy) and record.verdict in ("pass", "warn")
        )

    def _model_scan(self) -> tuple[ModelScanRecord, bool]:
        stored = self._stored().model_scan
        if stored is not None and self._reusable(stored):
            report_step(STEP_SCAN_REUSED, reused=True)
            return stored, True
        h = self.hashes
        endpoint = EU_BASE_URL if self.opts.eu else GLOBAL_BASE_URL
        report_step(f"scanning with a model, {SCAN_COST_TEXT}, sent to {endpoint}")
        verdict, arms = run_model_scan(self.copy.path, self.opts.eu, h)
        verdict, arms = apply_link_rule(verdict, arms, self.copy)

        def store(entry: LockEntry) -> None:
            record_model_scan(
                entry,
                skill_sha256=h.skill_sha256,
                verdict=verdict,
                prompt_hash=h.prompt_hash,
                skilljudge_version=h.version,
                arms=arms,
                fingerprint=self.copy.fingerprint,
                commit=self.copy.commit,
            )

        try:
            self._update(store)
        except ValueError as exc:
            raise ScanToolError(f"the result cannot be stored: {exc}") from exc
        fresh = self._stored().model_scan
        if fresh is None:
            raise ScanToolError("the stored result vanished")
        return fresh, False

    def _decide(self, record: ModelScanRecord, reused: bool) -> GateOutcome:
        verdict = record.verdict
        named = self.opts.confirm_id  # before anything is published, a pass too
        # The snapshot the scanner read, for the owner of a result shown to decide on
        # (R24e): one that waits or is blocked, or another one than the confirmed id.
        if verdict != "pass" or named not in (None, result_id(record)):
            remember_scanned_text(result_id(record), self.copy.path)
        self.notes.append(
            f"model scan: {verdict}" + (" (stored result reused)" if reused else "")
        )
        if verdict == "block":
            return GateOutcome(error=self._blocked(record))
        if named is not None and named != result_id(record):
            return GateOutcome(error=self._other_result(record, named))
        if verdict == "pass":
            self.notes += _finding_lines(record.arms) + _note_lines(record.arms)
            return self._publish()
        if record.confirmed_at is None and self.opts.confirm and reused:
            self._confirm_reused(record)
            self.notes.append("confirmed the stored result (--confirm)")
            return self._publish()
        if model_scan_cleared(record):
            self.notes.append(f"confirmed by the owner at {record.confirmed_at}")
            self.notes += _finding_lines(record.arms)
            return self._publish()
        return GateOutcome(
            error=CliError(
                KIND_SCAN_FLAGGED,
                f"'{self.skill.name}': the model scan gave {verdict}; it waits for "
                "the owner's confirmation, skipped",
                hint=self._shown(record),
                action="user",
                context={"verdict": verdict, "result_id": result_id(record)},
            )
        )

    def _shown(self, record: ModelScanRecord) -> str:
        """What the owner is shown for a result that waits: its verdict, its id, its
        findings, and the command, which the program writes on a line of its own."""
        return "\n".join(
            [
                f"verdict: {record.verdict}",
                f"result id: {result_id(record)}",
                *_finding_lines(record.arms),
                *self._how_to_confirm(record),
                ASK_OWNER_LINE,
            ]
        )

    def _how_to_confirm(self, record: ModelScanRecord) -> list[str]:
        argv = repeat_argv(self.skill, self.opts, result_id(record))
        command = render_command(argv)
        if command is not None:
            return [
                "To let it in after reading the findings, the owner runs this command:",
                "  " + command,
            ]
        return [  # Windows, and an argument its shell cannot take safely
            "To let it in after reading the findings, the owner runs skillm with "
            "these arguments (no line that is safe to paste exists here):",
            "  " + json.dumps(argv, ensure_ascii=True),
        ]

    def _other_result(self, record: ModelScanRecord, named: str) -> CliError:
        """R10k: the stored result is not the one the owner confirmed; show it."""
        return CliError(
            KIND_CONFLICT,
            f"'{self.skill.name}': the stored result is not the one named {named} "
            f"(it is {result_id(record)}), so nothing was confirmed; decide again",
            hint=self._shown(record),
            action="user",
            context={"named": named, "result_id": result_id(record)},
        )

    def _blocked(self, record: ModelScanRecord) -> CliError:
        lines = ["verdict: block (an attack; confirming does not apply)"]
        return CliError(
            KIND_SCAN_BLOCKED,
            f"'{self.skill.name}': the model scan found an attack, skipped",
            hint="\n".join(lines + _finding_lines(record.arms)),
            context={"scanner": "model", "verdict": "block"},
        )

    def _confirm_reused(self, record: ModelScanRecord) -> None:
        """R10k: store the confirmation of the very result this run reused."""
        stamp = _now()
        seen = (record.skill_sha256, record.time, record.fingerprint)

        def change(entry: LockEntry) -> None:
            now = entry.model_scan
            if now is None or (now.skill_sha256, now.time, now.fingerprint) != seen:
                raise ValueError("the stored result changed meanwhile; run it again")
            confirm_model_scan(entry, stamp)

        self._update(change)
        problem = _log_change(
            "confirm",
            self.skill.name,
            get_paths().skillm,
            f"{record.verdict} {seen[0]}",
        )
        if problem:
            self.notes.append(problem)

    def _publish(self) -> GateOutcome:
        """R35: the scanned copy becomes the vetted copy, recorded in the lock file in
        one locked step; the install folders then link to it (R7)."""
        sha = self.hashes.skill_sha256 or None
        name = self.skill.name
        with locked_lock() as lock:
            key = check_key_free(lock, self.clone, name)
            vetted = make_vetted_copy(self.copy, self.clone, name)
            entry = lock.skills.setdefault(key, LockEntry())
            if self.repo_url:
                entry.repo_url = self.repo_url
            record_vetted(entry, vetted, self.copy.commit, sha)
        problem = _log_change("vetted_publish", name, vetted.path.parent, vetted.path)
        self.notes += [
            f"left out of the vetted copy (a link): {p}" for p in vetted.left_out
        ]
        if problem:
            self.notes.append(problem)
        return GateOutcome(target=vetted.path, notes=tuple(self.notes))


def scan_gate(
    skill: Skill, opts: TargetOptions, commit: str | None = None
) -> GateOutcome:
    """Take one library skill through the scans into its vetted copy (R10 to R10k, R34,
    R35) and say what its install folders link to. The scanned copy comes from `commit`
    of the clone when it is given (a reinstall, R44a), else from the checked-out one.

    Needs the owner's yes (R46) and refuses without it: no scanner runs and nothing
    is written under `--dry-run` or without `--yes`, whatever the caller did before.
    Every failure comes back as `GateOutcome.error`; a failed call stores nothing.
    """
    ctx = run_context()
    if ctx.dry_run or not ctx.yes:
        return GateOutcome(
            error=CliError(
                KIND_CONFIRMATION_REQUIRED,
                f"'{skill.name}': scanning and installing a library skill needs the "
                "owner's yes",
                hint=ASK_OWNER_LINE,
                action="user",
            )
        )
    clone = library_repo_name(skill)
    if clone is None:
        return GateOutcome(
            error=CliError(
                KIND_OPERATION_FAILED, f"'{skill.name}' is not in the library"
            )
        )
    try:
        lock_key(clone, skill.name)
        copy = make_scanned_copy(skill.path, commit=commit)
    except CopyError as exc:
        return GateOutcome(
            error=CliError(KIND_OPERATION_FAILED, f"'{skill.name}': {exc}")
        )
    try:
        with copy:
            return _ScanGate(skill, clone, copy, opts).run()
    except (ScanToolError, SkillHashError, RecursionError) as exc:
        return GateOutcome(error=_scan_failed(skill.name, exc))
    except (CopyError, LockFileError, OSError, ValueError) as exc:
        return GateOutcome(
            error=CliError(KIND_OPERATION_FAILED, f"'{skill.name}': {exc}")
        )


# confirm (R10j, R46)


def add_confirm_option(p: argparse.ArgumentParser) -> None:
    """`--confirm[=ID]` for a command that installs library skills (R10k, D106)."""
    p.add_argument(
        "--confirm",
        action="store_true",
        help="confirm a stored warn or incomplete result this run reuses, then go on; "
        "write --confirm=ID to confirm only the result with that id",
    )
    # `--confirm=ID` is read as this option (see `_confirm_ids_apart`): a switch that
    # took an optional value would swallow the skill name that follows it.
    p.add_argument(
        "--confirm-result",
        dest="confirm_id",
        type=_result_id_arg,
        help=argparse.SUPPRESS,
    )


def _confirm_ids_apart(argv: Sequence[str]) -> list[str]:
    """`--confirm=ID` as the option that takes the id; nothing after `--` is touched."""
    out: list[str] = []
    for i, arg in enumerate(argv):
        if arg == "--":
            return [*out, *argv[i:]]
        out.append(
            "--confirm-result=" + arg.removeprefix("--confirm=")
            if arg.startswith("--confirm=")
            else arg
        )
    return out


def _result_id_arg(text: str) -> str:
    """A result id as typed: 12 lowercase hex digits."""
    if not re.fullmatch(r"[0-9a-f]{12}", text):
        raise argparse.ArgumentTypeError(
            f"{text!r} is not a result id (12 lowercase hex digits); "
            "write it as --confirm=ID"
        )
    return text


def _confirm_problem(skill: Skill, record: ModelScanRecord | None) -> CliError | None:
    """Why the skill's last stored result cannot be confirmed, or None."""
    name = skill.name
    if record is None:
        return CliError(
            KIND_PRECONDITION_FAILED,
            f"'{name}' has no stored scan result to confirm",
            hint="It was never scanned: installing or shelving it scans it first, "
            "and that needs the owner's yes",
        )
    if record.verdict == "pass":
        return CliError(
            KIND_PRECONDITION_FAILED,
            f"'{name}': its stored result is a pass, so there is nothing to confirm",
        )
    if record.verdict == "block":
        return CliError(
            KIND_PRECONDITION_FAILED,
            f"'{name}': its stored result is a block, and a block cannot be confirmed",
        )
    return None


def cmd_confirm(args: argparse.Namespace) -> int:
    """Store the owner's confirmation of a library skill's last stored `warn` or
    confirmable `incomplete` result (R10j); it needs `--yes` (R46)."""
    skill = resolve_skill(args.skill, args.from_repo)
    if isinstance(skill, CliError):
        return fail(skill)
    clone = library_repo_name(skill) if skill.source == "library" else None
    if clone is None:
        return fail(
            CliError(
                KIND_PRECONDITION_FAILED,
                f"'{skill.name}' is not a library skill: only a third-party skill "
                "has a scan result to confirm",
            )
        )
    try:
        key = lock_key(clone, skill.name)
        entry = load_lock().skills.get(key)
    except (CopyError, LockFileError) as exc:
        return fail(CliError(KIND_OPERATION_FAILED, f"'{skill.name}': {exc}"))
    record = entry.model_scan if entry else None
    problem = _confirm_problem(skill, record)
    if problem:
        return fail(problem)
    assert record is not None
    if args.id is not None and args.id != result_id(record):
        return fail(_other_stored_result(skill, record, args.id))
    if record.confirmed_at:
        return _confirm_report(skill, record, changed=False)
    item = f"{skill.name} (from {clone}): confirm the stored {record.verdict} result"
    if not require_yes(
        "confirm", "no paid scan; it stores the owner's confirmation", [item]
    ):
        return _confirm_report(skill, record, changed=False)
    return _confirm_store(skill, clone, record)


def _other_stored_result(skill: Skill, record: ModelScanRecord, named: str) -> CliError:
    """The owner named a result that is not the stored one: show the stored one."""
    return CliError(
        KIND_CONFLICT,
        f"'{skill.name}': the stored result is not the one named {named} (it is "
        f"{result_id(record)}), so nothing was confirmed; decide again",
        hint="\n".join(
            [
                f"verdict: {record.verdict}",
                f"result id: {result_id(record)}",
                *_finding_lines(record.arms),
            ]
        ),
        action="user",
        context={"named": named, "result_id": result_id(record)},
    )


def store_confirmation(
    skill: Skill, clone: str, seen: ModelScanRecord
) -> ModelScanRecord | CliError:
    """Store the owner's confirmation of the result `seen` and log it (R10j, R26a);
    the error when the stored result changed meanwhile or the lock cannot be written.
    `confirm` and the dashboard's confirm control share it."""
    stamp = _now()
    try:
        with locked_lock() as lock:
            entry = lock.skills.get(check_key_free(lock, clone, skill.name))
            now = entry.model_scan if entry else None
            if now is None or (now.skill_sha256, now.time) != (
                seen.skill_sha256,
                seen.time,
            ):
                raise ValueError("the stored result changed meanwhile; run it again")
            confirm_model_scan(entry, stamp)  # type: ignore[arg-type]
            record = now
    except (CopyError, LockFileError, ValueError, OSError) as exc:
        return CliError(KIND_OPERATION_FAILED, f"'{skill.name}': {exc}")
    problem = _log_change(
        "confirm",
        skill.name,
        get_paths().skillm,
        f"{record.verdict} {record.skill_sha256}",
    )
    if problem:
        log.warning(problem)
    return record


def _confirm_store(skill: Skill, clone: str, seen: ModelScanRecord) -> int:
    record = store_confirmation(skill, clone, seen)
    if isinstance(record, CliError):
        return fail(record)
    return _confirm_report(skill, record, changed=True)


def _confirm_report(skill: Skill, record: ModelScanRecord, *, changed: bool) -> int:
    dry_run = run_context().dry_run
    if record.confirmed_at:
        text = f"{skill.name}: the {record.verdict} result is confirmed ({record.confirmed_at})"
    else:
        text = f"{skill.name}: would confirm the stored {record.verdict} result"
    emit_result(
        {
            "skill": skill.name,
            "verdict": record.verdict,
            "confirmed_at": record.confirmed_at,
            "changed": changed,
            "dry_run": dry_run,
        },
        text,
    )
    return EXIT_OK


# R9a: dropping the vetted copy of a skill nothing links to any more


def _vetted_link_folders() -> tuple[list[Path], list[str]]:
    """Every folder a link to a vetted copy can sit in, and the problems met finding
    them: the folders `remove` checks (the global install folders, the shelf link
    folder, the current project's, and every install folder the action log names,
    other projects included), and the folders of the extra harnesses `--agent`
    writes (R6a)."""
    folders, problems = _install_folders_to_check()
    extra = extra_agent_names()
    more = [d for a in extra if (d := _agent_global_dir(a)) is not None]
    root = find_project_root()
    if root is not None:
        more += [root / AGENT_CONFIGS[a] for a in extra]
    unique = dict.fromkeys([*folders, *(Path(os.path.normpath(f)) for f in more)])
    return list(unique), problems


def _links_into(folder: Path, vetted: Path) -> bool:
    """True when an entry of `folder` is a link that leads to the vetted copy. A
    folder that does not exist holds none; one that cannot be read raises OSError, so
    the caller keeps the copy."""
    wanted = os.path.realpath(vetted)
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                try:
                    info = os.lstat(entry.path)  # an error here is not "no link"
                except FileNotFoundError:
                    continue  # gone since the listing
                is_link = stat.S_ISLNK(info.st_mode) or os.path.isjunction(entry.path)
                if is_link and os.path.realpath(entry.path) == wanted:
                    return True
    except (FileNotFoundError, NotADirectoryError):
        pass
    return False


def _unchecked_or_linked(vetted: Path) -> tuple[bool, str | None]:
    """(a link to the vetted copy was found, why the check could not be completed).
    The copy may be dropped only when both are false and None (R9a)."""
    folders, problems = _vetted_link_folders()
    if problems:
        return False, problems[0].strip()
    for folder in folders:
        try:
            if _links_into(folder, vetted):
                return True, None
        except OSError as exc:
            return False, f"{home_short(folder)} cannot be read: {exc.strerror or exc}"
    return False, None


def _release_one(key: str) -> list[str]:
    clone, _, skill = key.partition("/")
    vetted = vetted_path(clone, skill)
    linked, unchecked = _unchecked_or_linked(vetted)
    if linked:
        return []
    if unchecked:
        return [f"warning: the vetted copy of {skill} ({clone}) stays: {unchecked}"]
    try:
        with locked_lock() as lock:
            entry = lock.skills.get(key)
            if entry is None or entry.vetted is None:
                return []
            clear_vetted(entry)  # first: a crash then leaves an orphan, not a bad entry
            drop_vetted_copy(clone, skill)
    except (CopyError, LockFileError, OSError) as exc:
        return [f"warning: cannot drop the vetted copy of {skill} ({clone}): {exc}"]
    notes = [f"dropped the vetted copy of {skill} ({clone}): nothing links to it"]
    problem = _log_change("vetted_drop", skill, vetted.parent, vetted)
    return notes + ([problem] if problem else [])


def release_vetted_copies(name: str) -> list[str]:
    """R9a: drop the vetted copy of every library skill called `name` that no global
    install folder, project install folder or shelf links to, and clear its vetted
    record; the scan results stay. Returns the lines to show the owner. `uninstall`
    and `unshelve` call it after they removed their links."""
    try:
        keys = [
            key
            for key, entry in load_lock().skills.items()
            if entry.vetted is not None and key.partition("/")[2] == name
        ]
    except LockFileError as exc:
        return [
            f"warning: no vetted copy was dropped, the lock file is unusable: {exc}"
        ]
    return [line for key in keys for line in _release_one(key)]


# --- Shelves ---
# The shelf state file, the generator of both shelf forms, and `shelve` /
# `unshelve` (R11 to R18, R37 to R40). The commands are thin: `shelve_skill`,
# `unshelve_skill` and `take_off_shelf` take no argparse namespace, so `apply` and
# the dashboard can call them. An interrupted call is finished by running it again
# (R18): the order of the writes below is what makes that true.

SHELF_STATE_VERSION = 1
SHELF_DESCRIPTION_LIMIT = 1024  # R14
SHELF_FORM_SHARED = "shared"  # R39: Codex and Antigravity read it
SHELF_FORM_CLAUDE = "claude"  # R40: Claude Code reads it
_TOPIC_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
# A name that goes into a shelf description is held to the Agent Skills name
# alphabet, so a third-party skill's name cannot carry text into a shelf.
_SHELF_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_PATHS_NOTE = "The skill's relative paths resolve from its folder."
_SHELF_TMP_NAME = ".SKILL.md.skillm-tmp"


@dataclass(frozen=True)
class ShelfEntry:
    """One shelved skill: its name, its folder (what the shelf link points to)."""

    name: str
    folder: str  # absolute path of the skill folder or its vetted copy
    topic: str
    hint: str | None = None


@dataclass
class ShelfState:
    """The state file: entries by skill name, and a lead sentence per topic."""

    entries: dict[str, ShelfEntry] = field(default_factory=dict)
    leads: dict[str, str] = field(default_factory=dict)

    def topics(self) -> list[str]:
        return sorted({e.topic for e in self.entries.values()})

    def topic_entries(self, topic: str) -> list[ShelfEntry]:
        return sorted(
            (e for e in self.entries.values() if e.topic == topic),
            key=lambda e: e.name,
        )

    def lead(self, topic: str) -> str:
        """The topic's lead sentence (R38), the default when none was set."""
        return self.leads.get(topic) or f"{topic} skills, by name."

    def copy(self) -> "ShelfState":
        return ShelfState(dict(self.entries), dict(self.leads))

    def document(self) -> dict[str, object]:
        topics = self.topics()
        entries: dict[str, object] = {}
        for name in sorted(self.entries):
            e = self.entries[name]
            item: dict[str, object] = {"folder": e.folder, "topic": e.topic}
            if e.hint:
                item["hint"] = e.hint
            entries[name] = item
        return {
            "version": SHELF_STATE_VERSION,
            "topics": {t: {"lead": self.leads[t]} for t in topics if t in self.leads},
            "entries": entries,
        }


def _single_line(text: str) -> str:
    return " ".join(text.split())


# Claude Code expands `$ARGUMENTS`, `$0` and `` !`command` `` in a skill body, so the
# owner's hint and lead text must not carry either character into a shelf.
_SHELF_ACTIVE_CHARS = re.compile(r"[`$]")


def _text_problem(text: object) -> bool:
    """True unless `text` is a non-empty single line without control characters or
    a character a harness expands (`_SHELF_ACTIVE_CHARS`)."""
    return (
        not isinstance(text, str)
        or not text
        or text != _single_line(text)
        or bool(_CONTROL_CHARS.search(text))
        or bool(_SHELF_ACTIVE_CHARS.search(text))
    )


def _parse_entry(name: object, raw: object) -> ShelfEntry | str:
    """One entry of the state file, or why it is bad."""
    if not isinstance(name, str) or not _SHELF_SKILL_NAME_RE.match(name):
        return f"has an entry with the bad name {name!r}"
    if not isinstance(raw, dict):
        return f"has the entry '{name}' that is not an object"
    folder, topic, hint = raw.get("folder"), raw.get("topic"), raw.get("hint")
    if not isinstance(folder, str) or not os.path.isabs(folder):
        return f"has the entry '{name}' without an absolute folder"
    if not isinstance(topic, str) or not _TOPIC_RE.match(topic):
        return f"has the entry '{name}' without a valid topic"
    if hint is not None and _text_problem(hint):
        return f"has the entry '{name}' with a bad hint"
    return ShelfEntry(name, folder, topic, hint)


def parse_shelf_state(data: object) -> ShelfState | str:
    """The state from parsed JSON, or why it is bad (R17)."""
    if not isinstance(data, dict):
        return "is not a JSON object"
    if data.get("version", SHELF_STATE_VERSION) != SHELF_STATE_VERSION:
        return f"has the unknown version {data.get('version')!r}"
    raw_entries, raw_topics = data.get("entries", {}), data.get("topics", {})
    if not isinstance(raw_entries, dict) or not isinstance(raw_topics, dict):
        return "has entries or topics that are not objects"
    state = ShelfState()
    for name, raw in raw_entries.items():
        entry = _parse_entry(name, raw)
        if isinstance(entry, str):
            return entry
        state.entries[entry.name] = entry
    for topic, raw in raw_topics.items():
        problem = _parse_lead(state, topic, raw)
        if problem:
            return problem
    return state


def _parse_lead(state: ShelfState, topic: object, raw: object) -> str | None:
    """Read one topic's lead into `state`; why it is bad, or None."""
    lead = raw.get("lead") if isinstance(raw, dict) else None
    if not isinstance(topic, str) or not _TOPIC_RE.match(topic):
        return f"has the bad topic {topic!r}"
    if _text_problem(lead):
        return f"has the topic '{topic}' without a valid lead"
    state.leads[topic] = str(lead)
    return None


def _state_error(path: Path, why: str) -> CliError:
    return CliError(
        KIND_PRECONDITION_FAILED,
        f"the shelf state {home_short(path)} {why}; nothing was changed",
        hint="Fix or move the file by hand: skillm never resets it",
    )


def load_shelf_state() -> ShelfState | CliError:
    """Read the state file: empty without a file; a corrupt file is an error and is
    never reset (R17)."""
    path = get_paths().shelf_state
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ShelfState()
    except (OSError, ValueError) as err:
        return _state_error(
            path,
            f"cannot be read ({getattr(err, 'strerror', None) or 'not valid JSON'})",
        )
    parsed = parse_shelf_state(data)
    return _state_error(path, parsed) if isinstance(parsed, str) else parsed


def _atomic_write(path: Path, text: str, mode: int) -> None:
    """Write `text` to a temp file next to `path`, fsync it, then replace `path`
    (R18): a reader sees the old file or the new one, never a part of either."""
    tmp = path.with_name(f".{path.name}.skillm-tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(tmp, flags, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def save_shelf_state(state: ShelfState) -> None:
    path = get_paths().shelf_state
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(state.document(), indent=2, ensure_ascii=False) + "\n"
    _atomic_write(path, text, 0o600)


# The generator.


def _shelf_link_dir() -> str:
    """The absolute shelf link folder every shelf states its paths from (R15)."""
    return os.path.abspath(get_paths().shelf_links)


def _entry_label(entry: ShelfEntry) -> str:
    return f"{entry.name} ({entry.hint})" if entry.hint else entry.name


def shelf_description(form: str, lead: str, entries: Sequence[ShelfEntry]) -> str:
    """The description of one shelf form (R39, R40); entries sorted by name (R13)."""
    listed = ", ".join(_entry_label(e) for e in entries)
    if form == SHELF_FORM_CLAUDE:
        how = "To use one, invoke this skill with the skill's name as its argument."
    else:
        how = (
            f"If a task fits one, read {_shelf_link_dir()}/[name]/SKILL.md directly "
            "and follow it; you need not open this skill first."
        )
    return f"{lead} {how} Skills: {listed}."


def shelf_body(form: str, entries: Sequence[ShelfEntry]) -> str:
    links = _shelf_link_dir()
    listing = "\n".join(f"- {_entry_label(e)}" for e in entries)
    if form == SHELF_FORM_CLAUDE:
        return (
            f"Read `{links}/$0/SKILL.md` now and follow it.\n\n{_PATHS_NOTE}\n\n"
            f"Skills, for a call without a name:\n\n{listing}\n"
        )
    return (
        f"If a task fits one of the skills below, read `{links}/[name]/SKILL.md` "
        f"directly and follow it; you need not open this skill first.\n\n"
        f"{_PATHS_NOTE}\n\nSkills:\n\n{listing}\n"
    )


def render_shelf(
    form: str, topic: str, lead: str, entries: Sequence[ShelfEntry]
) -> tuple[str, str]:
    """(description, whole SKILL.md text) of one shelf; the same entries give the
    same bytes (R13)."""
    description = shelf_description(form, lead, entries)
    quoted = "'" + description.replace("'", "''") + "'"  # YAML single-quoted
    head = f"---\nname: {SHELF_PREFIX}{topic}\ndescription: {quoted}\n---\n\n"
    return description, head + shelf_body(form, entries)


def live_entries(state: ShelfState, topic: str) -> list[ShelfEntry]:
    """The topic's entries whose folder still exists; a missing one stays out of
    the shelf (R16)."""
    return [e for e in state.topic_entries(topic) if os.path.isdir(e.folder)]


def _shelf_install_folders() -> list[tuple[str, Path]]:
    """(form, folder) a shelf is written to: the Claude Code folder when its parent
    exists, the shared folder always (R11)."""
    paths = get_paths()
    found = [(SHELF_FORM_SHARED, paths.shared_skills)]
    if paths.claude_config.is_dir():
        found.insert(0, (SHELF_FORM_CLAUDE, paths.claude_skills))
    return found


def check_shelf_sizes(state: ShelfState, topics: Iterable[str]) -> CliError | None:
    """R14: the error when a description of one of `topics` would pass the limit."""
    for topic in sorted(set(topics)):
        live = live_entries(state, topic)
        for form in (SHELF_FORM_SHARED, SHELF_FORM_CLAUDE):
            length = (
                len(shelf_description(form, state.lead(topic), live)) if live else 0
            )
            if length > SHELF_DESCRIPTION_LIMIT:
                return CliError(
                    KIND_PRECONDITION_FAILED,
                    f"the shelf '{topic}' would have a description of {length} "
                    f"characters, over the {SHELF_DESCRIPTION_LIMIT} limit; "
                    "nothing was changed",
                    hint="Put the skill on another topic, or shorten the hints",
                )
    return None


@dataclass(frozen=True)
class ShelfFile:
    """One generated shelf skill file."""

    topic: str
    form: str
    path: Path
    length: int  # characters of its description
    status: str  # written | removed

    def as_dict(self) -> dict[str, object]:
        return {
            "topic": self.topic,
            "form": self.form,
            "path": str(self.path),
            "description_length": self.length,
            "status": self.status,
        }


def _write_shelf_skill(folder: Path, text: str) -> None:
    if folder.is_symlink():
        raise OSError(f"{home_short(folder)} is a link, not writing through it")
    folder.mkdir(parents=True, exist_ok=True)
    _atomic_write(folder / "SKILL.md", text, 0o644)


def _remove_shelf_skill(folder: Path) -> bool:
    """Remove a generated shelf skill; True when one was there."""
    if folder.is_symlink() or not folder.is_dir():
        return False
    for name in ("SKILL.md", _SHELF_TMP_NAME):
        (folder / name).unlink(missing_ok=True)
    try:
        folder.rmdir()
    except OSError:
        log.warning(f"{home_short(folder)} holds other files, left in place")
    return True


def write_shelves(state: ShelfState, retired: Iterable[str] = ()) -> list[ShelfFile]:
    """Generate every shelf from `state` alone (R17); remove the shelf of each topic
    in `retired` or without a live entry (R12, R16). Each file is replaced
    atomically (R18). Raises OSError."""
    done: list[ShelfFile] = []
    written: set[str] = set()
    for topic in state.topics():
        live = live_entries(state, topic)
        for form, folder in _shelf_install_folders() if live else []:
            description, text = render_shelf(form, topic, state.lead(topic), live)
            target = folder / f"{SHELF_PREFIX}{topic}"
            _write_shelf_skill(target, text)
            done.append(
                ShelfFile(topic, form, target / "SKILL.md", len(description), "written")
            )
            written.add(topic)
    paths = get_paths()
    for topic in sorted((set(retired) | set(state.topics())) - written):
        for form, folder in (
            (SHELF_FORM_CLAUDE, paths.claude_skills),
            (SHELF_FORM_SHARED, paths.shared_skills),
        ):
            target = folder / f"{SHELF_PREFIX}{topic}"
            if _remove_shelf_skill(target):
                done.append(ShelfFile(topic, form, target / "SKILL.md", 0, "removed"))
    return done


# Commands.


@dataclass(frozen=True)
class ShelveRequest:
    name: str
    topic: str
    from_repo: str | None = None
    hint: str | None = None
    about: str | None = None
    force: bool = False
    confirm: bool = False  # --confirm[=ID], for a library skill (R10k)
    confirm_id: str | None = None
    eu: bool = False  # --eu: the model scan goes to the EU endpoint (R10e)
    repeat_flags: tuple[str, ...] = ()  # the flags a printed confirm command carries

    def target_options(self) -> TargetOptions:
        return TargetOptions(
            force=self.force,
            confirm=self.confirm,
            confirm_id=self.confirm_id,
            eu=self.eu,
            command="shelve",
            repeat_flags=self.repeat_flags,
        )


@dataclass
class ShelfChange:
    """What a `shelve` or `unshelve` did, or would do."""

    skill: str
    topic: str
    folder: str
    action: str  # shelved | moved | updated | already_shelved | unshelved
    previous_topic: str | None = None
    shelf_link: LinkResult | None = None
    uninstalled: list[LinkResult] = field(default_factory=list)
    shelves: list[ShelfFile] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # scan results, a dropped copy

    def as_dict(self, dry_run: bool) -> dict[str, object]:
        data: dict[str, object] = {
            "dry_run": dry_run,
            "skill": self.skill,
            "action": self.action,
            "topic": self.topic,
            "folder": self.folder,
            "uninstalled": [link.as_dict() for link in self.uninstalled],
            "shelves": [f.as_dict() for f in self.shelves],
        }
        if self.previous_topic:
            data["previous_topic"] = self.previous_topic
        if self.notes:
            data["notes"] = list(self.notes)
        if self.shelf_link:
            data["shelf_link"] = self.shelf_link.as_dict()
        return data

    def text(self, dry_run: bool) -> str:
        shelf = f"{SHELF_PREFIX}{self.topic}"
        words = {
            "shelved": ("Shelved", "Would shelve", f"on {shelf}"),
            "moved": (
                "Moved",
                "Would move",
                f"to {shelf} from {SHELF_PREFIX}{self.previous_topic}",
            ),
            "updated": ("Updated", "Would update", f"on {shelf}"),
            "already_shelved": ("Already shelved", "Already shelved", f"on {shelf}"),
            "unshelved": ("Unshelved", "Would unshelve", f"from {shelf}"),
        }
        done, would, where = words[self.action]
        lines = [f"{would if dry_run else done} '{self.skill}' {where}"]
        probe = SkillResult(self.skill, links=self.uninstalled)
        lines += _link_lines(probe)
        lines += [
            f"{home_short(f.path)}: {f.status}, {f.length} of {SHELF_DESCRIPTION_LIMIT} characters"
            for f in self.shelves
        ]
        lines += [f"{self.skill}: {note}" for note in self.notes]
        return "\n".join(lines)


def _interrupted(command: str, name: str, err: OSError) -> CliError:
    return CliError(
        KIND_OPERATION_FAILED,
        f"{command} of '{name}' stopped: {err.strerror or err}",
        hint="Run the same command again: it finishes the change",
        retryable=True,
    )


def _codex_system_skill_names() -> set[str]:
    """Folder and skill names in `skills/.system` of the Codex home (R37)."""
    system = get_paths().codex_home / "skills" / ".system"
    names: set[str] = set()
    try:
        entries = sorted(system.iterdir())
    except OSError:
        return names
    for entry in entries:
        if entry.is_dir():
            names.add(entry.name)
            skill = find_skill(entry)
            if skill:
                names.add(skill.name)
    return names


def check_topic_name(topic: str, state: ShelfState) -> CliError | None:
    """R37: the shelf name `shelf-<topic>` of a new topic must not be another
    skill's name, a Codex system skill's name, or a folder in an install folder."""
    if topic in state.topics():
        return None
    shelf = f"{SHELF_PREFIX}{topic}"
    paths = get_paths()
    clash = None
    if find_all_by_name(shelf):
        clash = "a skill has that name"
    elif shelf in _codex_system_skill_names():
        clash = "a Codex system skill has that name"
    elif any(
        os.path.lexists(f / shelf) for f in (paths.claude_skills, paths.shared_skills)
    ):
        clash = "an install folder already holds something of that name"
    if clash is None:
        return None
    return CliError(
        KIND_CONFLICT,
        f"the topic '{topic}' is refused: its shelf would be named '{shelf}' and {clash}",
        hint="Pick another topic",
    )


def _check_request(req: ShelveRequest) -> CliError | None:
    if not _TOPIC_RE.match(req.topic):
        return CliError(
            KIND_INVALID_INPUT,
            f"'{req.topic}' is not a topic: use lowercase letters, digits and hyphens",
            hint="For example `web` or `writing`; no leading, trailing or double hyphen",
        )
    for label, text in (("--hint", req.hint), ("--about", req.about)):
        if text and _CONTROL_CHARS.search(_single_line(text)):
            return CliError(KIND_INVALID_INPUT, f"{label} holds a control character")
        active = _SHELF_ACTIVE_CHARS.search(text or "")
        if active:
            return CliError(
                KIND_INVALID_INPUT,
                f"{label} holds the character '{active.group()}', which Claude Code "
                "expands in a skill body",
                hint="Leave out backticks and dollar signs",
            )
    return None


def _same_folder(first: str | Path, second: str | Path) -> bool:
    return os.path.realpath(first) == os.path.realpath(second)


def _with_entry(
    state: ShelfState, name: str, folder: str, req: ShelveRequest
) -> ShelfState:
    """The state after the request; an empty `--hint` or `--about` clears the value,
    none keeps the old one."""
    new = state.copy()
    old = state.entries.get(name)
    hint = old.hint if old else None
    if req.hint is not None:
        hint = _single_line(req.hint) or None
    new.entries[name] = ShelfEntry(name, folder, req.topic, hint)
    if req.about is not None:
        lead = _single_line(req.about)
        if lead:
            new.leads[req.topic] = lead
        else:
            new.leads.pop(req.topic, None)
    for topic in list(new.leads):
        if topic not in new.topics():
            del new.leads[topic]
    return new


def _folder_clash(
    existing: ShelfEntry | None, name: str, target: Path
) -> CliError | None:
    """R11b: one name never has two folders; an entry in a library clone and the
    vetted copy of the same skill from that clone count as one."""
    if existing is None or _same_folder(existing.folder, target):
        return None
    clone = _clone_of(_real(existing.folder))
    if clone is not None and _same_folder(
        str(get_paths().vetted / clone / name), target
    ):
        return None
    return CliError(
        KIND_CONFLICT,
        f"'{name}' is already on the shelf '{existing.topic}' from "
        f"{existing.folder}, and this one is {target}",
        hint=f"Run `skillm unshelve {name}` first to shelve the other one",
    )


def _global_install_folders(name: str) -> list[Path] | CliError:
    """The global install folders holding `name` as a link, wherever it leads, to be
    uninstalled as `uninstall` would (R11c, R9; R8 replaces such a link too); an
    error for a real folder or file, which `uninstall` leaves in place."""
    scope = resolve_scope(project=False, for_install=False)
    if isinstance(scope, CliError):
        return scope
    found: list[Path] = []
    for folder in scope.folders:
        link = folder / name
        if not os.path.lexists(link):
            continue
        if _is_link(link):
            found.append(folder)
            continue
        return CliError(
            KIND_CONFLICT,
            f"{home_short(link)} is not a link, so '{name}' is installed from "
            "elsewhere and cannot be shelved",
            hint=f"Run `skillm uninstall {name}` or move it away, then shelve",
        )
    return found


def _shelf_link_collision(name: str) -> CliError | None:
    """A real file or folder called `name` in the shelf link folder: found before any
    scan, since the link could not be made after it."""
    link = get_paths().shelf_links / name
    if os.path.lexists(link) and not _is_link(link):
        return CliError(
            KIND_CONFLICT,
            f"{home_short(link)} is not a link, so '{name}' cannot be shelved",
            hint="Move it away, then shelve",
        )
    return None


def _shelve_failure(change: ShelfChange) -> CliError | None:
    links = ([change.shelf_link] if change.shelf_link else []) + change.uninstalled
    for link in links:
        kind = _LINK_FAILURE_KINDS.get(link.status)
        if kind:
            return CliError(kind, link.message)
    if change.shelf_link and change.shelf_link.status == LINK_NOT_A_LINK:
        return CliError(KIND_CONFLICT, change.shelf_link.message)
    return None


def _apply_shelve(
    change: ShelfChange,
    target: Path,
    new_state: ShelfState,
    changed: bool,
    installed: list[Path],
) -> CliError | None:
    """The writes, in the order that keeps an interrupted run repeatable: the link,
    the shelf a move leaves (while the state still names its topic), the state, the
    shelves, then the old install links (R18, R11c, R11e)."""
    paths, name = get_paths(), change.skill
    try:
        [change.shelf_link] = install_into_folders(
            name, target, [paths.shelf_links], action="shelve"
        )
        problem = _shelve_failure(change)
        if problem:
            return problem
        left = _settle_left_shelf(new_state, change.previous_topic)
        if changed:
            save_shelf_state(new_state)
        change.shelves = left + write_shelves(new_state)
        change.uninstalled = uninstall_from_folders(name, installed)
        logged = _log_shelf_change(change, target)
        if logged:
            return CliError(KIND_OPERATION_FAILED, logged)
    except OSError as err:
        return _interrupted("shelve", name, err)
    return _shelve_failure(change)


def _settle_left_shelf(state: ShelfState, topic: str | None) -> list[ShelfFile]:
    """Regenerate, or remove when empty, the shelf of the topic a move leaves, from
    the new `state`; the removals, since the full regeneration no longer sees them."""
    if topic is None:
        return []
    rest = {n: e for n, e in state.entries.items() if e.topic == topic}
    done = write_shelves(ShelfState(rest, dict(state.leads)), {topic})
    return [f for f in done if f.status == "removed"]


def _log_shelf_change(change: ShelfChange, target: Path) -> str | None:
    """R26a beyond the link: a move, and a new hint or lead, each get one line."""
    links = get_paths().shelf_links
    if change.action == "moved":
        moved = f"{change.previous_topic} -> {change.topic}"
        return _log_change("move", change.skill, links, moved)
    if change.action == "updated":
        return _log_change("shelve", change.skill, links, target)
    return None


def _checked_request(req: ShelveRequest) -> tuple[ShelfState, Skill] | CliError:
    """The state and the skill of a request that passed every check that needs no
    scan: syntax, the state file, the skill, the topic name, the size (R14, R37)."""
    problem = _check_request(req)
    if problem:
        return problem
    state = load_shelf_state()
    if isinstance(state, CliError):
        return state
    skill = resolve_skill(req.name, req.from_repo)
    if isinstance(skill, CliError):
        return skill
    if not _SHELF_SKILL_NAME_RE.match(skill.name):
        return CliError(
            KIND_INVALID_INPUT,
            f"'{skill.name}' cannot be shelved: a shelved name uses letters, "
            "digits, dot, underscore and hyphen only",
        )
    # The size depends on the names and hints, not on the folder; a vetted copy does
    # not exist before its scan, so the entry is counted from the folder it comes from.
    preview = _with_entry(state, skill.name, str(skill.path.resolve()), req)
    problem = check_topic_name(req.topic, state) or check_shelf_sizes(
        preview, [req.topic]
    )
    return problem or (state, skill)


def _expected_target(skill: Skill) -> Path:
    """The folder `prepare_target` will hand back, known before any scan, so every
    refusal comes first (R11b, R11c, R14): the vetted copy of a library skill."""
    if skill.source == "library":
        clone = library_repo_name(skill)
        if clone is not None:
            try:
                return vetted_path(clone, skill.name)
            except CopyError:
                pass  # the gate refuses the name when the owner has said yes
    return skill.path.resolve()


def _plan_shelve(
    req: ShelveRequest, state: ShelfState, name: str, target: Path
) -> tuple[ShelfChange, ShelfState, list[Path]] | CliError:
    """What shelving `name` from `target` changes, or why it cannot (R11b, R11c)."""
    problem = _shelf_link_collision(name)
    if problem:
        return problem
    existing = state.entries.get(name)
    problem = _folder_clash(existing, name, target)
    if problem:
        return problem
    installed = _global_install_folders(name)
    if isinstance(installed, CliError):
        return installed
    new_state = _with_entry(state, name, str(target), req)
    previous = existing.topic if existing and existing.topic != req.topic else None
    action = "moved" if previous else "shelved" if existing is None else "updated"
    if existing is not None and new_state == state:
        action = "already_shelved"
    return (
        ShelfChange(name, req.topic, str(target), action, previous),
        new_state,
        installed,
    )


def shelve_skill(
    req: ShelveRequest, *, dry_run: bool = False
) -> ShelfChange | CliError:
    """Put one skill on a topic shelf (R11, R11a to R11e, R14, R37, R38)."""
    checked = _checked_request(req)
    if isinstance(checked, CliError):
        return checked
    state, skill = checked
    plan = _plan_shelve(req, state, skill.name, _expected_target(skill))
    if isinstance(plan, CliError):  # refused before any scan
        return plan
    # R46, R11a: a library skill is not scanned, vetted or shelved without `--yes`;
    # only the refusals above come first. `--dry-run` runs no scanner.
    opts = req.target_options()
    notes: list[str] = []
    target = _expected_target(skill)
    if skill.source == "library":
        if dry_run:
            notes.append(scan_preview(skill, opts).dry_run_note())
        else:
            require_library_yes("shelve", [skill], opts)
    if not dry_run:
        outcome = prepare_outcome(skill, opts)
        if outcome.error or outcome.target is None:
            return outcome.error or CliError(
                KIND_OPERATION_FAILED, f"'{skill.name}' could not be prepared"
            )
        target, notes = outcome.target, list(outcome.notes)
    plan = _plan_shelve(req, state, skill.name, target)  # the folder it made
    if isinstance(plan, CliError):
        return plan
    change, new_state, installed = plan
    change.notes = notes
    if dry_run:
        [change.shelf_link] = install_into_folders(
            skill.name, target, [get_paths().shelf_links], dry_run=True, action="shelve"
        )
        change.uninstalled = uninstall_from_folders(skill.name, installed, dry_run=True)
        return _shelve_failure(change) or change
    problem = _apply_shelve(change, target, new_state, new_state != state, installed)
    return problem or change


def unshelve_skill(
    name: str, *, dry_run: bool = False, release: bool = True
) -> ShelfChange | CliError:
    """Take a skill off its shelf (R12); a shelf left empty goes. A library skill left
    with no link anywhere loses its vetted copy (R9a), unless `release` is False: a
    caller that links the same copy right after must not lose it."""
    state = load_shelf_state()
    if isinstance(state, CliError):
        return state
    entry = state.entries.get(name)
    if entry is None:
        return CliError(
            KIND_NOT_FOUND,
            f"'{name}' is not on a shelf",
            hint="Shelved skills show in `skillm list --installed`",
        )
    new_state = state.copy()
    del new_state.entries[name]
    new_state.leads = {
        t: v for t, v in new_state.leads.items() if t in new_state.topics()
    }
    change = ShelfChange(name, entry.topic, entry.folder, "unshelved")
    paths = get_paths()
    if dry_run:
        change.uninstalled = uninstall_from_folders(
            name, [paths.shelf_links], dry_run=True, action="unshelve"
        )
        return change
    # The state goes last, so a run that stopped before it is repeated whole.
    try:
        change.shelves = write_shelves(new_state, {entry.topic})
        change.uninstalled = uninstall_from_folders(
            name, [paths.shelf_links], action="unshelve"
        )
        problem = _shelve_failure(change)
        if problem:
            return problem
        save_shelf_state(new_state)
    except OSError as err:
        return _interrupted("unshelve", name, err)
    if release:  # R9a: the lock entry keeps the scan results
        change.notes += release_vetted_copies(name)
    return change


def take_off_shelf(
    name: str, target: Path, dry_run: bool
) -> ShelfChange | CliError | None:
    """R11d: a global install of a shelved skill first takes it off its shelf, so a
    skill has one tier; the unshelve made, None when it was on no shelf. A shelf
    entry from another folder is a conflict."""
    state = load_shelf_state()
    if isinstance(state, CliError):
        return state
    entry = state.entries.get(name)
    if entry is None:
        return None
    problem = _folder_clash(entry, name, target)
    if problem:
        return problem
    result = unshelve_skill(name, dry_run=dry_run, release=False)
    if isinstance(result, CliError):
        return result
    verb = "would be taken" if dry_run else "taken"
    log.info(f"'{name}' {verb} off the shelf '{entry.topic}'")
    return result


def _moved_entries(state: ShelfState, moves: list[tuple[Path, Path]]) -> ShelfState:
    """The state with every entry that lay inside a moved old folder pointed at the
    new place (R48)."""
    moved = state.copy()
    for entry in state.entries.values():
        for old, new in moves:
            rest = _below(Path(entry.folder), old)
            if rest is not None:
                moved.entries[entry.name] = ShelfEntry(
                    entry.name, str(new / rest), entry.topic, entry.hint
                )
                break
    return moved


def _shelf_text(folder: Path) -> str | None:
    try:
        return (folder / "SKILL.md").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None


def shelves_out_of_date(state: ShelfState) -> bool:
    """True when a shelf of a topic in `state` is not on disk as the state gives it:
    missing, different, or still there with no live entry (R16, R17)."""
    paths = get_paths()
    for topic in state.topics():
        live = live_entries(state, topic)
        name = f"{SHELF_PREFIX}{topic}"
        if not live:
            folders = (paths.claude_skills, paths.shared_skills)
            if any(_shelf_text(f / name) is not None for f in folders):
                return True
            continue
        for form, folder in _shelf_install_folders():
            _, text = render_shelf(form, topic, state.lead(topic), live)
            if _shelf_text(folder / name) != text:
                return True
    return False


def regenerate_shelves(moves: list[tuple[Path, Path]], *, moved_now: bool) -> bool:
    """R48: point state entries inside a moved old folder at the new place and
    regenerate the shelves, right after a move and whenever a shelf on disk is not
    what the state gives, so a later run repairs an interrupted one. False (logged)
    on failure; a bad state counts only right after a move, since the shelf
    commands report it themselves."""
    state = load_shelf_state()
    if isinstance(state, CliError):
        if moved_now:
            log.error(
                f"Layout migration could not regenerate the shelves: {state.message}"
            )
        return not moved_now
    moved = _moved_entries(state, moves)
    if not state.entries or (
        not moved_now and moved == state and not shelves_out_of_date(state)
    ):
        return True
    try:
        if moved != state:
            save_shelf_state(moved)
        write_shelves(moved)
    except OSError as err:
        log.error(f"Could not regenerate the shelves: {err}. Run it again.")
        return False
    log.info("Regenerated the shelves from the shelf state")
    return True


def _shelve_repeat_flags(args: argparse.Namespace) -> tuple[str, ...]:
    """The flags of this run that the printed confirm command repeats."""
    flags = [f"--shelf={args.shelf}"]
    if args.hint is not None:
        flags.append(f"--hint={args.hint}")
    if args.about is not None:
        flags.append(f"--about={args.about}")
    if args.eu:
        flags.append("--eu")
    return tuple(flags)


def cmd_shelve(args: argparse.Namespace) -> int:
    req = ShelveRequest(
        args.skill,
        args.shelf,
        args.from_repo,
        args.hint,
        args.about,
        args.force,
        confirm=args.confirm or args.confirm_id is not None,
        confirm_id=args.confirm_id,
        eu=args.eu,
        repeat_flags=_shelve_repeat_flags(args),
    )
    dry_run = run_context().dry_run
    result = shelve_skill(req, dry_run=dry_run)
    if isinstance(result, CliError):
        return fail(result)
    emit_result(result.as_dict(dry_run), result.text(dry_run))
    return EXIT_OK


def cmd_unshelve(args: argparse.Namespace) -> int:
    dry_run = run_context().dry_run
    result = unshelve_skill(args.skill, dry_run=dry_run)
    if isinstance(result, CliError):
        return fail(result)
    emit_result(result.as_dict(dry_run), result.text(dry_run))
    return EXIT_OK


_SHELF_CHANGE_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": [
        "dry_run",
        "skill",
        "action",
        "topic",
        "folder",
        "uninstalled",
        "shelves",
    ],
    "properties": {
        "dry_run": {"type": "boolean"},
        "skill": {"type": "string"},
        "action": {
            "type": "string",
            "enum": ["shelved", "moved", "updated", "already_shelved", "unshelved"],
        },
        "topic": {"type": "string"},
        "previous_topic": {"type": "string"},
        "folder": {"type": "string"},
        "notes": {"type": "array", "items": {"type": "string"}},
        "shelf_link": _LINK_RESULT_SCHEMA,
        "uninstalled": {"type": "array", "items": _LINK_RESULT_SCHEMA},
        "shelves": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["topic", "form", "path", "description_length", "status"],
                "properties": {
                    "topic": {"type": "string"},
                    "form": {"type": "string", "enum": ["shared", "claude"]},
                    "path": {"type": "string"},
                    "description_length": {"type": "integer"},
                    "status": {"type": "string", "enum": ["written", "removed"]},
                },
            },
        },
    },
}

register_command_meta(
    "shelve",
    CommandMeta(
        effects="idempotent",
        output=_SHELF_CHANGE_SCHEMA,
        output_description=(
            "The skill, its topic and what happened (`action`), the shelf link, the "
            "global install links removed, and each shelf file written or removed "
            "with its description length."
        ),
        exit_codes={
            "1": "failure: name clash, a shelf over 1024 characters, a skill from "
            "another folder, or a write that stopped (run it again)"
        },
    ),
)
register_command_meta(
    "unshelve",
    CommandMeta(
        effects="idempotent",
        output=_SHELF_CHANGE_SCHEMA,
        output_description="As `shelve`, with `action` unshelved.",
        exit_codes={"1": "failure: the skill is not on a shelf, or a write stopped"},
    ),
)


# --- Migration (R48) ---


def _is_present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _below(target: Path, old: Path) -> Path | None:
    """The part of `target` below the folder `old`, or None when it lies elsewhere."""
    for root in (old, Path(os.path.realpath(old))):
        if target.is_relative_to(root):
            return target.relative_to(root)
    return None


def _swap_link(entry: Path, new_target: Path) -> None:
    """Replace the link `entry` in one rename, so it is never missing."""
    tmp = entry.with_name(f".{entry.name}.skillm-tmp")
    if tmp.is_symlink():
        tmp.unlink()
    tmp.symlink_to(new_target, target_is_directory=True)
    os.replace(tmp, entry)


def _link_folders(paths: Paths) -> tuple[tuple[Path, Path], ...]:
    """(folder, base) pairs whose links may point into an old folder; `base` is
    where a relative link in `folder` was written from."""
    return (
        (paths.claude_skills, paths.claude_skills),
        (paths.shared_skills, paths.shared_skills),
        (paths.shelf_links, paths.old_shelf),  # its relative links were written there
    )


def _split_link_folders(
    paths: Paths,
) -> tuple[list[tuple[Path, Path]], list[str]]:
    """Split the link folders into those safe to list and the reasons for the rest.

    Every component of a folder's path is looked at with `lstat` before the folder
    is read, a `CLAUDE_CONFIG_DIR` outside home included (F1).
    """
    safe: list[tuple[Path, Path]] = []
    problems: list[str] = []
    for folder, base in _link_folders(paths):
        problem = link_free_problem(folder, paths.home)
        if problem:
            problems.append(problem)
        else:
            safe.append((folder, base))
    return safe, problems


def _repoint_plan(
    moves: list[tuple[Path, Path]], folders: list[tuple[Path, Path]]
) -> list[tuple[Path, Path]]:
    """(link, new target) for the links directly in `folders` whose target lies in a
    moved old folder and whose new target exists, a link counting as existing (F2). Read-only: a link is judged
    by its own target text and nothing is followed."""
    plan: list[tuple[Path, Path]] = []
    for folder, base in folders:
        if not folder.is_dir():
            continue
        for entry in sorted(folder.iterdir()):
            if not entry.is_symlink():
                continue
            text = os.readlink(entry)
            target = Path(os.path.normpath(os.path.join(os.path.realpath(base), text)))
            for old, new in moves:
                rest = _below(target, old)
                if rest is not None:
                    if os.path.lexists(new / rest):
                        plan.append((entry, new / rest))
                    break
    return plan


def _apply_repoints(plan: list[tuple[Path, Path]]) -> None:
    for entry, new_target in plan:
        _swap_link(entry, new_target)


def _unsafe_migration_paths(
    paths: Paths, renames: list[tuple[Path, Path]], link_problems: list[str]
) -> list[str]:
    """Why a path the migration would write through is not a real folder (F1).

    Looked at with `lstat`: each old folder to move and the skillm folder, plus,
    when folders are about to be renamed, the install and shelf link folders.
    """
    problems = [link_free_problem(old, paths.home) for old, _ in renames]
    problems.append(link_free_problem(paths.skillm, paths.home))
    found = [p for p in problems if p] + (link_problems if renames else [])
    return list(dict.fromkeys(found))


def migrate_old_layout() -> int:
    """Move `~/.agents/_library` and `~/.agents/shelf` into the skillm folder (R48).

    Runs before every command that writes. When an old folder and its new place
    both exist it changes nothing at all, names both and returns 1. Nothing is
    renamed or repointed unless the folders it would write through are real
    folders with no link in any component of their path, and a folder that is a
    link is not even listed; otherwise it names the path and returns 1 (F1). After
    the renames, links in the global install folders and the shelf link folder that
    point into a moved old folder are repointed, only where the new target exists;
    this also runs when nothing moved, so an interrupted run is finished by the
    next one (F2). Moves are plain renames inside `~/.agents`. After a move, or
    a repoint, the shelves are regenerated from the shelf state with the new paths,
    and so is any shelf on disk that differs from the state (`regenerate_shelves`).
    """
    paths = get_paths()
    moves = [(paths.old_library, paths.library), (paths.old_shelf, paths.shelf_links)]
    pending = [m for m in moves if _is_present(m[0])]
    conflicts = [
        f"{home_short(old)} and {home_short(new)} both exist"
        for old, new in pending
        if _is_present(new)
    ]
    for problem in conflicts:
        log.error(
            f"Layout migration refused, nothing changed: {problem}. Resolve by hand."
        )
    if conflicts:
        return 1
    finished = [m for m in moves if m not in pending]
    folders, link_problems = _split_link_folders(paths)
    plan = _repoint_plan(finished, folders)
    unsafe = _unsafe_migration_paths(paths, pending, link_problems)
    if (pending or plan) and unsafe:
        for problem in unsafe:
            log.error(f"Layout migration refused, nothing changed: {problem}.")
        return 1
    if not _rename_old_folders(paths, pending):
        done = [m for m in moves if not _is_present(m[0])]
        return _finish_repoints(done, folders, 1)
    code = _finish_repoints(moves, folders, 0)
    if code == 0 and not regenerate_shelves(moves, moved_now=bool(pending or plan)):
        return 1
    return code


def _rename_old_folders(paths: Paths, renames: list[tuple[Path, Path]]) -> bool:
    """Rename each old folder to its new place; False (logged) at the first failure."""
    try:
        if renames:
            paths.skillm.mkdir(parents=True, exist_ok=True)
        for old, new in renames:
            old.rename(new)
            log.info(f"Moved {home_short(old)} -> {home_short(new)}")
    except OSError as err:
        log.error(f"Layout migration stopped: {err}. Run the command again to finish.")
        return False
    return True


def _finish_repoints(
    moves: list[tuple[Path, Path]], folders: list[tuple[Path, Path]], code: int
) -> int:
    """Repoint the links of the moves that are done; `code` is the exit code to keep."""
    try:
        plan = _repoint_plan(moves, folders)
        _apply_repoints(plan)
    except OSError as err:
        log.error(f"Layout migration could not repoint a link: {err}. Run it again.")
        return 1
    if plan:
        log.info(
            f"Repointed {len(plan)} link(s) from the old folders into the new ones"
        )
    return code


# --- Review data ---
# The rows and the header of the dashboard's Review tab (R23a, R24, R25b, R26) and the
# leftovers rule (R22a), as functions that take no argparse namespace: `dashboard
# --json` calls them now, the page server (slice 11) and `doctor` (slice 8) later.
# Every value from a skill, a log or another tool's record stays a plain string; the
# page escapes it (R24d), nothing here builds markup. Nothing here writes.

RECORD_MAX_BYTES = (
    1024 * 1024
)  # an installer record or the notes file over this is skipped
EVIDENCE_MAX_CHARS = 200
INSTALLER_SKILLM = "skillm"
INSTALLER_WRANGLER = "wrangler"
INSTALLER_SKILLS_CLI = "skills-cli"
INSTALLER_UNKNOWN = "unknown"
# Actions in the action log that count as `skillm` having put a skill in place (R26).
LOGGED_INSTALL_ACTIONS = frozenset({"install", "shelve"})
NOTES_VERSION = 1  # notes.json: {"version": 1, "notes": {"<skill name>": "<text>"}}
TIER_INSTALLED = "installed"
TIER_SHELVED = "shelved"
TIER_LIBRARY = "library"
TIER_LEFTOVER = (
    "leftover"  # a row found only in a harness folder skillm no longer writes
)
SUGGESTIONS = {
    "active": TIER_INSTALLED,
    "dormant": TIER_SHELVED,
    "unused": TIER_LIBRARY,
}


def _skip_jsonc_comment(text: str, i: int) -> int:
    """The index after a `//` or `/* */` comment that starts at `i`, else `i`."""
    if text.startswith("//", i):
        end = text.find("\n", i)
        return len(text) if end == -1 else end
    if text.startswith("/*", i):
        end = text.find("*/", i + 2)
        return len(text) if end == -1 else end + 2
    return i


def _drop_trailing_comma(out: list[str]) -> None:
    """Remove a comma that is the last thing in `out` before closing whitespace."""
    j = len(out) - 1
    while j >= 0 and out[j].isspace():
        j -= 1
    if j >= 0 and out[j] == ",":
        del out[j]


def strip_jsonc(text: str) -> str:
    """JSON text with `//` and `/* */` comments and trailing commas removed."""
    out: list[str] = []
    i = 0
    in_string = False
    while i < len(text):
        ch = text[i]
        if in_string:
            width = 2 if ch == "\\" else 1
            out.append(text[i : i + width])
            in_string = ch != '"'
            i += width
            continue
        skipped = _skip_jsonc_comment(text, i)
        if skipped != i:
            out.append(" ")
            i = skipped
            continue
        if ch in "}]":
            _drop_trailing_comma(out)
        in_string = ch == '"'
        out.append(ch)
        i += 1
    return "".join(out)


def read_untrusted_json(
    path: Path, *, jsonc: bool = False, no_duplicate_keys: bool = False
) -> tuple[object, str | None]:
    """(data, problem) of a JSON or JSONC file another tool wrote.

    A missing file is `(None, None)`. A file that is not a regular file, is over
    RECORD_MAX_BYTES, cannot be read or is not JSON is `(None, <why>)`, so a caller
    reports it and goes on. With `no_duplicate_keys` an object that repeats a key is
    not valid either, so no entry is read as another one.
    """
    where = home_short(path)
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None, None
    except OSError as err:
        return None, f"{where} cannot be read ({err.strerror})"
    if not stat.S_ISREG(info.st_mode):
        return None, f"{where} is not a regular file"
    if info.st_size > RECORD_MAX_BYTES:
        return None, f"{where} is over {RECORD_MAX_BYTES} bytes, skipped"
    try:
        with open(path, "rb") as handle:
            raw = handle.read(RECORD_MAX_BYTES + 1)
    except OSError as err:
        return None, f"{where} cannot be read ({err.strerror})"
    if len(raw) > RECORD_MAX_BYTES:
        return None, f"{where} is over {RECORD_MAX_BYTES} bytes, skipped"
    text = raw.decode("utf-8", errors="replace").lstrip("\ufeff")
    hook = _no_duplicate_keys if no_duplicate_keys else None
    try:
        return json.loads(
            strip_jsonc(text) if jsonc else text, object_pairs_hook=hook
        ), None
    except (ValueError, RecursionError):
        return None, f"{where} is not valid JSON"


# Installer and install date (R26)


@dataclass(frozen=True)
class Installer:
    name: str
    evidence: str | None = None  # why we say so, for installers other than skillm


@dataclass
class LogIndex:
    """What the action log says about each skill name (R26, R26a, D86)."""

    first_install: dict[str, datetime] = field(default_factory=dict)
    put_by_skillm: set[str] = field(default_factory=set)


def index_action_log() -> tuple[LogIndex, list[str]]:
    """The first `install` time per skill and the names `skillm` put in place."""
    index = LogIndex()
    try:
        records = read_action_log()
    except OSError as err:
        return index, [f"the action log cannot be read ({err.strerror})"]
    for record in records:
        name, action = record.get("skill"), record.get("action")
        if not isinstance(name, str) or not isinstance(action, str):
            continue
        if action not in LOGGED_INSTALL_ACTIONS:
            continue
        index.put_by_skillm.add(name)
        when = _parse_time(record.get("time"))
        known = index.first_install.get(name)
        if action == "install" and when and (known is None or when < known):
            index.first_install[name] = when
    return index, []


def _record_entries(data: object) -> dict[str, dict]:
    """The skills an installer record names, with each one's entry object.

    `~/.agents/.skill-lock.json` keys `skills` by skill name (checked 2026-12-05); the
    wrangler record has no `skills` member and so names none (R26). A list of names or
    of objects holding `name` is also read, in case a tool writes one.
    """
    skills = data.get("skills") if isinstance(data, dict) else None
    found: dict[str, dict] = {}
    if isinstance(skills, dict):
        for name, entry in skills.items():
            found[str(name)] = entry if isinstance(entry, dict) else {}
    elif isinstance(skills, list):
        for item in skills:
            if isinstance(item, str):
                found[item] = {}
            elif isinstance(item, dict) and isinstance(item.get("name"), str):
                found[item["name"]] = item
    return found


def _evidence(path: Path, entry: dict) -> str:
    """One short line: the record's file and the entry's source and date, if any."""
    parts = [home_short(path)]
    for key in ("source", "sourceUrl", "installedAt"):
        value = entry.get(key)
        if isinstance(value, str) and value:
            parts.append(f"{key} {_single_line(value)[:EVIDENCE_MAX_CHARS]}")
    return ", ".join(parts)


def load_other_installers(paths: Paths) -> tuple[dict[str, Installer], list[str]]:
    """The skills other installers' records name, in the order of R26: the wrangler
    record, then the `skills` tool's lock file; the first record that names a skill
    wins. Each record is read as untrusted JSON with a size cap."""
    sources = (
        (
            INSTALLER_WRANGLER,
            paths.home / ".config" / ".wrangler" / "agents-skills-install.jsonc",
            True,
        ),
        (INSTALLER_SKILLS_CLI, paths.agents / ".skill-lock.json", False),
    )
    found: dict[str, Installer] = {}
    problems: list[str] = []
    for installer, path, jsonc in sources:
        data, problem = read_untrusted_json(path, jsonc=jsonc)
        if problem:
            problems.append(problem)
        for name, entry in _record_entries(data).items():
            found.setdefault(name, Installer(installer, _evidence(path, entry)))
    return found, problems


# Leftovers (R22a)


@dataclass(frozen=True)
class Leftover:
    """A skill in a harness folder `skillm` no longer writes."""

    name: str  # the entry's name in the harness folder
    harness: str
    folder: Path  # the harness folder
    entry: Path  # the link or folder in it
    resolved: Path
    is_link: bool
    skill: Skill

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "harness": self.harness,
            "folder": str(self.folder),
            "entry": str(self.entry),
            "resolves_to": str(self.resolved),
            "real_folder": not self.is_link,
            "description": self.skill.description,
        }


def _resolve_entry(entry: Path) -> Path | None:
    """Where a folder entry points, or None when its links loop on themselves: Python
    3.12 raises on such a link and 3.14 does not, so the scans skip it either way."""
    try:
        resolved = entry.resolve()
        os.stat(resolved)
    except RuntimeError:
        return None
    except OSError as err:
        return None if err.errno == errno.ELOOP else resolved
    return resolved


def _leftover_roots() -> list[tuple[str, Path]]:
    """(harness, folder) pairs `skillm` no longer writes: only the Codex home's
    `skills` (R5a); other harness folders are written on request with `--agent`."""
    return [("codex", get_paths().codex_home / "skills")]


def _is_install_folder(folder: Path) -> bool:
    paths = get_paths()
    real = folder.resolve()
    return any(real == f.resolve() for f in (paths.claude_skills, paths.shared_skills))


def find_leftovers() -> list[Leftover]:
    """Skills in harness folders `skillm` no longer writes (R22a), by harness and name.

    Hidden entries (Codex's `.system`) are not skills of the owner's; a harness folder
    that is the same folder as an install folder holds no leftover; an entry that is
    no folder with a readable `SKILL.md` is skipped.
    """
    found: list[Leftover] = []
    for harness, folder in _leftover_roots():
        if not folder.is_dir() or _is_install_folder(folder):
            continue
        try:
            entries = sorted(folder.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith(".") or entry.name in IGNORED_DIRS:
                continue
            resolved = _resolve_entry(entry)
            if resolved is None:
                continue
            skill = find_skill(resolved) if resolved.is_dir() else None
            if skill is not None:
                link = _is_link(entry)
                found.append(
                    Leftover(entry.name, harness, folder, entry, resolved, link, skill)
                )
    return found


# Review rows (R24)


@dataclass(frozen=True)
class _Place:
    """Where one skill name was found: an install folder, the shelf, a leftover folder."""

    kind: str  # a TIER_ value
    name: str
    entry: Path  # the link or folder
    root: Path  # the folder that holds it
    resolved: Path
    is_link: bool
    skill: Skill | None  # None: a broken link, or a folder with no readable SKILL.md
    topic: str | None = None  # the shelf's topic


@dataclass
class ReviewRow:
    """One row of the Review tab (R24); `as_dict` is its JSON form."""

    name: str
    tier: str
    shelf: str | None
    origin: str
    description: str | None
    folder: str
    real_folder: bool
    broken: bool
    shared_with: list[str]
    conflict: str | None
    suggestion: str | None
    claude_sessions: int
    codex_sessions: int
    last_used: datetime | None
    state: str
    tokens: int | None
    idle_tokens: int | None
    installer: str
    installer_evidence: str | None
    installed_at: datetime | None
    install_folders: list[str]
    leftover_folders: list[str]
    note: str | None

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "tier": self.tier,
            "shelf": self.shelf,
            "leftover": self.tier == TIER_LEFTOVER,
            "origin": self.origin,
            "description": self.description,
            "folder": self.folder,
            "real_folder": self.real_folder,
            "broken": self.broken,
            "shared_with": self.shared_with,
            "conflict": self.conflict,
            "suggestion": self.suggestion,
            "uses": {
                "claude": self.claude_sessions,
                "codex": self.codex_sessions,
                "total": self.claude_sessions + self.codex_sessions,
            },
            "last_used": _iso(self.last_used),
            "state": self.state,
            "tokens": self.tokens,
            "idle_tokens": self.idle_tokens,
            "installer": {"name": self.installer, "evidence": self.installer_evidence},
            "installed_at": _iso(self.installed_at),
            "install_folders": self.install_folders,
            "leftover_folders": self.leftover_folders,
            "note": self.note,
        }


def _iso(when: datetime | None) -> str | None:
    return _aware(when).isoformat(timespec="seconds") if when else None


def _origin_of(path: Path) -> str:
    """`third-party` for a skill in the library or a vetted copy, else `own`."""
    paths = get_paths()
    real = path.resolve()
    for root in (paths.library, paths.vetted):
        if real.is_relative_to(root.resolve()):
            return "third-party"
    return "own"


def _skip_entry(name: str, shelf_names: set[str]) -> bool:
    return name.startswith(".") or name in IGNORED_DIRS or name in shelf_names


def _install_places(shelf_names: set[str]) -> list[_Place]:
    """Every skill entry in the global install folders (R24); a generated topic shelf
    is no skill row, and a broken link is a row with no skill."""
    paths = get_paths()
    found: list[_Place] = []
    roots = dict.fromkeys((paths.claude_skills, paths.shared_skills))
    for root in roots:
        try:
            entries = sorted(root.iterdir()) if root.is_dir() else []
        except OSError:
            continue
        for entry in entries:
            link = _is_link(entry)
            if _skip_entry(entry.name, shelf_names) or (
                entry.name.startswith(SHELF_PREFIX) and not link
            ):
                continue
            resolved = _resolve_entry(entry)
            if resolved is None:
                continue
            if resolved.is_dir():
                skill = find_skill(resolved)
                if skill is None:
                    continue
            elif link:
                skill = None
            else:
                continue
            found.append(
                _Place(TIER_INSTALLED, entry.name, entry, root, resolved, link, skill)
            )
    return found


def _shelf_places(state: ShelfState) -> list[_Place]:
    paths = get_paths()
    found: list[_Place] = []
    for name, shelved in sorted(state.entries.items()):
        folder = Path(shelved.folder)
        skill = find_skill(folder.resolve()) if folder.is_dir() else None
        entry = paths.shelf_links / name
        found.append(
            _Place(
                TIER_SHELVED,
                name,
                entry,
                paths.shelf_links,
                folder.resolve(),
                _is_link(entry),
                skill,
                shelved.topic,
            )
        )
    return found


def _leftover_places() -> list[_Place]:
    return [
        _Place(
            TIER_LEFTOVER,
            left.name,
            left.entry,
            left.folder,
            left.resolved,
            left.is_link,
            left.skill,
        )
        for left in find_leftovers()
    ]


def _skill_size(place: _Place) -> int:
    try:
        return (place.resolved / "SKILL.md").stat().st_size
    except OSError:
        return 0


def _place_priority(place: _Place) -> tuple[int, int, int]:
    """The shared-name rule (R3) for the folders one row's name resolves to: a place
    with a skill first, an own skill before a third-party one, then the larger
    `SKILL.md`."""
    rank = 0 if place.skill else 1
    third = 1 if _origin_of(place.resolved) == "third-party" else 0
    return (rank, third, -_skill_size(place))


def _place_time(place: _Place) -> datetime | None:
    """The date of a link or folder (the install-date fallback, D86)."""
    for path in (place.entry, place.resolved):
        try:
            return datetime.fromtimestamp(os.lstat(path).st_mtime, tz=timezone.utc)
        except OSError:
            continue
    return None


def read_notes() -> tuple[dict[str, str], str | None]:
    """The owner's notes by skill name from `notes.json` in the skillm folder; reading
    only (slice 11 writes the file). Entries that are not text are dropped."""
    data, problem = read_untrusted_json(get_paths().notes)
    if problem:
        return {}, problem
    if data is None:
        return {}, None
    notes = data.get("notes") if isinstance(data, dict) else None
    version = data.get("version", NOTES_VERSION) if isinstance(data, dict) else None
    if not isinstance(notes, dict) or version != NOTES_VERSION:
        return (
            {},
            f"{home_short(get_paths().notes)} has no notes of version {NOTES_VERSION}",
        )
    return {str(k): v for k, v in notes.items() if isinstance(v, str)}, None


@dataclass
class _RowContext:
    counts: dict[str, SkillUsage]
    log: LogIndex
    others: dict[str, Installer]
    notes: dict[str, str]
    now: datetime


def _installer_of(name: str, ctx: _RowContext) -> Installer:
    """R26 order: the `skillm` action log, then the other installers' records."""
    if name in ctx.log.put_by_skillm:
        return Installer(INSTALLER_SKILLM)
    return ctx.others.get(name, Installer(INSTALLER_UNKNOWN))


def _tier_tokens(place: _Place) -> tuple[int | None, int | None]:
    if place.skill is None:
        return 0, None
    tier = TIER_LIBRARY if place.kind == TIER_LEFTOVER else place.kind
    return usage_tokens(place.skill, tier)


def _row_for(name: str, group: list[_Place], ctx: _RowContext) -> ReviewRow:
    installed = [p for p in group if p.kind == TIER_INSTALLED]
    shelved = [p for p in group if p.kind == TIER_SHELVED]
    leftovers = [p for p in group if p.kind == TIER_LEFTOVER]
    current = installed or shelved or leftovers
    current.sort(key=_place_priority)
    main = current[0]
    tier = main.kind
    conflict = None
    if installed and shelved:
        conflict = f"installed and on the shelf '{shelved[0].topic}'"
    usage = ctx.counts[name]
    first = ctx.log.first_install.get(name)
    times = [t for t in (_place_time(p) for p in current) if t]
    installed_at = first or (min(times) if times else None)
    state = usage_state(usage.last_used, installed_at, ctx.now)
    suggestion = SUGGESTIONS.get(state)
    tokens, idle = _tier_tokens(main)
    installer = _installer_of(name, ctx)
    other_folders = sorted({str(p.resolved) for p in group} - {str(main.resolved)})
    return ReviewRow(
        name=name,
        tier=tier,
        shelf=shelved[0].topic if shelved else None,
        origin=_origin_of(main.resolved),
        description=main.skill.description if main.skill else None,
        folder=str(main.resolved),
        real_folder=not main.is_link,
        broken=main.skill is None,
        shared_with=other_folders,
        conflict=conflict,
        suggestion=None if tier == TIER_LEFTOVER or suggestion == tier else suggestion,
        claude_sessions=usage.claude,
        codex_sessions=usage.codex,
        last_used=usage.last_used,
        state=state,
        tokens=tokens,
        idle_tokens=idle,
        installer=installer.name,
        installer_evidence=installer.evidence,
        installed_at=installed_at,
        install_folders=[str(p.root) for p in installed],
        leftover_folders=[str(p.root) for p in leftovers],
        note=ctx.notes.get(name),
    )


def _usage_aliases(places: dict[str, list[_Place]]) -> dict[str, str]:
    """Aliases for the usage counts: a log may name a skill by its resolved folder's
    name (a read of `<folder>/SKILL.md`) when that differs from its row name. An alias
    that is a row name, or that two rows share, is dropped."""
    aliases: dict[str, str] = {}
    clashes: set[str] = set()
    for name, group in places.items():
        folder_name = min(group, key=_place_priority).resolved.name
        if folder_name == name or folder_name in places:
            continue
        if aliases.setdefault(folder_name, name) != name:
            clashes.add(folder_name)
    return {k: v for k, v in aliases.items() if k not in clashes}


def build_review_rows(
    usage: UsageData, now: datetime | None = None
) -> tuple[list[ReviewRow], list[str]]:
    """The Review tab's rows by skill name, and the problems met reading (R24).

    One row per name found in a global install folder, on a shelf, or in a leftover
    folder (R22a); a topic shelf is no row. A name in several places takes the tier
    installed, then shelved, then leftover, and the folder the shared-name rule (R3)
    picks; the other folders it resolves to are in `shared_with`.
    """
    warnings: list[str] = []
    state = load_shelf_state()
    if isinstance(state, CliError):
        warnings.append(state.message)
        state = ShelfState()
    shelf_names = {f"{SHELF_PREFIX}{t}" for t in state.topics()}
    places: dict[str, list[_Place]] = {}
    for place in (
        _install_places(shelf_names) + _shelf_places(state) + _leftover_places()
    ):
        places.setdefault(place.name, []).append(place)
    log, log_problems = index_action_log()
    others, other_problems = load_other_installers(get_paths())
    notes, notes_problem = read_notes()
    warnings += (
        log_problems + other_problems + ([notes_problem] if notes_problem else [])
    )
    counts = usage_counts(usage.uses, places, _usage_aliases(places))
    ctx = _RowContext(counts, log, others, notes, now or datetime.now(timezone.utc))
    return [_row_for(name, places[name], ctx) for name in sorted(places)], warnings


def usage_header(stats: UsageStats) -> dict[str, object]:
    """The page header's figures (R25b): what was read, in sessions, and what not."""
    return {
        "claude_transcripts": stats.claude_read,
        "claude_sessions": len(stats.claude_session_ids),
        "codex_sessions": stats.codex_read,
        "codex_compressed": stats.codex_compressed,
        "skipped_unreadable": stats.skipped,
        "bad_lines": stats.bad_lines,
        "catalog_sweeps": stats.catalog_sweeps,
        "antigravity_counted": False,
        "text": stats.header(),
    }


def dashboard_document(
    now: datetime | None = None,
    usage: UsageData | None = None,
    use_cache: bool = True,
    progress: Progress | None = None,
) -> dict[str, object]:
    """What `dashboard --json` prints (R23a): the header, the rows and the problems."""
    now = now or datetime.now(timezone.utc)
    problems: list[str] = []
    if usage is None:
        try:
            usage = usage_collect(use_cache=use_cache, progress=progress)
        except OSError as err:
            usage = UsageData()
            problems.append(f"the session logs cannot be listed ({err.strerror})")
    rows, warnings = build_review_rows(usage, now)
    return {
        "generated_at": _iso(now),
        "usage": usage_header(usage.stats),
        "rows": [row.as_dict() for row in rows],
        "warnings": problems + warnings,
    }


# --- Update (R31 to R31c) ---
# `update_libraries` and the pieces under it take no argparse namespace, so a page or
# a script can call them. A fetch moves only the clone's remote refs; the clone's own
# branch moves (`reset --hard`) only after the owner's yes, and a vetted copy changes
# only through the scan gate, so what an agent loads never changes before a scan.

FETCH_TIMEOUT_SECONDS = 600.0
_FILES_SHOWN = 20
# What a clone's own git config may hold during `fetch` or `reset --hard`: only the
# keys git itself writes for a plain clone (`git clone`, `--depth 1`, `fetch`,
# `branch --set-upstream-to`, `init --object-format` or `--ref-format`). Any other key
# is refused, so a setting that runs a program, adds an include or sends git to another
# place never has to be named on a list.
_UPDATE_CONFIG_KEYS = frozenset(
    {
        "core.repositoryformatversion",
        "core.filemode",
        "core.bare",
        "core.logallrefupdates",
        "core.ignorecase",
        "core.precomposeunicode",
        "core.symlinks",
        "extensions.objectformat",
        "extensions.refstorage",
    }
)
_UPDATE_CONFIG_SECTIONS = re.compile(
    r"^(remote\..+\.(url|fetch)|branch\..+\.(remote|merge))$", re.DOTALL
)

SKILL_UNCHANGED = "unchanged"
SKILL_CHANGED = "changed"
SKILL_UNKNOWN = "unknown"  # not comparable with the upstream files yet
SKILL_REPLACED = "replaced"
SKILL_KEPT = "kept"  # the old vetted copy stays: the new files did not pass
SKILL_GONE = "gone"
SKILL_FAILED = "failed"

CLONE_UP_TO_DATE = "up_to_date"
CLONE_MOVED = "moved"
CLONE_WOULD_MOVE = "would_move"
CLONE_FAILED = "failed"


@dataclass
class SkillUpdate:
    """What `update` found or did for one installed or shelved skill of a clone."""

    skill: str
    status: str
    files: list[str] = field(default_factory=list)  # changed files, from the survey
    notes: list[str] = field(default_factory=list)
    error: CliError | None = None
    # For the refusal without `--yes` (R46): whether the new files need a paid model
    # scan, and why, from the stored result alone.
    paid: bool = True
    need: str = "needs a paid model scan"

    def as_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "skill": self.skill,
            "status": self.status,
            "changed_files": self.files,
            "notes": self.notes,
        }
        if self.error:
            data["error"] = {"kind": self.error.kind, "message": self.error.message}
        return data


@dataclass
class CloneUpdate:
    """What `update` found or did for one library clone."""

    name: str
    path: Path
    status: str = CLONE_UP_TO_DATE
    head: str = ""  # the commit the clone is at
    upstream: str = ""  # the commit the fetch brought it to
    error: CliError | None = None
    skills: list[SkillUpdate] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "clone": self.name,
            "status": self.status,
            "from": self.head,
            "to": self.upstream,
            "skills": [s.as_dict() for s in self.skills],
        }
        if self.error:
            data["error"] = {"kind": self.error.kind, "message": self.error.message}
        return data

    def to_move(self) -> bool:
        return bool(self.head and self.upstream and self.head != self.upstream)


def _tree_digest(root: Path) -> dict[str, str]:
    """Every file and link below `root` by relative path, with a digest of its bytes
    or its link text; nothing is followed."""
    found: dict[str, str] = {}
    for top, dirs, files in os.walk(root, followlinks=False):
        dirs.sort()
        links = [d for d in dirs if os.path.islink(os.path.join(top, d))]
        for name in sorted(files + links):
            path = os.path.join(top, name)
            rel = os.path.relpath(path, root)
            if os.path.islink(path):
                found[rel] = "link:" + os.readlink(path)
                continue
            digest = hashlib.sha256()
            with open(path, "rb") as handle:
                for chunk in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(chunk)
            found[rel] = digest.hexdigest()
    return found


def changed_files(old: Path, new: Path) -> list[str]:
    """The files that differ between two folders, added, removed or changed."""
    before, after = _tree_digest(old), _tree_digest(new)
    return [rel for rel in sorted(before | after) if before.get(rel) != after.get(rel)]


def _update_config_allowed(key: str) -> bool:
    key = key.lower()
    return key in _UPDATE_CONFIG_KEYS or bool(_UPDATE_CONFIG_SECTIONS.match(key))


def _check_update_config(clone: Path, deadline: _Deadline) -> None:
    """Refuse a clone whose own git config holds a key a plain clone does not have, so
    nothing `fetch` or `reset --hard` would act on can come from it (R31)."""
    listing = _git_out(
        clone, ("config", "--local", "--list", "-z", "--no-includes"), deadline
    )
    for record in listing.split(b"\0"):
        key = record.split(b"\n", 1)[0].decode("utf-8", "replace")
        if key and not _update_config_allowed(key):
            raise CopyError(
                f"{clone / '.git' / 'config'} sets {key}, which a plain clone does not "
                "have, so the clone is refused"
            )


def _fetch_env() -> dict[str, str]:
    """The git environment of every call, plus the owner's own ssh command."""
    env = _git_env()
    for key in ("GIT_SSH", "GIT_SSH_COMMAND"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def fetch_git_update(clone: Path) -> tuple[bool, str]:
    """Fetch the clone's remote (R31): returns (ok, error text). Tests replace it.

    https and ssh only, no hook, no submodule, no tag, no prompt, and a time limit that
    kills the whole process group. A shallow clone stays shallow.
    """
    git = find_tool("git")  # never one in the current directory
    if git is None:
        return False, "git was not found in PATH"
    args = [git, "-c", "protocol.allow=never", "-c", "protocol.https.allow=always"]
    args += ["-c", "protocol.ssh.allow=always", "-c", "protocol.file.allow=never"]
    args += ["-c", "protocol.ext.allow=never", "-c", f"core.hooksPath={os.devnull}"]
    args += ["-c", "core.fsmonitor=false", "-c", "gc.auto=0"]
    args += ["-c", "maintenance.auto=false", "-C", str(clone)]
    args += ["fetch", "--no-tags", "--no-recurse-submodules"]
    if os.path.lexists(clone / ".git" / "shallow"):
        args.append("--depth=1")
    deadline = _Deadline(FETCH_TIMEOUT_SECONDS)
    try:
        proc = subprocess.Popen(
            args,
            env=_fetch_env(),
            start_new_session=os.name == "posix",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        deadline.cancel()
        return False, f"cannot run git: {exc}"
    deadline.watch(proc)
    try:
        _, err = proc.communicate()
    finally:
        deadline.cancel()
    if deadline.expired:
        return (
            False,
            f"git fetch did not finish within {FETCH_TIMEOUT_SECONDS:g} seconds",
        )
    return proc.returncode == 0, err.decode("utf-8", "replace").strip()[:300]


def _clone_problem(name: str) -> CliError | None:
    """Why the library folder `name` is no clone `update` may work on, else None."""
    if not safe_folder_name(name) or _is_git_name(name):
        return CliError(KIND_INVALID_INPUT, f"'{name}' is not a library folder name")
    path = get_paths().library / name
    if not os.path.lexists(path):
        return CliError(
            KIND_NOT_FOUND,
            f"'{name}' not found in the library",
            hint="`skillm list` shows the skills and their clones",
        )
    if path.is_symlink() or not path.is_dir() or not (path / ".git").is_dir():
        return CliError(
            KIND_PRECONDITION_FAILED,
            f"'{name}' is not a git clone, so it has no upstream to update from",
        )
    return None


def update_targets(repo: str | None) -> list[str] | CliError:
    """The clones one `update` works on: the named one, else every git clone."""
    if repo is not None:
        return _clone_problem(repo) or [repo]
    library = get_paths().library
    try:
        names = sorted(e.name for e in library.iterdir()) if library.is_dir() else []
    except OSError as err:
        return CliError(KIND_OPERATION_FAILED, f"cannot read the library: {err}")
    return [n for n in names if _clone_problem(n) is None]


def _inspect_clone(name: str) -> CloneUpdate:
    """Fetch one clone and find the commit it would move to; a failure is named and
    leaves the clone as it was (R31a)."""
    clone = CloneUpdate(name, get_paths().library / name)

    def fail_with(text: str) -> CloneUpdate:
        clone.status = CLONE_FAILED
        clone.error = CliError(
            KIND_OPERATION_FAILED, f"{name}: {scanner_text(text)}; it was not changed"
        )
        return clone

    deadline = _Deadline(GIT_DEADLINE_SECONDS)
    try:
        _check_git_metadata(clone.path, deadline)
        _check_update_config(clone.path, deadline)
        clone.head = _resolve_commit(clone.path, None, deadline)
    except (CopyError, OSError) as exc:
        return fail_with(f"cannot read the clone: {exc}")
    finally:
        deadline.cancel()
    ok, error = fetch_git_update(clone.path)
    if not ok:
        return fail_with(f"git fetch failed: {error}")
    deadline = _Deadline(GIT_DEADLINE_SECONDS)
    try:
        clone.upstream = _upstream_commit(clone.path, deadline)
    except CopyError as exc:
        return fail_with(str(exc))
    finally:
        deadline.cancel()
    return clone


def _upstream_commit(clone: Path, deadline: _Deadline) -> str:
    """The commit the clone's branch follows, else the remote's default branch."""
    try:
        return _resolve_commit(clone, "@{upstream}", deadline)
    except CopyError:
        pass
    try:
        return _resolve_commit(clone, "refs/remotes/origin/HEAD", deadline)
    except CopyError:
        raise CopyError("the clone has no upstream branch to move to") from None


def _skill_in_clone(clone: Path, name: str) -> Skill | None:
    found = [s for s in skills_in_folder(clone) if s.name == name]
    return min(found, key=_skill_priority) if found else None


def _differs(record: VettedRecord, copy: ScannedCopy) -> bool:
    """The hash rule (R32b): the vetted copy and a scanned copy differ when their
    `skilljudge hash` differs; a copy made with `--force` has no such hash, so skillm's
    own folder hash decides."""
    if record.skill_sha256 is None:
        return copy.tree_hash != record.sha256
    return skill_hash(copy.path).skill_sha256 != record.skill_sha256


def _compare_vetted(
    clone: str, skill: Skill, record: VettedRecord, commit: str | None
) -> tuple[bool, list[str], str]:
    """(changed, changed files, scan fingerprint of the files) of a vetted copy against
    the clone's files at `commit` (the checked-out one when None)."""
    with make_scanned_copy(skill.path, commit=commit) as copy:
        if not _differs(record, copy):
            return False, [], copy.fingerprint
        files = changed_files(vetted_path(clone, skill.name), copy.path)
        return True, files, copy.fingerprint


def _upstream_need(clone: str, name: str, fingerprint: str) -> tuple[bool, str]:
    """(paid scan needed, why) for the upstream files of a changed skill, from the
    stored result alone (R46, R32c); a lock file that cannot be read counts as paid."""
    try:
        entry = load_lock().skills.get(lock_key(clone, name))
    except LockFileError:
        return True, "needs a paid model scan"
    return _stored_need(entry.model_scan if entry else None, fingerprint)


def _survey_skill(clone: CloneUpdate, name: str, record: VettedRecord) -> SkillUpdate:
    """Compare one vetted skill with the upstream files, without moving anything."""
    skill = _skill_in_clone(clone.path, name)
    if skill is None:
        return SkillUpdate(name, SKILL_GONE, notes=["not in the clone's files"])
    try:
        changed, files, fingerprint = _compare_vetted(
            clone.name, skill, record, clone.upstream
        )
    except (CopyError, SkillHashError, OSError) as exc:
        note = f"cannot compare with the upstream files yet: {scanner_text(str(exc))}"
        return SkillUpdate(name, SKILL_UNKNOWN, notes=[note])
    if not changed:
        return SkillUpdate(name, SKILL_UNCHANGED, files)
    paid, need = _upstream_need(clone.name, name, fingerprint)
    return SkillUpdate(name, SKILL_CHANGED, files, paid=paid, need=need)


def _vetted_records(clone: str) -> list[tuple[str, VettedRecord]]:
    """The installed or shelved skills of a clone: those with a vetted copy (D78)."""
    return [
        (key.partition("/")[2], entry.vetted)
        for key, entry in sorted(load_lock().skills.items())
        if key.partition("/")[0] == clone and entry.vetted is not None
    ]


def survey_clone(clone: CloneUpdate) -> None:
    """Fill `clone.skills` with the comparison of every vetted copy (R31, R31a)."""
    try:
        records = _vetted_records(clone.name)
    except LockFileError as exc:
        clone.status = CLONE_FAILED
        clone.error = CliError(KIND_OPERATION_FAILED, f"{clone.name}: {exc}")
        return
    clone.skills = [_survey_skill(clone, name, rec) for name, rec in records]


def _move_clone(clone: CloneUpdate) -> CliError | None:
    """Move the clone's branch and files to the upstream commit (R31)."""
    deadline = _Deadline(GIT_DEADLINE_SECONDS)
    try:
        _git_out(clone.path, ("reset", "--hard", "--quiet", clone.upstream), deadline)
    except CopyError as exc:
        return CliError(
            KIND_OPERATION_FAILED,
            f"{clone.name}: cannot move to {clone.upstream[:12]}: {scanner_text(str(exc))}",
        )
    finally:
        deadline.cancel()
    problem = _log_change(
        "update", clone.name, get_paths().library, f"{clone.head} {clone.upstream}"
    )
    if problem:
        log.warning(problem)
    return None


def _refresh_skill(clone: CloneUpdate, item: SkillUpdate, opts: TargetOptions) -> None:
    """After the move: compare the vetted copy with the clone's files and, when they
    differ, take the new files through the scan gate; the old copy stays unless the
    gate publishes (R31)."""
    skill = _skill_in_clone(clone.path, item.skill)
    if skill is None:
        item.status = SKILL_GONE
        item.notes.append("no longer in the clone; its old vetted copy stays")
        return
    try:
        record = load_lock().skills[lock_key(clone.name, skill.name)].vetted
        if record is None:
            raise KeyError(skill.name)
        changed, files, _ = _compare_vetted(clone.name, skill, record, None)
    except (CopyError, SkillHashError, LockFileError, OSError, KeyError) as exc:
        item.status = SKILL_FAILED
        item.error = CliError(
            KIND_OPERATION_FAILED,
            f"{clone.name}/{item.skill}: cannot compare: {scanner_text(str(exc))}",
        )
        return
    item.files = files
    if not changed:
        item.status = SKILL_UNCHANGED
        return
    outcome = scan_gate(skill, opts)
    item.notes += list(outcome.notes)
    if outcome.error or outcome.target is None:
        item.status = SKILL_KEPT
        item.error = outcome.error or CliError(
            KIND_OPERATION_FAILED, f"'{item.skill}' could not be scanned"
        )
        return
    item.status = SKILL_REPLACED
    problem = _log_change("update", item.skill, outcome.target.parent, outcome.target)
    if problem:
        item.notes.append(problem)


def _update_yes(clones: list[CloneUpdate], opts: TargetOptions) -> None:
    """R46 for `update`: the skills whose files changed are scanned again, and only
    those without a reusable stored result cost a paid call; without `--yes` nothing
    moves (raises `confirmation_required`)."""
    changed = [
        (c, s)
        for c in clones
        for s in c.skills
        if s.status in (SKILL_CHANGED, SKILL_UNKNOWN)
    ]
    if not changed:
        return
    items = [
        f"{s.skill} (from {c.name}): {len(s.files)} file(s) changed"
        + ("" if opts.force else f", {s.need}")
        for c, s in changed
    ]
    paid = sum(1 for _, s in changed if s.paid)
    note = (
        f"{paid} of {len(changed)} skill(s) need a paid model scan "
        "(OpenRouter, the owner's key)"
        if not opts.force
        else "--force: no scan, the new files are taken as they are"
    )
    require_yes("update", note, items)


def update_libraries(
    names: Sequence[str], opts: TargetOptions, *, dry_run: bool
) -> list[CloneUpdate]:
    """Fetch every named clone, compare its vetted copies with the upstream files and,
    unless `dry_run`, move it and take changed skills through the scan gate (R31 to
    R31c). A clone whose fetch fails is named and left as it was."""
    clones = [_inspect_clone(name) for name in names]
    for clone in clones:
        if clone.error is None:
            survey_clone(clone)
    live = [c for c in clones if c.error is None]
    for clone in live:
        if dry_run and clone.to_move():
            clone.status = CLONE_WOULD_MOVE
    if dry_run:
        return clones
    _update_yes(live, opts)
    for clone in live:
        _finish_clone(clone, opts)
    return clones


def _finish_clone(clone: CloneUpdate, opts: TargetOptions) -> None:
    if clone.to_move():
        problem = _move_clone(clone)
        if problem:
            clone.status, clone.error = CLONE_FAILED, problem
            return
        clone.status = CLONE_MOVED
    for item in clone.skills:
        if item.status in (SKILL_CHANGED, SKILL_UNKNOWN):
            _refresh_skill(clone, item, opts)


def _clone_lines(clone: CloneUpdate) -> list[str]:
    short = f"{clone.head[:12]} -> {clone.upstream[:12]}"
    head = {
        CLONE_UP_TO_DATE: f"{clone.name}: up to date ({clone.head[:12]})",
        CLONE_MOVED: f"{clone.name}: moved {short}",
        CLONE_WOULD_MOVE: f"{clone.name}: would move {short}",
        CLONE_FAILED: f"{clone.name}: failed",
    }[clone.status]
    lines = [head]
    for item in clone.skills:
        if item.status == SKILL_UNCHANGED:
            continue
        shown = ", ".join(item.files[:_FILES_SHOWN])
        more = len(item.files) - _FILES_SHOWN
        if more > 0:
            shown += f", and {more} more"
        detail = f" ({shown})" if shown else ""
        lines.append(f"  {item.skill}: {item.status}{detail}")
        lines += [f"    {note}" for note in item.notes]
        if item.error and item.error.hint:
            lines += [f"    {line}" for line in item.error.hint.splitlines()]
    return lines


def _update_failures(clones: list[CloneUpdate]) -> list[SkillResult]:
    results: list[SkillResult] = []
    for clone in clones:
        if clone.error:
            results.append(SkillResult(clone.name, error=clone.error))
        for item in clone.skills:
            results.append(SkillResult(f"{clone.name}/{item.skill}", error=item.error))
    return results


def cmd_update(args: argparse.Namespace) -> int:
    """`update [repo]`: fetch, compare, and re-scan only what changed (R31 to R31c)."""
    targets = update_targets(args.repo)
    if isinstance(targets, CliError):
        return fail(targets)
    opts = TargetOptions(force=args.force, eu=args.eu, command="update")
    dry_run = run_context().dry_run
    clones = update_libraries(targets, opts, dry_run=dry_run)
    lines = [line for clone in clones for line in _clone_lines(clone)]
    if any(i.status == SKILL_KEPT for c in clones for i in c.skills):
        lines.append(
            "After the owner confirms a flagged result, `skillm update` goes on."
        )
    emit_result(
        {"dry_run": dry_run, "clones": [c.as_dict() for c in clones]},
        "\n".join(lines) or "No git clones in the library",
    )
    failure = _failure_error("update", _update_failures(clones))
    return fail(failure) if failure else EXIT_OK


_UPDATE_ERROR_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["kind", "message"],
    "properties": {"kind": {"type": "string"}, "message": {"type": "string"}},
}
register_command_meta(
    "update",
    CommandMeta(
        effects="idempotent",
        confirm=True,
        output={
            "type": "object",
            "required": ["dry_run", "clones"],
            "properties": {
                "dry_run": {"type": "boolean"},
                "clones": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["clone", "status", "from", "to", "skills"],
                        "properties": {
                            "clone": {"type": "string"},
                            "status": {
                                "type": "string",
                                "enum": ["up_to_date", "moved", "would_move", "failed"],
                            },
                            "from": {"type": "string"},
                            "to": {"type": "string"},
                            "error": _UPDATE_ERROR_SCHEMA,
                            "skills": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "required": ["skill", "status", "changed_files"],
                                    "properties": {
                                        "skill": {"type": "string"},
                                        "status": {
                                            "type": "string",
                                            "enum": [
                                                "unchanged",
                                                "changed",
                                                "unknown",
                                                "replaced",
                                                "kept",
                                                "gone",
                                                "failed",
                                            ],
                                        },
                                        "changed_files": {
                                            "type": "array",
                                            "items": {"type": "string"},
                                        },
                                        "notes": {
                                            "type": "array",
                                            "items": {"type": "string"},
                                        },
                                        "error": _UPDATE_ERROR_SCHEMA,
                                    },
                                },
                            },
                        },
                    },
                },
            },
        },
        output_description=(
            "One entry per library clone: where it was and where it went, and per "
            "installed or shelved skill whether its files changed (`changed_files`), "
            "were taken in (`replaced`) or stayed on the old vetted copy (`kept`)."
        ),
        exit_codes={
            "1": "failure: a fetch failed, a changed skill did not pass the scans, "
            "or the scans need the owner's yes (R46)"
        },
    ),
)


# --- Apply (R27 to R27d) ---
# `build_apply_plan` and `run_apply` take no argparse namespace, so the page's undo and
# scripts can call them. The plan comes from the install folders and the shelf state
# as they are now, never from the action log (R27c): a rerun after success plans
# nothing, and a rerun after a stop plans what is left.

DECISION_TIERS = (TIER_INSTALLED, TIER_SHELVED, TIER_LIBRARY)
_BAD_ENTRIES_SHOWN = 50

ACT_INSTALL = "install"
ACT_UNINSTALL = "uninstall"
ACT_SHELVE = "shelve"
ACT_UNSHELVE = "unshelve"
ACT_RESCUE = "rescue"
ACT_TRASH = "trash"
ACT_LEFTOVER = "remove_leftover"


@dataclass(frozen=True)
class Decision:
    """One entry of the decisions file."""

    name: str
    tier: str
    topic: str | None = None
    folder: str | None = None


@dataclass(frozen=True)
class BadEntry:
    """An entry `apply` refuses, with the folders of a shared name (R27d)."""

    name: str
    problem: str
    folders: tuple[str, ...] = ()

    def line(self) -> str:
        more = f" ({', '.join(self.folders)})" if self.folders else ""
        return f"{self.name}: {self.problem}{more}"

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "problem": self.problem,
            "folders": list(self.folders),
        }


@dataclass(frozen=True)
class PlannedChange:
    action: str
    folder: str
    text: str

    def as_dict(self) -> dict[str, str]:
        return {"action": self.action, "folder": self.folder, "text": self.text}


@dataclass
class ApplyItem:
    """One decision with its skill and the changes it needs now."""

    decision: Decision
    skill: Skill | None  # the skill the name resolves to, None for a copy-only one
    copy_only: bool  # no source behind it: a real folder is rescued first (R27b)
    changes: list[PlannedChange] = field(default_factory=list)
    leftovers: list[Leftover] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "skill": self.decision.name,
            "decision": self.decision.tier,
            "changes": [c.as_dict() for c in self.changes],
            "notes": self.notes,
        }
        if self.decision.topic:
            data["shelf"] = self.decision.topic
        return data

    def needs(self, *actions: str) -> bool:
        return any(c.action in actions for c in self.changes)


@dataclass(frozen=True)
class ApplyOptions:
    """What `apply --go` passes on to the scan gate."""

    eu: bool = False
    confirm: bool = False


def _bad_file(path: Path, why: str) -> CliError:
    return CliError(
        KIND_INVALID_INPUT,
        f"the decisions file {home_short(path)} {why}; nothing was changed",
        hint='It is a JSON object: {"skills": {"<name>": {"decision": "installed"}}}',
    )


def _decision_of(name: str, raw: object) -> Decision | BadEntry:
    """One entry of `skills`: a decision, a topic for `shelved`, an optional folder;
    any other member is ignored."""
    if not isinstance(raw, dict):
        return BadEntry(name, "the entry is not an object")
    tier = raw.get("decision")
    if tier not in DECISION_TIERS:
        return BadEntry(name, f"decision must be one of {', '.join(DECISION_TIERS)}")
    topic = raw.get("shelf") if tier == TIER_SHELVED else None
    if tier == TIER_SHELVED and not (isinstance(topic, str) and _TOPIC_RE.match(topic)):
        return BadEntry(name, "a shelved entry needs a valid `shelf` topic")
    folder = raw.get("folder")
    if folder is not None and not (isinstance(folder, str) and os.path.isabs(folder)):
        return BadEntry(name, "`folder` must be an absolute path")
    return Decision(name, str(tier), topic, folder)


@dataclass
class _World:
    """What the machine holds right now, read once per `apply`."""

    skills: dict[str, list[Skill]]
    shelf: ShelfState
    leftovers: dict[str, list[Leftover]]
    folders: list[Path]  # the global install folders, both always
    install_folders: list[Path]  # where an install writes


def _load_world() -> _World | CliError:
    state = load_shelf_state()
    if isinstance(state, CliError):
        return state
    reading = resolve_scope(project=False, for_install=False)
    writing = resolve_scope(project=False)
    if isinstance(reading, CliError):
        return reading
    if isinstance(writing, CliError):
        return writing
    leftovers: dict[str, list[Leftover]] = {}
    for left in find_leftovers():
        leftovers.setdefault(left.name, []).append(left)
    return _World(
        _group_by_name(_scan_all_raw()),
        state,
        leftovers,
        reading.folders,
        writing.folders,
    )


def _entry_kind(entry: Path) -> str:
    """`absent`, `link` (also a broken one), `real` (a folder) or `other` (a file)."""
    if _is_link(entry):
        return "link"
    if not os.path.lexists(entry):
        return "absent"
    return "real" if entry.is_dir() else "other"


def _skill_of(name: str, world: _World) -> Skill | None:
    found = world.skills.get(name)
    return found[0] if found else None


def _known_folders(name: str, world: _World) -> set[str]:
    """Every folder the name resolves to now (for the saved `folder`, D53)."""
    found = {os.path.realpath(s.path) for s in world.skills.get(name, [])}
    for skill in world.skills.get(name, []):
        if skill.source == "library":
            found.add(os.path.realpath(_expected_target(skill)))
    for folder in world.folders:
        if _entry_kind(folder / name) != "absent":
            found.add(os.path.realpath(folder / name))
    shelved = world.shelf.entries.get(name)
    if shelved:
        found.add(os.path.realpath(shelved.folder))
    found |= {os.path.realpath(left.resolved) for left in world.leftovers.get(name, [])}
    return found


def _is_known(name: str, world: _World) -> bool:
    return bool(
        name in world.skills
        or name in world.shelf.entries
        or name in world.leftovers
        or any(_entry_kind(f / name) != "absent" for f in world.folders)
    )


def _entry_problem(decision: Decision, world: _World) -> BadEntry | None:
    """Why this decision cannot be applied now (R27d), else None."""
    name = decision.name
    if not safe_folder_name(name) or _is_git_name(name):
        return BadEntry(name, "is not a skill folder name")
    if name.startswith(SHELF_PREFIX) and name[len(SHELF_PREFIX) :] in (
        world.shelf.topics()
    ):
        return BadEntry(name, "is a generated shelf, not a skill")
    if not _is_known(name, world):
        return BadEntry(
            name,
            "is no skill, no entry in an install folder, no shelf entry, no leftover",
        )
    sharing = world.skills.get(name, [])
    if len(sharing) > 1:
        folders = tuple(sorted(str(s.path) for s in sharing))
        return BadEntry(name, "is shared by several skills", folders)
    if decision.topic:
        clash = check_topic_name(decision.topic, world.shelf)
        if clash:
            return BadEntry(name, clash.message)
    return _folder_problem(decision, world)


def _folder_problem(decision: Decision, world: _World) -> BadEntry | None:
    """A saved `folder` that the name no longer resolves to (D53)."""
    if decision.folder is None:
        return None
    known = _known_folders(decision.name, world)
    if os.path.realpath(decision.folder) in known:
        return None
    return BadEntry(
        decision.name,
        "now resolves to another folder than the saved one",
        (decision.folder, *sorted(known)),
    )


def read_decisions(path: Path) -> tuple[list[Decision], list[BadEntry]] | CliError:
    """The entries of the decisions file, read as untrusted JSON (R27d): a file the
    reader refuses is an error, an entry `apply` cannot use is a `BadEntry`."""
    data, problem = read_untrusted_json(path, no_duplicate_keys=True)
    if problem:
        return _bad_file(path, f"cannot be used ({problem})")
    if data is None:
        return _bad_file(path, "does not exist")
    skills = data.get("skills") if isinstance(data, dict) else None
    if not isinstance(skills, dict):
        return _bad_file(path, "has no `skills` object")
    decisions: list[Decision] = []
    bad: list[BadEntry] = []
    for name, raw in sorted(skills.items()):
        entry = _decision_of(str(name), raw)
        (bad if isinstance(entry, BadEntry) else decisions).append(entry)  # type: ignore[arg-type]
    return decisions, bad


def _bad_entries_error(path: Path, bad: list[BadEntry]) -> CliError:
    shown = [b.line() for b in bad[:_BAD_ENTRIES_SHOWN]]
    if len(bad) > _BAD_ENTRIES_SHOWN:
        shown.append(f"... and {len(bad) - _BAD_ENTRIES_SHOWN} more")
    count = f"{len(bad)} entr{'y' if len(bad) == 1 else 'ies'}"
    return CliError(
        KIND_INVALID_INPUT,
        f"the decisions file {home_short(path)} has {count} apply refuses; "
        "nothing was changed",
        hint="\n".join(shown),
        context={"bad_entries": [b.as_dict() for b in bad]},
    )


# The plan (R27a, R27c)


def _folders_with(name: str, world: _World, kind: str) -> list[Path]:
    return [f for f in world.folders if _entry_kind(f / name) == kind]


def _plan_installed(item: ApplyItem, world: _World) -> None:
    name = item.decision.name
    skill = item.skill
    if skill is not None:
        target = _expected_target(skill)
        for folder in world.install_folders:
            link = folder / name
            kind = _entry_kind(link)
            if kind == "absent" or (kind == "link" and not _same_folder(link, target)):
                item.changes.append(
                    PlannedChange(
                        ACT_INSTALL, str(folder), f"install into {home_short(folder)}"
                    )
                )
    on_shelf = world.shelf.entries.get(name)
    if on_shelf is not None:
        text = f"take off the shelf {SHELF_PREFIX}{on_shelf.topic}"
        item.changes.append(PlannedChange(ACT_UNSHELVE, str(on_shelf.folder), text))


def _plan_clear(item: ApplyItem, world: _World) -> None:
    """Links to uninstall and real folders to rescue and trash (R27b), for a decision
    that wants the name out of the install folders."""
    name = item.decision.name
    for folder in _folders_with(name, world, "link"):
        text = f"uninstall from {home_short(folder)}"
        item.changes.append(PlannedChange(ACT_UNINSTALL, str(folder), text))
    for folder in _folders_with(name, world, "real"):
        entry = folder / name
        if item.copy_only:
            text = f"copy {home_short(entry)} to the rescued folder"
            item.changes.append(PlannedChange(ACT_RESCUE, str(entry), text))
        text = f"send {home_short(entry)} to the trash"
        item.changes.append(PlannedChange(ACT_TRASH, str(entry), text))


def _plan_shelved(item: ApplyItem, world: _World) -> None:
    name, topic = item.decision.name, item.decision.topic
    _plan_clear(item, world)
    entry = world.shelf.entries.get(name)
    if item.skill is None:
        right = entry is not None and entry.topic == topic
        has_real = any(c.action == ACT_TRASH for c in item.changes)
        if not right and not has_real:
            item.notes.append("no skill folder to shelve")
        needs_shelve = not right and has_real  # a leftover alone has nothing to shelve
    else:
        target = _expected_target(item.skill)
        needs_shelve = (
            entry is None
            or entry.topic != topic
            or not _same_folder(entry.folder, target)
        )
    if needs_shelve:
        text = f"shelve on {SHELF_PREFIX}{topic}"
        if item.skill is not None and item.skill.source == "library":
            text += ", after the scans"
        item.changes.append(PlannedChange(ACT_SHELVE, str(topic), text))


def _plan_library(item: ApplyItem, world: _World) -> None:
    name = item.decision.name
    entry = world.shelf.entries.get(name)
    if entry is not None:
        text = f"take off the shelf {SHELF_PREFIX}{entry.topic}"
        item.changes.append(PlannedChange(ACT_UNSHELVE, str(entry.folder), text))
    _plan_clear(item, world)
    removing = [f / name for f in world.folders] + [get_paths().shelf_links / name]
    kept = keep_own_skill(name, removing, dry_run=True)  # R52: the plan names the link
    if isinstance(kept, CliError):
        item.notes.append(f"--go will refuse this: {kept.message}")
    else:
        item.notes += [k.text(dry_run=True) for k in kept]
    only_leftover = (
        item.copy_only
        and entry is None
        and not any(_entry_kind(f / name) != "absent" for f in world.folders)
    )
    if only_leftover:
        item.leftovers = world.leftovers.get(name, [])
        for left in item.leftovers:
            text = f"send the leftover {home_short(left.entry)} to the trash"
            item.changes.append(PlannedChange(ACT_LEFTOVER, str(left.entry), text))


_PLANNERS = {
    TIER_INSTALLED: _plan_installed,
    TIER_SHELVED: _plan_shelved,
    TIER_LIBRARY: _plan_library,
}


def _copy_only(name: str, world: _World) -> bool:
    """No source behind the name: no skill of it outside the rescued folder, whose
    copy an interrupted run may already have made (R27b)."""
    rescued = get_paths().rescued
    return all(
        _is_inside(Path(os.path.abspath(s.path)), [Path(os.path.abspath(rescued))])
        for s in world.skills.get(name, [])
    )


def _plan_for(decision: Decision, world: _World) -> ApplyItem:
    skill = _skill_of(decision.name, world)
    item = ApplyItem(decision, skill, copy_only=_copy_only(decision.name, world))
    _PLANNERS[decision.tier](item, world)
    return item


def build_apply_plan(path: Path) -> list[ApplyItem] | CliError:
    """The decisions file checked whole, then one item per decision that has a change
    to make (R27, R27c, R27d). Nothing is written."""
    read = read_decisions(path)
    if isinstance(read, CliError):
        return read
    decisions, bad = read
    world = _load_world()
    if isinstance(world, CliError):
        return world
    bad += [p for d in decisions if (p := _entry_problem(d, world))]
    if bad:
        return _bad_entries_error(path, sorted(bad, key=lambda b: b.name))
    items = [_plan_for(d, world) for d in decisions]
    return [i for i in items if i.changes or i.notes]


# Making the changes (R27a, R27b)


def _rescue_copy(name: str, entry: Path) -> tuple[Path | None, CliError | None]:
    """Copy a real folder to `rescued/<name>`, links kept as links; a copy that is
    already there and equal is kept (an interrupted run). R27b."""
    paths = get_paths()
    problem = link_free_problem(paths.rescued, paths.home)
    if problem:
        return None, CliError(
            KIND_PRECONDITION_FAILED, f"the rescued folder is unusable: {problem}"
        )
    dest = paths.rescued / name
    if os.path.lexists(dest):
        if _tree_digest(dest) == _tree_digest(entry):
            return dest, None
        return None, CliError(
            KIND_CONFLICT,
            f"'{name}': {home_short(dest)} already holds a different copy, so "
            f"{home_short(entry)} was left in place",
            hint="Move the old copy away, then run apply again",
        )
    tmp = paths.rescued / f".{name}.skillm-{os.getpid()}"
    try:
        paths.rescued.mkdir(parents=True, exist_ok=True)
        if os.path.lexists(tmp):
            _remove_tree(tmp, ignore_errors=True)
        shutil.copytree(entry, tmp, symlinks=True)
        os.rename(tmp, dest)
    except (OSError, shutil.Error) as err:
        _remove_tree(tmp, ignore_errors=True)
        return None, CliError(
            KIND_OPERATION_FAILED, f"'{name}': cannot copy {home_short(entry)}: {err}"
        )
    return dest, None


def _trash_entry(
    name: str, entry: Path, *, action: str, notes: list[str]
) -> CliError | None:
    """Send a folder or link to the trash and log it (R26a)."""
    if not trash_path(entry):
        return CliError(
            KIND_OPERATION_FAILED, f"'{name}': trash-put failed for {home_short(entry)}"
        )
    notes.append(f"sent {home_short(entry)} to the trash")
    problem = _log_change(action, name, entry.parent, entry)
    if problem:
        notes.append(problem)
    return None


def _rescue_and_trash(
    item: ApplyItem, entry: Path, result: SkillResult, *, need_skill: bool
) -> CliError | None:
    name = item.decision.name
    if item.copy_only:
        dest, err = _rescue_copy(name, entry)
        if err or dest is None:
            return err
        result.notes.append(f"kept a copy of {home_short(entry)} in {home_short(dest)}")
        problem = _log_change("apply", name, get_paths().rescued, dest)
        if problem:
            result.notes.append(problem)
        found = find_skill(dest)
        if need_skill and (found is None or found.name != name):
            return CliError(
                KIND_PRECONDITION_FAILED,
                f"'{name}': the copy in {home_short(dest)} is no skill of that name, "
                f"so {home_short(entry)} was left in place",
            )
    return _trash_entry(name, entry, action="apply", notes=result.notes)


def _clear_real_folders(
    item: ApplyItem,
    world_folders: Sequence[Path],
    result: SkillResult,
    *,
    need_skill: bool,
) -> CliError | None:
    for folder in world_folders:
        entry = folder / item.decision.name
        if _entry_kind(entry) == "real":
            err = _rescue_and_trash(item, entry, result, need_skill=need_skill)
            if err:
                return err
    return None


def _run_installed(item: ApplyItem, options: ApplyOptions) -> SkillResult:
    name = item.decision.name
    if item.needs(ACT_INSTALL):
        scope = resolve_scope(project=False)
        if isinstance(scope, CliError):
            return SkillResult(name, error=scope)
        opts = TargetOptions(
            eu=options.eu,
            confirm=options.confirm,
            command="install",
            repeat_flags=("--eu",) if options.eu else (),
        )
        return _install_one(
            name, item.skill or CliError(KIND_NOT_FOUND, name), opts, scope, False
        )
    result = SkillResult(name)
    change = unshelve_skill(name)
    if isinstance(change, CliError):
        result.error = change
    else:
        result.unshelved_from = change.topic
        result.notes += change.notes
    return result


def _run_shelved(item: ApplyItem, options: ApplyOptions) -> SkillResult:
    name, topic = item.decision.name, str(item.decision.topic)
    result = SkillResult(name)
    if item.skill is None and not item.changes:
        result.notes += item.notes  # a leftover alone: nothing planned, nothing to do
        return result
    scope = resolve_scope(project=False, for_install=False)
    if isinstance(scope, CliError):
        result.error = scope
        return result
    result.error = _clear_real_folders(item, scope.folders, result, need_skill=True)
    if result.error:
        return result
    flags = (f"--shelf={topic}",) + (("--eu",) if options.eu else ())
    req = ShelveRequest(
        name,
        topic,
        eu=options.eu,
        confirm=options.confirm,
        repeat_flags=flags,
    )
    change = shelve_skill(req)
    if isinstance(change, CliError):
        result.error = change
        return result
    result.links = (
        [change.shelf_link] if change.shelf_link else []
    ) + change.uninstalled
    result.notes += change.notes
    return result


def _remove_leftovers(item: ApplyItem, result: SkillResult) -> CliError | None:
    """The leftover entries of a name nothing else holds: links go to the trash, a real
    folder is rescued first when no source skill stands behind it (R24g, R27b)."""
    name = item.decision.name
    for left in item.leftovers:
        if not left.is_link and item.copy_only:
            dest, err = _rescue_copy(name, left.entry)
            if err or dest is None:
                return err
            result.notes.append(
                f"kept a copy of {home_short(left.entry)} in {home_short(dest)}"
            )
        err = _trash_entry(
            name, left.entry, action="leftover_remove", notes=result.notes
        )
        if err:
            return err
    return None


def _run_library(item: ApplyItem, options: ApplyOptions) -> SkillResult:
    name = item.decision.name
    result = SkillResult(name)
    scope = resolve_scope(project=False, for_install=False)
    if isinstance(scope, CliError):
        result.error = scope
        return result
    shelf_link = get_paths().shelf_links / name
    kept = keep_own_skill(name, [f / name for f in scope.folders] + [shelf_link])
    if isinstance(kept, CliError):
        result.error = kept
        return result
    result.kept_links = [str(k.link) for k in kept]
    result.notes += [k.text() for k in kept]
    if item.needs(ACT_UNSHELVE):
        change = unshelve_skill(name, release=False)
        if isinstance(change, CliError):
            result.error = change
            return result
        result.unshelved_from = change.topic
    result.links = uninstall_from_folders(
        name, [f for f in scope.folders if _entry_kind(f / name) == "link"]
    )
    result.error = result.failure or _clear_real_folders(
        item, scope.folders, result, need_skill=False
    )
    if result.error:
        return result
    result.error = _remove_leftovers(item, result)
    result.notes += release_vetted_copies(name)
    return result


_RUNNERS = {
    TIER_INSTALLED: _run_installed,
    TIER_SHELVED: _run_shelved,
    TIER_LIBRARY: _run_library,
}


def _run_item(item: ApplyItem, options: ApplyOptions) -> SkillResult:
    try:
        return _RUNNERS[item.decision.tier](item, options)
    except OSError as err:
        return SkillResult(
            item.decision.name, error=_interrupted("apply", item.decision.name, err)
        )


def _library_scans(items: list[ApplyItem]) -> list[Skill]:
    """The library skills the plan installs or shelves: each goes through the gate."""
    return [
        i.skill
        for i in items
        if i.skill is not None
        and i.skill.source == "library"
        and i.needs(ACT_INSTALL, ACT_SHELVE)
    ]


def run_apply(
    items: list[ApplyItem], options: ApplyOptions
) -> list[SkillResult] | CliError:
    """Make the planned changes, one decision after another; a decision that fails
    does not stop the others (R27). Before any change: the trash command (R27b), the
    managed folders, and the owner's yes for the library skills it scans (R46)."""
    if not trash_available():
        return CliError(
            KIND_PRECONDITION_FAILED,
            "apply --go needs the 'trash-put' command, so nothing was changed",
            hint="Install trash-cli: it keeps removed folders restorable",
        )
    problems = managed_folder_problems()
    if problems:
        return CliError(KIND_PRECONDITION_FAILED, f"{problems[0]}; nothing was changed")
    library = _library_scans(items)
    if library:
        gate = TargetOptions(eu=options.eu, confirm=options.confirm, command="install")
        require_library_yes("apply", library, gate)
    return [_run_item(item, options) for item in items]


# The command


def _plan_text(items: list[ApplyItem]) -> str:
    lines = [f"{i.decision.name}: {c.text}" for i in items for c in i.changes]
    lines += [f"{i.decision.name}: {n}" for i in items for n in i.notes]
    return "\n".join(lines)


def _result_text(results: list[SkillResult]) -> str:
    lines = [line for r in results for line in _link_lines(r)]
    lines += [f"{r.skill}: {note}" for r in results for note in r.notes]
    for r in results:
        if r.unshelved_from:
            lines.append(
                f"{r.skill}: taken off the shelf {SHELF_PREFIX}{r.unshelved_from}"
            )
    return "\n".join(lines)


def cmd_apply(args: argparse.Namespace) -> int:
    """`apply <file> [--go]`: print the plan, and with `--go` make it (R27)."""
    items = build_apply_plan(Path(args.file))
    if isinstance(items, CliError):
        return fail(items)
    go = args.go and not run_context().dry_run
    data: dict[str, object] = {
        "go": go,
        "dry_run": run_context().dry_run,
        "plan": [i.as_dict() for i in items],
        "results": [],
        "failed": 0,
    }
    if not go:
        text = _plan_text(items) or "Nothing to change"
        if items:
            text += "\nNothing was changed; run again with --go to make these changes"
        emit_result(data, text)
        return EXIT_OK
    results = run_apply(items, ApplyOptions(eu=args.eu, confirm=args.confirm))
    if isinstance(results, CliError):
        return fail(results)
    data["results"] = [r.as_dict() for r in results]
    data["failed"] = sum(1 for r in results if r.failure)
    emit_result(data, _result_text(results) or "Nothing to change")
    failure = _failure_error("apply", results)
    return fail(failure) if failure else EXIT_OK


register_command_meta(
    "apply",
    CommandMeta(
        effects="idempotent",
        confirm=True,
        output={
            "type": "object",
            "required": ["go", "dry_run", "plan", "results", "failed"],
            "properties": {
                "go": {"type": "boolean"},
                "dry_run": {"type": "boolean"},
                "failed": {"type": "integer"},
                "plan": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["skill", "decision", "changes", "notes"],
                        "properties": {
                            "skill": {"type": "string"},
                            "decision": {
                                "type": "string",
                                "enum": list(DECISION_TIERS),
                            },
                            "shelf": {"type": "string"},
                            "notes": {"type": "array", "items": {"type": "string"}},
                            "changes": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "required": ["action", "folder", "text"],
                                    "properties": {
                                        "action": {"type": "string"},
                                        "folder": {"type": "string"},
                                        "text": {"type": "string"},
                                    },
                                },
                            },
                        },
                    },
                },
                "results": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["skill", "ok", "links"],
                        "properties": {
                            "skill": {"type": "string"},
                            "ok": {"type": "boolean"},
                            "target": {"type": "string"},
                            "unshelved_from": {"type": "string"},
                            "notes": {"type": "array", "items": {"type": "string"}},
                            "kept_links": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "links": {"type": "array", "items": _LINK_RESULT_SCHEMA},
                            "error": {
                                "type": "object",
                                "required": ["kind", "message"],
                                "properties": {
                                    "kind": {"type": "string"},
                                    "message": {"type": "string"},
                                    "hint": {"type": "string"},
                                },
                            },
                        },
                    },
                },
            },
        },
        output_description=(
            "The plan, one entry per decision that has changes left (R27c), and with "
            "--go the result per skill as `install` gives it. Written also when a "
            "skill failed."
        ),
        exit_codes={
            "1": "failure: a change failed, no trash command, or a library skill "
            "needs the owner's yes (R46)",
            "2": "usage error: the decisions file or one of its entries is refused "
            "(R27d); nothing was changed",
        },
    ),
)


# --- Reports: path, list, info, doctor ---
# The read-only commands of R19 to R22a, R43a, R43b and R44. Each one has a function
# that takes plain values and returns a document or a CliError, so the dashboard's
# Skills and Health tabs call it without argparse; `cmd_*` only prints. Everything a
# skill, a clone or a scanner wrote is shown through `scanner_text` in the text forms.

_PICKED_NOTE = "the shared-name rule (R3) picks one"


def _real(path: Path | str) -> str:
    return os.path.realpath(path)


def _inside_managed_copies(real: str) -> bool:
    """True below the library or the vetted folder: a library skill is reached through
    its clone and its vetted copy, never as a skill of an install folder."""
    paths = get_paths()
    return any(
        Path(real).is_relative_to(_real(root)) for root in (paths.library, paths.vetted)
    )


def _scope_folders() -> list[tuple[str, Path]]:
    """(scope, folder) of the global install folders and, inside a project, of the
    project root's (R19, R21)."""
    paths = get_paths()
    found = [("global", paths.claude_skills), ("global", paths.shared_skills)]
    root = find_project_root()
    if root is not None:
        found.append(("project", root / ".claude" / "skills"))
        found.append(("project", root / ".agents" / "skills"))
    return found


def _folder_entries(folder: Path) -> list[Path]:
    """The skill entries of an install folder: no hidden, ignored or git-like names;
    a folder that is missing or unreadable has none."""
    try:
        entries = sorted(folder.iterdir())
    except OSError:
        return []
    return [
        e
        for e in entries
        if not e.name.startswith(".")
        and e.name not in IGNORED_DIRS
        and not _is_git_name(e.name)
    ]


# path (R19 to R19c)


def _extra_candidates(name: str, known: set[str]) -> list[Skill]:
    """Skills on a shelf or in an install folder, matched by the entry's name and never
    by the `name` in a SKILL.md, since a cloned repo controls the project install
    folders (R19). They count as own, or as `project` below the project root. A
    library skill is never found this way."""
    places: list[tuple[Path, str]] = []
    state = load_shelf_state()
    if isinstance(state, ShelfState) and name in state.entries:
        places.append((Path(state.entries[name].folder), "local"))
    for scope, folder in _scope_folders():
        source = SOURCE_PROJECT if scope == "project" else "local"
        places += [(e, source) for e in _folder_entries(folder) if e.name == name]
    found: list[Skill] = []
    for place, source in places:
        real = _real(place)
        if real in known or _inside_managed_copies(real) or not os.path.isdir(real):
            continue
        skill = find_skill(Path(real))
        if skill is not None:
            known.add(real)
            found.append(replace(skill, name=name, source=source))
    return found


def find_candidates(name: str) -> list[Skill]:
    """The skills the lookup rule sees under `name` (R19): those of the sources
    folder, the rescued folder and the library; only when there is none, the shelf
    entry and the install folders' entries of that name, one per real folder. A
    name that differs from one of theirs only in case finds no install folder entry,
    so a project folder `Alpha` never stands in for the owner's `alpha`."""
    raw = _scan_all_raw()
    found = [s for s in raw if s.name == name]
    if found or any(s.name.casefold() == name.casefold() for s in raw):
        return found
    return _extra_candidates(name, set())


def pick_skill(
    name: str, from_repo: str | None = None
) -> tuple[Skill, list[Skill]] | CliError:
    """The skill the shared-name rule (R3) picks for `info` and `path`, and the others
    of that name (none when `--from <top folder>` chose one, R3a)."""
    matches = find_candidates(name)
    if not matches:
        return CliError(
            KIND_NOT_FOUND,
            f"'{name}' not found. Run 'skillm list' to see available.",
            next_argv=["skillm", "list"],
        )
    chosen = matches
    if from_repo:
        chosen = [s for s in matches if skill_repo_name(s) == from_repo]
        if not chosen:
            repos = ", ".join(skill_repo_name(s) for s in matches)
            return CliError(
                KIND_NOT_FOUND,
                f"'{name}' not found in '{from_repo}'. Available in: {repos}",
            )
    picked = min(chosen, key=_skill_priority)
    return picked, [] if from_repo else [s for s in matches if s is not picked]


def _install_command(skill: Skill) -> list[str]:
    """The `install` command for a library skill, without `--yes`: the owner's yes is
    never in a command the program hands out (R46)."""
    argv = ["skillm", "install"]
    if len(find_all_by_name(skill.name)) > 1:
        argv.append(f"--from={skill_repo_name(skill)}")
    if skill.name.startswith("-"):
        argv.append("--")
    return [*argv, skill.name]


def _linked_folder(folder: Path) -> bool:
    """Whether an install folder entry or a shelf entry links to this folder."""
    target = _real(folder)
    state = load_shelf_state()
    if isinstance(state, ShelfState) and any(
        _real(e.folder) == target for e in state.entries.values()
    ):
        return True
    return any(
        _real(entry) == target
        for _scope, root in _scope_folders()
        for entry in _folder_entries(root)
    )


def _unrecorded_error(skill: Skill) -> CliError:
    """R19b: the vetted copy is there but the lock holds no hash for it, so it cannot
    be checked and is not handed out."""
    argv = ["skillm", "doctor"]
    return CliError(
        KIND_NOT_INSTALLED,
        f"'{skill.name}' is installed, but its vetted copy has no recorded hash; "
        "run `skillm doctor`",
        hint="Without a recorded hash the copy cannot be checked, so nothing is "
        "handed out",
        next_argv=argv,
        context={"skill": skill.name},
    )


def _clone_link_repair(skill: Skill) -> list[str]:
    """The command that makes a clone-linked skill's vetted copy: the shelve command
    when its shelf entry points at the clone (doctor's fix), else None for `install`."""
    state = load_shelf_state()
    clone = library_repo_name(skill)
    if clone is None or not isinstance(state, ShelfState):
        return []
    entry = state.entries.get(skill.name)
    if entry is None or not _same_folder(entry.folder, skill.path):
        return []
    shared = len(find_all_by_name(skill.name)) > 1
    return list(_clone_link_fix("shelf", skill.name, clone, state, shared))


def _not_vetted_error(skill: Skill, record: ModelScanRecord | None) -> CliError:
    """R19b: a library skill with no vetted copy, with the stored verdict when there is
    one and, unless it is a `block`, the command that installs it. One kind per cause."""
    argv = _install_command(skill)
    command = shlex.join(argv)
    context: dict[str, object] = {"skill": skill.name}
    if record is not None:
        context.update(verdict=record.verdict, result_id=result_id(record))
    findings = "\n".join(_finding_lines(record.arms)) if record else None
    if record is not None and record.verdict == "block":
        return CliError(
            KIND_SCAN_BLOCKED,
            f"'{skill.name}' is a library skill whose stored scan result is a block: "
            "it is never handed out and no confirmation helps",
            hint=findings,
            context=context,
        )
    if record is not None and not model_scan_cleared(record):
        return CliError(
            KIND_SCAN_FLAGGED,
            f"'{skill.name}' is a library skill whose stored scan result "
            f"({record.verdict}) waits for the owner: it has no vetted copy yet; "
            f"`{command}` shows the result",
            hint=findings,
            next_argv=argv,
            action="user",
            context=context,
        )
    if _linked_folder(skill.path):
        argv = _clone_link_repair(skill) or argv
        command = shlex.join(argv)
        return CliError(
            KIND_NOT_INSTALLED,
            f"'{skill.name}' is linked to its library clone and has no vetted copy, "
            f"so nothing is handed out: run `{command}`",
            hint="It scans the skill first and needs the owner's yes (never pass "
            "--yes before the owner says yes)",
            next_argv=argv,
            action="user",
            context=context,
        )
    return CliError(
        KIND_NOT_INSTALLED,
        f"'{skill.name}' is a library skill that is neither installed nor shelved, "
        f"so it has no vetted copy: run `{command}`",
        hint="It scans the skill first and needs the owner's yes (never pass --yes "
        "before the owner says yes)",
        next_argv=argv,
        action="user",
        context=context,
    )


def _repair_command(skill: Skill) -> list[str]:
    """The command that makes a changed vetted copy again: the shelving command for a
    shelved skill (`install` would take it off its shelf, R11d), else `install`."""
    clone = library_repo_name(skill)
    shelves = load_shelf_state()
    if clone is not None and isinstance(shelves, ShelfState):
        try:
            argv = _shelved_fix(
                clone, skill.name, vetted_path(clone, skill.name), shelves
            )
        except CopyError:
            argv = ()
        if argv:
            return list(argv)
    return _install_command(skill)


def _changed_error(skill: Skill, state: str) -> CliError:
    argv = _repair_command(skill)
    missing = state == "missing"
    what = "is missing" if missing else "no longer matches its recorded hash"
    return CliError(
        KIND_VETTED_MISSING if missing else KIND_VETTED_CHANGED,
        f"'{skill.name}': its vetted copy {what}, so nothing is handed out; the "
        f"owner reinstalls it with `{shlex.join(argv)}`",
        hint="It scans the clone's checked-out commit again and needs the owner's yes",
        next_argv=argv,
        action="user",
        context={"skill": skill.name, "vetted": state},
    )


def _vetted_folder(skill: Skill) -> Path | CliError:
    """The vetted copy of a library skill, when it matches its recorded hash (R19b)."""
    clone = library_repo_name(skill)
    try:
        if clone is None:
            raise CopyError("it is not inside the library")
        folder = vetted_path(clone, skill.name)
        entry = load_lock().skills.get(lock_key(clone, skill.name))
    except (CopyError, LockFileError) as exc:
        return CliError(
            KIND_OPERATION_FAILED, f"'{skill.name}': {scanner_text(str(exc))}"
        )
    record = entry.vetted if entry else None
    if entry is None or record is None:
        if _linked_folder(folder):
            return _unrecorded_error(skill)
        return _not_vetted_error(skill, entry.model_scan if entry else None)
    state = check_vetted_copy(folder, record.sha256)
    return folder if state == "ok" else _changed_error(skill, state)


def lookup_path(
    name: str, from_repo: str | None = None
) -> tuple[Skill, Path] | CliError:
    """What `path` prints (R19): an own skill's folder, a library skill's vetted copy
    that matches its recorded hash, or a real folder of an install folder. It never
    runs a scan."""
    picked = pick_skill(name, from_repo)
    if isinstance(picked, CliError):
        return picked
    skill = picked[0]
    if skill.source != "library":
        return skill, skill.path
    folder = _vetted_folder(skill)
    return folder if isinstance(folder, CliError) else (skill, folder)


def cmd_path(args: argparse.Namespace) -> int:
    found = lookup_path(args.skill, args.from_repo)
    if isinstance(found, CliError):
        return fail(found)
    skill, folder = found
    data = {"name": skill.name, "path": str(folder), "origin": skill.origin}
    emit_result(data, scanner_text(str(folder)))  # one line, whatever the folder (R20)
    return EXIT_OK


# Report data shared by list, info and doctor


@dataclass
class _ReportContext:
    """What the reports read once: the lock file, the shelf state and the install
    folders' entries by real folder; a file that cannot be read is a warning."""

    lock: Lock
    state: ShelfState
    installs: dict[str, list[str]]
    warnings: list[str]
    lock_ok: bool = True
    state_ok: bool = True


def _report_context() -> _ReportContext:
    warnings: list[str] = []
    lock_ok = state_ok = True
    try:
        lock = load_lock()
    except LockFileError as exc:
        lock, lock_ok = Lock(), False
        warnings.append(scanner_text(str(exc)))
    state = load_shelf_state()
    if isinstance(state, CliError):
        warnings.append(scanner_text(state.message))
        state, state_ok = ShelfState(), False
    installs: dict[str, list[str]] = {}
    for _scope, folder in _scope_folders():
        for entry in _folder_entries(folder):
            installs.setdefault(_real(entry), []).append(str(folder))
    return _ReportContext(lock, state, installs, warnings, lock_ok, state_ok)


def _lock_entry(ctx: _ReportContext, skill: Skill) -> tuple[str, LockEntry | None]:
    """(clone, lock entry) of a library skill; ("", None) for any other."""
    clone = library_repo_name(skill) if skill.source == "library" else None
    if clone is None:
        return "", None
    try:
        return clone, ctx.lock.skills.get(lock_key(clone, skill.name))
    except CopyError:
        return clone, None


def _tier_of(
    skill: Skill, clone: str, ctx: _ReportContext
) -> tuple[str, str | None, list[str]]:
    """(tier, shelf topic, install folders): installed when an install folder holds a
    link to the skill's folder or to its vetted copy, shelved when the shelf state
    holds one of them, else library."""
    targets = {_real(skill.path)}
    if clone:
        try:
            targets.add(_real(vetted_path(clone, skill.name)))
        except CopyError:
            pass
    folders = sorted({f for t in targets for f in ctx.installs.get(t, [])})
    if folders:
        return TIER_INSTALLED, None, folders
    shelved = ctx.state.entries.get(skill.name)
    if shelved is not None and _real(shelved.folder) in targets:
        return TIER_SHELVED, shelved.topic, []
    return TIER_LIBRARY, None, []


CLONE_LINK = "clone"  # `link` of a row linked into a library clone, not a vetted copy


def _in_clone(real: Path | str) -> bool:
    """True below the library folder: a link there reaches an unscanned clone."""
    return Path(real).is_relative_to(_real(get_paths().library))


def _clone_linked(skill: Skill, clone: str, tier: str, ctx: _ReportContext) -> bool:
    """Whether the skill's install folder entry or shelf entry points at its clone
    folder (R35: it must point at the vetted copy)."""
    if not clone:
        return False
    target = _real(skill.path)
    if tier == TIER_INSTALLED:
        return target in ctx.installs
    shelved = ctx.state.entries.get(skill.name)
    return (
        tier == TIER_SHELVED and shelved is not None and _real(shelved.folder) == target
    )


def _scan_summary(record: ModelScanRecord | None) -> dict[str, object] | None:
    """The stored model-scan result with its findings, notes and reasons (R43b)."""
    if record is None:
        return None
    reasons = list(dict.fromkeys(record.incomplete_reasons))
    return {
        "verdict": record.verdict,
        "time": record.time,
        "confirmed_at": record.confirmed_at,
        "result_id": result_id(record),
        "commit": record.commit,
        "findings": [_as_text(f) for f in record.findings],
        "notes": [_as_text(n) for n in record.notes],
        "incomplete_reason": ", ".join(reasons) or None,
    }


def _rule_summary(record: RuleScanRecord | None) -> dict[str, object] | None:
    if record is None:
        return None
    return {"passed": record.passed, "version": record.version, "time": record.time}


def _vetted_summary(
    clone: str, name: str, entry: LockEntry | None
) -> dict[str, object]:
    """The vetted copy's state (R43): `ok`, `changed`, `missing` (recorded, folder
    gone) or `none` (no copy recorded); the check needs no `skilljudge` (R32a)."""
    record = entry.vetted if entry else None
    none: dict[str, object] = {"state": "none", "commit": None, "folder": None}
    if record is None:
        return none
    try:
        folder = vetted_path(clone, name)
    except CopyError:
        return none
    return {
        "state": check_vetted_copy(folder, record.sha256),
        "commit": record.commit,
        "folder": str(folder),
    }


def _skill_row(skill: Skill, ctx: _ReportContext) -> dict[str, object]:
    """One skill of the Skills tab (R43, R43b); `list --json` prints these rows."""
    idle, active, approximate = estimate_tokens_marked(skill)
    clone, entry = _lock_entry(ctx, skill)
    tier, shelf, folders = _tier_of(skill, clone, ctx)
    row: dict[str, object] = {
        "name": skill.name,
        "origin": skill.origin,
        "source": skill_repo_name(skill),
        "folder": str(skill.path),
        "tier": tier,
        "shelf": shelf,
        "install_folders": folders,
        "description": skill.description,
        "idle_tokens": idle,
        "active_tokens": active,
        "tokens_approximate": approximate,
        "shadowed": skill.shadowed,
        "link": CLONE_LINK if _clone_linked(skill, clone, tier, ctx) else None,
        "clone": clone or None,
        "vetted": None,
        "scan": None,
        "rule_scan": None,
    }
    if clone:
        row["vetted"] = _vetted_summary(clone, skill.name, entry)
        row["scan"] = _scan_summary(entry.model_scan if entry else None)
        row["rule_scan"] = _rule_summary(entry.rule_scan if entry else None)
    return row


def _matches_query(row: Mapping[str, object], query: str | None) -> bool:
    if not query:
        return True
    needle = query.lower()
    return (
        needle in str(row["name"]).lower()
        or needle in str(row.get("description") or "").lower()
    )


def skills_document(
    query: str | None = None, progress: Progress | None = None
) -> dict[str, object]:
    """`list --json` (R43a): every skill of the three roots, the shadowed ones marked
    (R3, R43c), with the Skills tab's fields. `progress` is told how many rows are
    built."""
    progress = progress or Progress()
    ctx = _report_context()
    progress.update("Listing skill folders")
    skills = sorted(scan_all_marked(), key=lambda s: (s.name, s.shadowed))
    rows: list[dict[str, object]] = []
    for built, skill in enumerate(skills, 1):
        row = _skill_row(skill, ctx)
        if _matches_query(row, query):
            rows.append(row)
        progress.update("Building skill rows", built, len(skills))
    progress.finish()
    return {"skills": rows, "warnings": ctx.warnings}


def _short(value: object) -> str:
    """A value from a skill, a clone or a scanner as one safe line."""
    return scanner_text(str(value))


def _active_text(row: Mapping[str, Any]) -> str:
    """The active cost of a row, `~` before a figure taken from the file's size."""
    return ("~" if row.get("tokens_approximate") else "") + str(row["active_tokens"])


def _skills_text(doc: Mapping[str, Any], query: str | None) -> str:
    rows: list[dict[str, Any]] = doc["skills"]
    if not rows:
        return f"No skills matching '{_short(query)}'." if query else "No skills found."
    width = max(max(len(str(r["name"])) for r in rows), 5)
    head = f"{'SKILL':<{width}}  {'ORIGIN':<11}  {'TIER':<9}  {'IDLE_TK':>7}  {'ACTIVE_TK':>9}"
    lines = ["", head + "  DESCRIPTION", "-" * len(head) + "  " + "-" * 24]
    shared = {
        n for n in (r["name"] for r in rows) if [r["name"] for r in rows].count(n) > 1
    }
    for r in rows:
        desc = _short(r["description"] or "(no description)")
        desc = desc if len(desc) <= 72 else desc[:69] + "..."
        lines.append(
            f"{r['name']:<{width}}  {r['origin']:<11}  {r['tier']:<9}  "
            f"{r['idle_tokens']:>7}  {_active_text(r):>9}  {desc}"
        )
        if r["link"]:
            lines.append(
                "  ↳ linked to its clone, not a vetted copy (see `skillm doctor`)"
            )
        if r["name"] in shared:
            mark = " (shadowed)" if r["shadowed"] else ""
            lines.append(f"  ↳ --from {_short(r['source'])}{mark}")
    lines += ["", f"Total: {len(rows)} skill(s)"]
    lines.append("  Install: skillm install <skill>    Info: skillm info <skill>")
    return "\n".join(lines)


# list --installed (R21, R21a)


def _installed_row(
    scope: str, entry: Path, topics: Mapping[str, str]
) -> dict[str, object] | None:
    """One entry of an install folder, or None when it is no skill (R21): a link whose
    target is missing is a broken row with cost 0 (R21a); a generated topic shelf is
    one row of kind `shelf` (R21)."""
    link = _is_link(entry)
    real = Path(_real(entry))
    row: dict[str, object] = {
        "scope": scope,
        "kind": "skill",
        "name": entry.name,
        "tier": TIER_INSTALLED,
        "shelf": None,
        "install_folders": [str(entry.parent)],
        "real_folder": not link,
        "link": None,
        "broken": False,
        "origin": "own",
        "folder": None,
        "description": None,
        "idle_tokens": 0,
        "listing_tokens": 0,
        "active_tokens": 0,
    }
    if not real.is_dir():
        return {**row, "broken": True} if link else None
    skill = find_skill(real)
    if skill is None:
        return None
    idle, active = estimate_tokens(skill)
    topic = topics.get(entry.name)
    return {
        **row,
        "link": CLONE_LINK if link and _in_clone(real) else None,
        "kind": "shelf" if topic else "skill",
        "tier": None if topic else TIER_INSTALLED,
        "shelf": topic,
        "origin": _origin_of(real),
        "folder": str(real),
        "description": skill.description,
        "idle_tokens": idle,
        "listing_tokens": idle,
        "active_tokens": active,
    }


def _scope_rows(scope: str, ctx: _ReportContext) -> list[dict[str, object]]:
    """The skills of one scope's install folders, one row per name (R21)."""
    topics = {f"{SHELF_PREFIX}{t}": t for t in ctx.state.topics()}
    merged: dict[str, dict[str, object]] = {}
    for where, folder in _scope_folders():
        if where != scope:
            continue
        for entry in _folder_entries(folder):
            row = _installed_row(scope, entry, topics)
            if row is None:
                continue
            seen = merged.setdefault(entry.name, row)
            if seen is not row:
                folders: list[str] = seen["install_folders"]  # type: ignore[assignment]
                folders.append(str(folder))
    return list(merged.values())


def _shelved_rows(ctx: _ReportContext) -> list[dict[str, object]]:
    """The skills on a shelf, global only (R11): not in an install folder, so the
    listing holds their name and nothing else (R24). `idle_tokens` stays the idle
    cost (R21, Terms); the name's cost is `listing_tokens`."""
    rows: list[dict[str, object]] = []
    for name, shelved in sorted(ctx.state.entries.items()):
        folder = Path(_real(shelved.folder))
        skill = find_skill(folder) if folder.is_dir() else None
        idle, active = estimate_tokens(skill) if skill else (0, 0)
        rows.append(
            {
                "scope": "global",
                "kind": "skill",
                "name": name,
                "tier": TIER_SHELVED,
                "shelf": shelved.topic,
                "install_folders": [],
                "real_folder": False,
                "link": CLONE_LINK if skill and _in_clone(folder) else None,
                "broken": skill is None,
                "origin": _origin_of(folder),
                "folder": str(folder),
                "description": skill.description if skill else None,
                "idle_tokens": idle,
                "listing_tokens": len(name) // CHARS_PER_TOKEN if skill else 0,
                "active_tokens": active,
            }
        )
    return rows


def installed_document(query: str | None = None) -> dict[str, object]:
    """`list --installed` (R21): per scope, every skill in an install folder, the
    shelved skills and one row per shelf."""
    ctx = _report_context()
    root = find_project_root()
    glob = _scope_rows("global", ctx) + _shelved_rows(ctx)
    project = _scope_rows("project", ctx) if root else []
    rows = [
        r
        for r in sorted(glob, key=lambda r: str(r["name"]))
        + sorted(project, key=lambda r: str(r["name"]))
        if _matches_query(r, query)
    ]
    return {
        "project_root": str(root) if root else None,
        "skills": rows,
        "warnings": ctx.warnings,
    }


def _tier_label(row: Mapping[str, Any]) -> str:
    if row["kind"] == "shelf":
        return "shelf"
    shelf = f" {_short(row['shelf'])}" if row["shelf"] else ""
    return f"{row['tier']}{shelf}" + (" (clone link)" if row["link"] else "")


def _scope_text(label: str, rows: list[dict[str, Any]]) -> list[str]:
    where = "globally" if label == "Global" else "in this project"
    if not rows:
        return [f"{label}:", f"  No skills installed {where}.", ""]
    names = [_short(r["name"]) + (" [broken]" if r["broken"] else "") for r in rows]
    tiers = [_tier_label(r) for r in rows]
    nw, tw = max(len(n) for n in names), max(len(t) for t in tiers + ["TIER"])
    lines = [f"{label}:", ""]
    lines.append(
        f"  {'SKILL':<{nw}}  {'TIER':<{tw}}  {'IDLE_TK':>7}  {'ACTIVE_TK':>9}  FOLDER"
    )
    for name, tier, r in zip(names, tiers, rows, strict=True):
        folder = _short(home_short(Path(r["folder"]))) if r["folder"] else "?"
        lines.append(
            f"  {name:<{nw}}  {tier:<{tw}}  {r['idle_tokens']:>7}  "
            f"{r['active_tokens']:>9}  {folder}"
        )
        if r["install_folders"]:
            folders = ", ".join(
                _short(home_short(Path(f))) for f in r["install_folders"]
            )
            lines.append(f"  {'':<{nw}}  in: {folders}")
    idle = sum(r["idle_tokens"] for r in rows)
    listing = sum(r["listing_tokens"] for r in rows)
    active = sum(r["active_tokens"] for r in rows)
    lines += [
        "",
        f"  {len(rows)} skills, ~{idle} idle / ~{active} active tokens, "
        f"~{listing} in the listing",
        "",
    ]
    return lines


def _installed_text(doc: Mapping[str, Any]) -> str:
    rows: list[dict[str, Any]] = doc["skills"]
    lines = [""]
    if doc["project_root"]:
        lines += [f"Project: {_short(doc['project_root'])}"]
        lines += _scope_text("Project", [r for r in rows if r["scope"] == "project"])
    else:
        lines += [
            "No project root found (run from a git repo to see local installs).",
            "",
        ]
    lines += _scope_text("Global", [r for r in rows if r["scope"] == "global"])
    return "\n".join(lines)


def cmd_list(args: argparse.Namespace) -> int:
    query = getattr(args, "query", None)
    if getattr(args, "installed", False):
        doc = installed_document(query)
        emit_result(doc, _installed_text(doc))
    else:
        doc = skills_document(query)
        emit_result(doc, _skills_text(doc, query))
    return EXIT_OK


# info (R3, R3a, R43b)


def _extra_frontmatter(skill: Skill) -> list[dict[str, str]]:
    return [
        {"key": key, "value": value}
        for key, value in skill.frontmatter.items()
        if key not in ("name", "description") and value
    ]


def skill_info(name: str, from_repo: str | None = None) -> dict[str, object] | CliError:
    """What `info` shows (R43b): the skill the shared-name rule picks, with its tier,
    cost, source and, for a library skill, its stored scan result; the other skills
    of that name are listed apart."""
    picked = pick_skill(name, from_repo)
    if isinstance(picked, CliError):
        return picked
    skill, others = picked
    ctx = _report_context()
    row = _skill_row(skill, ctx)
    row["shadowed"] = False
    row["helpers"] = skill.helpers
    row["frontmatter"] = _extra_frontmatter(skill)
    row["repo_url"] = _repo_url(skill)
    row["repo_origin"] = library_repo_origin(skill)
    also = [
        {
            "from": skill_repo_name(s),
            "origin": s.origin,
            "folder": str(s.path),
            "active_tokens": estimate_tokens(s)[1],
            "shadowed": True,
        }
        for s in sorted(others, key=_skill_priority)
    ]
    return {"name": skill.name, "skill": row, "also": also, "warnings": ctx.warnings}


def _scan_lines(row: Mapping[str, Any]) -> list[str]:
    lines: list[str] = []
    scan = row["scan"]
    if scan:
        confirmed = (
            f", confirmed {scan['confirmed_at']}" if scan["confirmed_at"] else ""
        )
        lines.append(
            f"  Scan:        {_short(scan['verdict'])} on {_short(scan['time'])}"
            f"{_short(confirmed)} (result {_short(scan['result_id'])})"
        )
        if scan["incomplete_reason"]:
            lines.append(f"  Reason:      {_short(scan['incomplete_reason'])}")
        lines += [
            _data_line("    finding", f) for f in scan["findings"][:_FINDINGS_SHOWN]
        ]
        lines += [_data_line("    note", n) for n in scan["notes"][:_FINDINGS_SHOWN]]
    rule = row["rule_scan"]
    if rule:
        verdict = "passed" if rule["passed"] else "refused"
        lines.append(f"  Rule scan:   {verdict} ({_short(rule['version'])})")
    vetted = row["vetted"]
    if vetted:
        commit = f" at {_short(vetted['commit'])}" if vetted["commit"] else ""
        lines.append(f"  Vetted copy: {_short(vetted['state'])}{commit}")
    return lines


def _info_text(doc: Mapping[str, Any]) -> str:
    row: dict[str, Any] = doc["skill"]
    tier = str(row["tier"]) + (
        f" on shelf {_short(row['shelf'])}" if row["shelf"] else ""
    )
    where = ", ".join(_short(home_short(Path(f))) for f in row["install_folders"])
    source = f"{row['origin']} ({_short(row['source'])})"
    if row["repo_origin"]:
        source += f", {_short(row['repo_origin'])}"
    if row["link"]:
        tier += " (linked to its clone, not a vetted copy)"
    lines = ["", f"Name: {_short(doc['name'])}", "", f"  Tier:        {tier}"]
    lines.append(f"  Installed:   {where or 'no'}")
    lines.append(f"  Source:      {source}")
    if row["repo_url"]:
        lines.append(f"  Repo:        {_short(row['repo_url'])}")
    lines.append(f"  Description: {_short(row['description'] or '(no description)')}")
    lines.append(
        f"  Tokens:      ~{row['idle_tokens']} idle / ~{row['active_tokens']} active"
    )
    if row["helpers"]:
        lines.append(f"  Helpers:     {_short(', '.join(row['helpers']))}")
    lines.append(f"  Path:        {_short(home_short(Path(row['folder'])))}")
    lines += _scan_lines(row)
    if row["frontmatter"]:
        lines.append("  Frontmatter:")
        lines += [
            f"    {_short(i['key'])}: {_short(i['value'])}" for i in row["frontmatter"]
        ]
    if doc["also"]:
        lines += ["", f"  Also available ({len(doc['also'])}):"]
        lines += [
            f"    --from {_short(a['from'])}: {a['origin']}, ~{a['active_tokens']} active tokens"
            for a in doc["also"]
        ]
    return "\n".join([*lines, ""])


def cmd_info(args: argparse.Namespace) -> int:
    doc = skill_info(args.skill, args.from_repo)
    if isinstance(doc, CliError):
        return fail(doc)
    emit_result(doc, _info_text(doc))
    return EXIT_OK


# doctor (R22, R22a, R32a, R44)

SEVERITY_PROBLEM = "problem"
SEVERITY_NOTE = "note"


@dataclass(frozen=True)
class DoctorItem:
    """One thing `doctor` reports: a problem (it makes the exit code 1) or a note."""

    severity: str
    group: str
    code: str
    message: str
    skill: str | None = None
    folder: str | None = None
    fix: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "severity": self.severity,
            "group": self.group,
            "code": self.code,
            "message": self.message,
            "skill": self.skill,
            "folder": self.folder,
            "fix": list(self.fix) or None,
        }


DOCTOR_MESSAGE_MAX = 4096  # characters of one doctor message, `[cut]` marking a cut
DOCTOR_SOURCES_SHOWN = 50  # sources a shared-name note names


def _problem(group: str, code: str, message: str, **more: Any) -> DoctorItem:
    text = _clip(message, DOCTOR_MESSAGE_MAX)
    return DoctorItem(SEVERITY_PROBLEM, group, code, text, **more)


def _note_item(group: str, code: str, message: str, **more: Any) -> DoctorItem:
    text = _clip(message, DOCTOR_MESSAGE_MAX)
    return DoctorItem(SEVERITY_NOTE, group, code, text, **more)


def _plain_name(name: str) -> bool:
    """A name a suggested command can take as it is: `remove` and `uninstall` refuse
    git-like and unsafe names, and a leading `-` would read as an option."""
    return (
        safe_folder_name(name) and not _is_git_name(name) and not name.startswith("-")
    )


def _check_frontmatter(raw: list[Skill]) -> list[DoctorItem]:
    items: list[DoctorItem] = []
    for skill in raw:
        where = f"{skill.name} ({_short(skill_repo_name(skill))})"
        if not skill.frontmatter.get("name"):
            items.append(
                _problem(
                    "skills",
                    "missing_name",
                    f"missing name in frontmatter: {where}",
                    skill=skill.name,
                    folder=str(skill.path),
                )
            )
        if not skill.description:
            items.append(
                _problem(
                    "skills",
                    "missing_description",
                    f"missing description: {where}",
                    skill=skill.name,
                    folder=str(skill.path),
                )
            )
    return items


def _link_fix(scope: str, name: str) -> tuple[str, ...]:
    if not _plain_name(name):
        return ()
    if scope == "shelf":
        return ("skillm", "unshelve", name)
    flag = ("--project",) if scope == "project" else ()
    return ("skillm", "uninstall", *flag, name)


def _broken_links(scope: str, folder: Path) -> list[DoctorItem]:
    try:
        entries = sorted(folder.iterdir())
    except OSError:
        return []
    return [
        _problem(
            "links",
            "broken_link",
            f"broken link: {scope}: {_short(home_short(entry))}",
            skill=entry.name,
            folder=str(entry),
            fix=_link_fix(scope, entry.name),
        )
        for entry in entries
        if _is_link(entry) and not entry.exists()
    ]


def _check_links() -> list[DoctorItem]:
    """Broken links in every install folder of the global scope and the project, and
    in the shelf link folder (R22)."""
    items: list[DoctorItem] = []
    for scope, folder in _scope_folders():
        items += _broken_links(scope, folder)
    return items + _broken_links("shelf", get_paths().shelf_links)


def _clone_of(real: str) -> str | None:
    """The clone folder a resolved path lies in, or None outside the library."""
    try:
        parts = Path(real).relative_to(_real(get_paths().library)).parts
    except ValueError:
        return None
    return parts[0] if parts else None


def _clone_link_fix(
    scope: str, name: str, clone: str, state: ShelfState, shared: bool
) -> tuple[str, ...]:
    """The command that replaces a link into a clone with the vetted copy: `shelve`
    for a shelf link, `install` for an install folder; `--from` only for a shared name."""
    if not _plain_name(name):
        return ()
    source = (f"--from={clone}",) if shared else ()
    if scope == "shelf":
        entry = state.entries.get(name)
        if entry is None:
            return ()
        return ("skillm", "shelve", name, "--shelf", entry.topic, *source)
    flag = ("--project",) if scope == "project" else ()
    return ("skillm", "install", *flag, *source, name)


def _link_item(
    scope: str, entry: Path, ctx: _ReportContext, shared: set[str]
) -> DoctorItem | None:
    """A working link that is no skill (R22), or a skill linked into a clone instead
    of its vetted copy (R35)."""
    real = _real(entry)
    where = f"{scope}: {_short(home_short(entry))}"
    if not (Path(real) / "SKILL.md").is_file():
        if scope == "shelf":
            return None
        return _note_item(
            "links",
            "not_a_skill",
            f"not a skill: {where} links to a folder without SKILL.md; remove the link",
            skill=entry.name,
            folder=str(entry),
            fix=_link_fix(scope, entry.name),
        )
    clone = _clone_of(real)
    if clone is None:
        return None
    fix = _clone_link_fix(scope, entry.name, clone, ctx.state, entry.name in shared)
    how = (
        f"; `{fix_text(fix)}` makes a vetted copy, scans the skill first and needs "
        "the owner's yes"
        if fix
        else ""
    )
    return _problem(
        "links",
        "clone_link",
        f"clone link: {where} points into the library clone {_short(clone)}, not at a "
        f"vetted copy, so its files were never scanned{how}",
        skill=entry.name,
        folder=str(entry),
        fix=fix,
    )


def _check_link_targets(ctx: _ReportContext, raw: list[Skill]) -> list[DoctorItem]:
    """Working links in the install folders and the shelf link folder that point into
    a clone or at a folder that is no skill (R22, R35). A real folder is left alone:
    Claude Code keeps its own, such as `synced`, in its skills folder."""
    items: list[DoctorItem] = []
    shared = {name for name, found in _group_by_name(raw).items() if len(found) > 1}
    folders = [*_scope_folders(), ("shelf", get_paths().shelf_links)]
    for scope, folder in folders:
        for entry in _folder_entries(folder):
            if _is_link(entry) and entry.exists():
                item = _link_item(scope, entry, ctx, shared)
                if item is not None:
                    items.append(item)
    return items


def _check_library() -> list[DoctorItem]:
    """Library folders without skills (R22); `remove` is suggested only for a name it
    accepts, so a git-like folder gets no fix."""
    items = [
        _problem("library", "unsafe_library", f"unsafe library: {_short(problem)}")
        for problem in managed_folder_problems()
    ]
    library = get_paths().library
    if items or not library.is_dir():
        return items
    try:
        folders = sorted(library.iterdir())
    except OSError:
        return items
    for folder in folders:
        if (
            folder.is_dir()
            and not scan_tree(folder, max_depth=2)
            and not find_skill(folder)
        ):
            fix = ("skillm", "remove", folder.name) if _plain_name(folder.name) else ()
            items.append(
                _problem(
                    "library",
                    "empty_clone",
                    f"empty library repo: {_short(folder.name)}",
                    folder=str(folder),
                    fix=fix,
                )
            )
    return items


def _unknown_shelves(ctx: _ReportContext) -> list[DoctorItem]:
    """`shelf-*` folders in the global install folders that the shelf state does not
    know, such as the shelves of an old experiment: agents still list them."""
    known = {
        f"{SHELF_PREFIX}{t}" for t in ctx.state.topics() if live_entries(ctx.state, t)
    }
    paths = get_paths()
    items: list[DoctorItem] = []
    for folder in dict.fromkeys((paths.claude_skills, paths.shared_skills)):
        for entry in _folder_entries(folder):
            if entry.name.startswith(SHELF_PREFIX) and entry.name not in known:
                items.append(
                    _note_item(
                        "shelves",
                        "unknown_shelf",
                        f"{_short(home_short(entry))} looks like a topic shelf, but the "
                        "shelf state does not know it; agents still list it (an old "
                        "experiment shelf can go to the trash with trash-put)",
                        skill=entry.name,
                        folder=str(entry),
                    )
                )
    return items


def _check_shelves(ctx: _ReportContext) -> list[DoctorItem]:
    """Shelf entries whose folder is missing and shelf descriptions over the limit
    (R16, R22), and shelves the state does not know."""
    if not ctx.state_ok:
        return []
    items: list[DoctorItem] = []
    for name, entry in sorted(ctx.state.entries.items()):
        if not os.path.isdir(entry.folder):
            fix = ("skillm", "unshelve", name) if _plain_name(name) else ()
            items.append(
                _problem(
                    "shelves",
                    "shelf_entry_missing",
                    f"shelf '{entry.topic}' lists {name}, whose folder is missing: "
                    f"{_short(home_short(Path(entry.folder)))}",
                    skill=name,
                    folder=entry.folder,
                    fix=fix,
                )
            )
    for topic in ctx.state.topics():
        live = live_entries(ctx.state, topic)
        for form in (SHELF_FORM_SHARED, SHELF_FORM_CLAUDE):
            length = (
                len(shelf_description(form, ctx.state.lead(topic), live)) if live else 0
            )
            if length > SHELF_DESCRIPTION_LIMIT:
                items.append(
                    _problem(
                        "shelves",
                        "shelf_too_long",
                        f"the {form} form of shelf '{topic}' has a description of "
                        f"{length} characters, over the {SHELF_DESCRIPTION_LIMIT} limit",
                    )
                )
    return items + _unknown_shelves(ctx)


def _stray_vetted(label: str, path: Path) -> DoctorItem:
    return _problem(
        "vetted",
        "stray_vetted_entry",
        f"vetted/{_short(label)} is not a vetted copy (a stray file or link); "
        "`skillm remove` refuses the clone while it is there, so move it away by hand",
        folder=str(path),
    )


def _scan_vetted_clone(
    top: "_Dir", clone: str, copies: list[tuple[str, str]], items: list[DoctorItem]
) -> None:
    root = get_paths().vetted
    if not stat.S_ISDIR(top.stat(clone).st_mode):
        items.append(_stray_vetted(clone, root / clone))
        return
    with top.sub(clone) as clone_dir:
        for name in clone_dir.names():
            if stat.S_ISDIR(clone_dir.stat(name).st_mode):
                copies.append((clone, name))
            else:
                items.append(_stray_vetted(f"{clone}/{name}", root / clone / name))


def _vetted_tree() -> tuple[list[tuple[str, str]], list[DoctorItem]]:
    """(clone, skill) of every folder two levels below the vetted folder, and an item
    for each entry that is no folder. Nothing is followed: a link is a stray entry."""
    copies: list[tuple[str, str]] = []
    items: list[DoctorItem] = []
    try:
        top = _open_vetted_root(create=False)
        if top is None:
            return copies, items
        with top:
            for clone in top.names():
                if not clone.startswith(
                    "."
                ):  # `.tmp`: work folders of a copy in flight
                    _scan_vetted_clone(top, clone, copies, items)
    except (CopyError, OSError) as exc:
        items.append(_problem("vetted", "vetted_unreadable", f"vetted: {_short(exc)}"))
    return copies, items


def _shelved_fix(
    clone: str, skill: str, folder: Path, state: ShelfState
) -> tuple[str, ...]:
    """The command that shelves a shelved skill's vetted copy again on its topic, or
    () when the skill is not shelved from this copy or a name is not plain."""
    if not (_plain_name(clone) and _plain_name(skill)):
        return ()
    entry = state.entries.get(skill)
    if entry is not None and _same_folder(entry.folder, folder):
        return ("skillm", "shelve", skill, "--shelf", entry.topic, f"--from={clone}")
    return ()


def _vetted_fix(
    clone: str, skill: str, folder: Path, state: ShelfState
) -> tuple[str, ...]:
    """The command that makes a vetted copy again at its tier: a shelved skill is
    shelved again on its topic, since `install` would take it off its shelf (R11d)."""
    if not (_plain_name(clone) and _plain_name(skill)):
        return ()
    return _shelved_fix(clone, skill, folder, state) or (
        "skillm",
        "install",
        f"--from={clone}",
        skill,
    )


def _vetted_state_item(
    key: str, entry: LockEntry, shelves: ShelfState
) -> DoctorItem | None:
    """R32a: a recorded vetted copy that fails its hash check, or is gone."""
    clone, _, skill = key.partition("/")
    try:
        folder = vetted_path(clone, skill)
    except CopyError:
        return None
    assert entry.vetted is not None
    state = check_vetted_copy(folder, entry.vetted.sha256)
    if state == "ok":
        return None
    fix = _vetted_fix(clone, skill, folder, shelves)
    what = "is missing" if state == "missing" else "no longer matches its recorded hash"
    return _problem(
        "vetted",
        f"vetted_{state}",
        f"the vetted copy of {_short(skill)} ({_short(clone)}) {what}; reinstall it",
        skill=skill,
        folder=str(folder),
        fix=fix,
    )


def _orphan_item(
    clone: str, skill: str, entry: LockEntry | None, linked: bool
) -> DoctorItem | None:
    """A vetted copy the lock file does not record, or that nothing links to (R9a)."""
    folder = get_paths().vetted / clone / skill
    label = f"{_short(skill)} ({_short(clone)})"
    if entry is None or entry.vetted is None:
        if linked:
            return _problem(
                "vetted",
                "vetted_unrecorded",
                f"the vetted copy of {label} is linked but the lock file has no hash "
                "for it, so it cannot be checked",
                skill=skill,
                folder=str(folder),
            )
        reason = "the lock file has no record of it"
    elif not linked:
        reason = "nothing links to it"
    else:
        return None
    return _note_item(
        "vetted",
        "orphan_vetted",
        f"orphan vetted copy of {label}: {reason}",
        skill=skill,
        folder=str(folder),
    )


def _check_vetted(ctx: _ReportContext) -> list[DoctorItem]:
    copies, items = _vetted_tree()
    if not ctx.lock_ok:
        return items
    for key, entry in sorted(ctx.lock.skills.items()):
        if entry.vetted is not None and (
            item := _vetted_state_item(key, entry, ctx.state)
        ):
            items.append(item)
    linked = set(ctx.installs) | {_real(e.folder) for e in ctx.state.entries.values()}
    for clone, skill in copies:
        entry = ctx.lock.skills.get(f"{clone}/{skill}")
        folder = get_paths().vetted / clone / skill
        if orphan := _orphan_item(clone, skill, entry, _real(folder) in linked):
            items.append(orphan)
    return items


def _check_shared_names(raw: list[Skill]) -> list[DoctorItem]:
    """Skills that share a name are notes (R22)."""
    items: list[DoctorItem] = []
    for name, copies in sorted(_group_by_name(raw).items()):
        if len(copies) > 1:
            names = [_short(skill_repo_name(s)) for s in copies[:DOCTOR_SOURCES_SHOWN]]
            if len(copies) > DOCTOR_SOURCES_SHOWN:
                names.append(f"{len(copies) - DOCTOR_SOURCES_SHOWN} more")
            repos = ", ".join(names)
            items.append(
                _note_item(
                    "duplicates",
                    "shared_name",
                    f"shared name: {name} in {repos}; {_PICKED_NOTE}",
                    skill=name,
                )
            )
    return items


def _check_leftovers() -> list[DoctorItem]:
    """Skills in harness folders `skillm` no longer writes (R22a), as notes."""
    return [
        _note_item(
            "leftovers",
            "leftover",
            f"leftover in the {left.harness} folder: {_short(home_short(left.entry))}",
            skill=left.name,
            folder=str(left.entry),
        )
        for left in find_leftovers()
    ]


def doctor_items() -> list[DoctorItem]:
    """Everything `doctor` reports (R22, R22a, R32a), grouped by the order of its
    checks; each check reads files only, and none needs `skilljudge`."""
    raw = _scan_all_raw()
    ctx = _report_context()
    items = [_problem("state", "unreadable_state", w) for w in ctx.warnings]
    items += _check_frontmatter(raw) + _check_links() + _check_link_targets(ctx, raw)
    items += _check_library()
    items += _check_shelves(ctx) + _check_vetted(ctx)
    items += _check_shared_names(raw) + _check_leftovers()
    return items


def doctor_document(items: Sequence[DoctorItem]) -> dict[str, object]:
    """`doctor --json` (R44): the checks, with the counts of problems and notes."""
    problems = sum(1 for i in items if i.severity == SEVERITY_PROBLEM)
    return {
        "checks": [i.as_dict() for i in items],
        "problems": problems,
        "notes": len(items) - problems,
    }


def fix_text(argv: Sequence[str]) -> str:
    """A doctor fix as the owner is shown it: the one shell-quoted line `render_command`
    makes, else the argument list as JSON (no line is safe to paste then)."""
    command = render_command(argv)
    if command is not None:
        return command
    return "arguments " + json.dumps(list(argv), ensure_ascii=True)


def _item_line(item: Mapping[str, Any]) -> str:
    line = f"  [{item['group']}] {_short(item['message'])}"
    return line + (f"  fix: {fix_text(item['fix'])}" if item["fix"] else "")


def _doctor_text(doc: Mapping[str, Any]) -> str:
    items: list[dict[str, Any]] = doc["checks"]
    problems = [i for i in items if i["severity"] == SEVERITY_PROBLEM]
    notes = [i for i in items if i["severity"] == SEVERITY_NOTE]
    lines = [""]
    if problems:
        lines += [f"{len(problems)} problem(s):", ""] + [
            _item_line(i) for i in problems
        ]
    else:
        lines.append("No problems found.")
    if notes:
        lines += ["", f"Notes ({len(notes)}, they do not change the exit code):", ""]
        lines += [_item_line(i) for i in notes]
    return "\n".join([*lines, ""])


def cmd_doctor(_args: argparse.Namespace) -> int:
    doc = doctor_document(doctor_items())
    emit_result(doc, _doctor_text(doc))
    problems = int(doc["problems"])  # type: ignore[call-overload]
    if not problems:
        return EXIT_OK
    return fail(
        CliError(
            KIND_ISSUES_FOUND,
            f"doctor found {problems} problem(s)",
            hint="Each problem with a fix names it; run it, then repeat `skillm doctor`",
            context={"problems": problems, "notes": doc["notes"]},
        )
    )


# Output schemas and metadata

_NULL_STR: dict[str, object] = {"type": ["string", "null"]}
_VETTED_SCHEMA: dict[str, object] = {
    "type": ["object", "null"],
    "required": ["state", "commit", "folder"],
    "properties": {
        "state": {"type": "string", "enum": ["ok", "changed", "missing", "none"]},
        "commit": _NULL_STR,
        "folder": _NULL_STR,
    },
}
_SCAN_SCHEMA: dict[str, object] = {
    "type": ["object", "null"],
    "required": [
        "verdict",
        "time",
        "confirmed_at",
        "result_id",
        "commit",
        "findings",
        "notes",
        "incomplete_reason",
    ],
    "properties": {
        "verdict": {"type": "string"},
        "time": {"type": "string"},
        "confirmed_at": _NULL_STR,
        "result_id": {"type": "string"},
        "commit": _NULL_STR,
        "findings": {"type": "array", "items": {"type": "string"}},
        "notes": {"type": "array", "items": {"type": "string"}},
        "incomplete_reason": _NULL_STR,
    },
}
_RULE_SCAN_SCHEMA: dict[str, object] = {
    "type": ["object", "null"],
    "required": ["passed", "version", "time"],
    "properties": {
        "passed": {"type": "boolean"},
        "version": {"type": "string"},
        "time": {"type": "string"},
    },
}
# The fields every row has, of `list` and of `list --installed` alike (O4d).
_ROW_REQUIRED = [
    "name",
    "origin",
    "folder",
    "tier",
    "shelf",
    "install_folders",
    "link",
    "description",
    "idle_tokens",
    "active_tokens",
]
_SKILL_ROW_PROPERTIES: dict[str, object] = {
    "name": {"type": "string"},
    "origin": {"type": "string", "enum": ["own", "third-party", "project"]},
    "source": {"type": "string"},
    "folder": _NULL_STR,
    "tier": {
        "type": ["string", "null"],
        "enum": [TIER_INSTALLED, TIER_SHELVED, TIER_LIBRARY, None],
    },
    "shelf": _NULL_STR,
    "install_folders": {"type": "array", "items": {"type": "string"}},
    "description": _NULL_STR,
    "idle_tokens": {"type": "integer"},
    "listing_tokens": {"type": "integer"},
    "active_tokens": {"type": "integer"},
    "tokens_approximate": {"type": "boolean"},
    "shadowed": {"type": "boolean"},
    "link": {"type": ["string", "null"], "enum": [CLONE_LINK, None]},
    "clone": _NULL_STR,
    "vetted": _VETTED_SCHEMA,
    "scan": _SCAN_SCHEMA,
    "rule_scan": _RULE_SCAN_SCHEMA,
    "scope": {"type": "string", "enum": ["global", "project"]},
    "kind": {"type": "string", "enum": ["skill", "shelf"]},
    "real_folder": {"type": "boolean"},
    "broken": {"type": "boolean"},
}
_LIST_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["skills", "warnings"],
    "properties": {
        "project_root": _NULL_STR,
        "skills": {
            "type": "array",
            "items": {
                "type": "object",
                "required": _ROW_REQUIRED,
                "properties": _SKILL_ROW_PROPERTIES,
            },
        },
        "warnings": {"type": "array", "items": {"type": "string"}},
    },
}
_INFO_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["name", "skill", "also", "warnings"],
    "properties": {
        "name": {"type": "string"},
        "skill": {
            "type": "object",
            "required": _ROW_REQUIRED,
            "properties": {
                **_SKILL_ROW_PROPERTIES,
                "helpers": {"type": "array", "items": {"type": "string"}},
                "frontmatter": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["key", "value"],
                        "properties": {
                            "key": {"type": "string"},
                            "value": {"type": "string"},
                        },
                    },
                },
                "repo_url": _NULL_STR,
                "repo_origin": _NULL_STR,
            },
        },
        "also": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["from", "origin", "folder", "active_tokens", "shadowed"],
                "properties": {
                    "from": {"type": "string"},
                    "origin": {"type": "string"},
                    "folder": {"type": "string"},
                    "active_tokens": {"type": "integer"},
                    "shadowed": {"type": "boolean"},
                },
            },
        },
        "warnings": {"type": "array", "items": {"type": "string"}},
    },
}
_DOCTOR_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["checks", "problems", "notes"],
    "properties": {
        "checks": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["severity", "group", "code", "message"],
                "properties": {
                    "severity": {"type": "string", "enum": ["problem", "note"]},
                    "group": {"type": "string"},
                    "code": {"type": "string"},
                    "message": {"type": "string"},
                    "skill": _NULL_STR,
                    "folder": _NULL_STR,
                    "fix": {"type": ["array", "null"], "items": {"type": "string"}},
                },
            },
        },
        "problems": {"type": "integer"},
        "notes": {"type": "integer"},
    },
}
register_command_meta(
    "path",
    CommandMeta(
        effects="read_only",
        output={
            "type": "object",
            "required": ["name", "path", "origin"],
            "properties": {
                "name": {"type": "string"},
                "path": {"type": "string"},
                "origin": {"type": "string", "enum": ["own", "third-party", "project"]},
            },
        },
        output_description=(
            "The folder that holds the skill's SKILL.md. Its result is one line of text, "
            "so it prints that line also when stdout is not a terminal (O2c); --json "
            "prints this object instead. A "
            "failure writes the error object on stderr and nothing on stdout; its "
            "`kind` is not_found (unknown name), not_installed (a library skill with no "
            "vetted copy), scan_blocked, scan_flagged (a stored warn or incomplete "
            "result the owner has not confirmed), vetted_changed (the vetted copy fails "
            "its hash check), vetted_missing (the recorded vetted copy is gone) or "
            "operation_failed (the lock file cannot be read). It "
            "never runs a scan."
        ),
        exit_codes={"1": "failure: the error `kind` gives the cause"},
        format_defaults=TEXT_FORMAT_DEFAULTS,
    ),
)
register_command_meta(
    "list",
    CommandMeta(
        effects="read_only",
        output=_LIST_SCHEMA,
        output_description=(
            "Every skill with its tier, shelf, install folders, cost and, for a library "
            "skill, its clone, vetted copy state and last scan result with findings, "
            "notes and incomplete_reason; a shadowed skill is marked. With --installed "
            "the rows are the entries of the install folders per `scope`, the shelved "
            "skills and one row of kind `shelf` per shelf; a link whose target is "
            "missing has `broken` true and cost 0. idle_tokens is the idle cost of every "
            "row; with --installed `listing_tokens` is the cost at the current tier: "
            "the idle cost when installed, the name's cost when shelved."
        ),
    ),
)
register_command_meta(
    "info",
    CommandMeta(
        effects="read_only",
        output=_INFO_SCHEMA,
        output_description=(
            "The skill the shared-name rule picks, with the fields of a `list` row plus "
            "its helpers, extra frontmatter and repository; `also` lists the others of "
            "that name."
        ),
        exit_codes={"1": "failure: no skill of that name (or none in --from)"},
    ),
)
register_command_meta(
    "doctor",
    CommandMeta(
        effects="read_only",
        output=_DOCTOR_SCHEMA,
        output_description=(
            "Written also when problems are found: the call then exits 1 with the "
            "error kind issues_found. Notes do not change the exit code; `fix` is the "
            "command that repairs an item, when one exists."
        ),
        exit_codes={"1": "failure: at least one problem found"},
    ),
)


# --- Skill listings (R24c, R28) ---
# What each harness loads of the owner's skills, read from the listing text it logged
# in its newest session: Claude Code's skill_listing attachment, Codex's "Available
# skills" catalog, Antigravity's "Available skills:" list in its conversation database.
# Only the newest file that holds a listing is read, never the whole history, and
# nothing else is taken from these files.

LISTING_CHARS_PER_PERCENT = 30_000  # R24c: characters of listing per 1 % of the share
LISTING_DEFAULT_FRACTION = 0.01  # R24c: the share when the setting is unset
LISTING_SETTING = "skillListingBudgetFraction"
LISTING_NEAR_BUDGET = 0.9  # from this share of the budget the line warns (R24c)
LISTING_WALK_LIMIT = 40  # session files tried, newest first, before giving up
CC_LISTING_TYPE = "skill_listing"
CX_LISTING_HEADING = "### Available skills"
CX_LISTING_LINES = 30  # the catalog sits in the first lines of a session
AG_LISTING_MARKER = "Available skills:"
LISTING_HARNESSES = (
    ("claude", "Claude Code"),
    ("codex", "Codex"),
    ("antigravity", "Antigravity"),
)
_CC_ENTRY_RE = re.compile(r"^- (?P<name>\S+?):(?: |$)", re.MULTILINE)
_AG_ENTRY_RE = re.compile(r"^- (?P<name>\S+) \(", re.MULTILINE)


@dataclass(frozen=True)
class ListingEntry:
    """One skill's entry in a logged listing: its name and its size in characters."""

    name: str
    chars: int


@dataclass(frozen=True)
class LoggedListing:
    """A harness's listing as the newest session that holds one logged it."""

    entries: list[ListingEntry]
    other_chars: int  # text that is no entry: the heading, an introduction
    session: str
    when: datetime | None


@dataclass(frozen=True)
class ListingRead:
    """What reading one harness gave: its listing, or why there is none."""

    listing: LoggedListing | None
    message: str | None = None  # no session yet, no listing found, files skipped


def _split_entries(
    text: str, entry_re: re.Pattern[str]
) -> tuple[list[ListingEntry], int]:
    """The entries of `text` and the characters before the first one."""
    starts = list(entry_re.finditer(text))
    if not starts:
        return [], len(text)
    ends = [m.start() for m in starts[1:]] + [len(text)]
    entries = [
        ListingEntry(m.group("name"), end - m.start()) for m, end in zip(starts, ends)
    ]
    return entries, starts[0].start()


def _claude_listing_lines(path: Path) -> tuple[list[str], str, datetime | None]:
    """The newest initial listing of a transcript and the additions after it, with the
    session id and the time of the initial one."""
    parts: list[str] = []
    session, when = path.stem, None
    with open(path, encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            if CC_LISTING_TYPE not in raw:
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            attachment = obj.get("attachment") if isinstance(obj, dict) else None
            if not isinstance(attachment, dict):
                continue
            content = attachment.get("content")
            if attachment.get("type") != CC_LISTING_TYPE or not isinstance(
                content, str
            ):
                continue
            if attachment.get("isInitial") is True or not parts:
                parts, when = [], _parse_time(obj.get(EVENT_TIME_KEY))
                session = str(obj.get(CC_SESSION_ID_KEY) or path.stem)
            parts.append(content)
    return parts, session, when


# One parsed transcript per path, valid while its size and modification time stay: a
# live session's transcript can be large, and the page reads it on every load and
# refresh (R24c). Kept in memory for the server's life, never on disk.
_CLAUDE_LISTING_CACHE: dict[str, tuple[int, int, LoggedListing | None]] = {}


def read_claude_listing(path: Path) -> LoggedListing | None:
    """R24c: Claude Code's skill listing in one transcript, None when it holds none."""
    info = os.stat(path)
    key = str(path)
    cached = _CLAUDE_LISTING_CACHE.get(key)
    if cached is not None and cached[:2] == (info.st_size, info.st_mtime_ns):
        return cached[2]
    parts, session, when = _claude_listing_lines(path)
    listing = None
    if parts:
        entries: list[ListingEntry] = []
        other = 0
        for content in parts:
            found, before = _split_entries(content, _CC_ENTRY_RE)
            entries += found
            other += before
        listing = LoggedListing(entries, other, session, when)
    _CLAUDE_LISTING_CACHE[key] = (info.st_size, info.st_mtime_ns, listing)
    return listing


def _codex_catalog(obj: object) -> str | None:
    """The catalog of one session line: from its heading to the next `### `.

    Codex's skill instructions quote the heading in running text before the real
    catalog, so only a heading followed at once by an entry line counts."""
    payload = obj.get(CX_PAYLOAD_KEY, obj) if isinstance(obj, dict) else None
    content = payload.get(CX_CONTENT_KEY) if isinstance(payload, dict) else None
    for item in content if isinstance(content, list) else []:
        text = item.get(CX_TEXT_KEY) if isinstance(item, dict) else None
        if not isinstance(text, str):
            continue
        start = text.find(CX_LISTING_HEADING + "\n- ")
        if start >= 0:
            rest = text[start:]
            end = rest.find("\n### ", len(CX_LISTING_HEADING))
            return rest if end < 0 else rest[: end + 1]
    return None


def read_codex_listing(path: Path) -> LoggedListing | None:
    """R24c: Codex's catalog of available skills in the first lines of one session."""
    with closing(_codex_lines(path)) as lines:
        for raw in itertools.islice(lines, CX_LISTING_LINES):
            if CX_LISTING_HEADING not in raw:
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            catalog = _codex_catalog(obj)
            if catalog is None:
                continue
            entries, other = _split_entries(catalog, _CC_ENTRY_RE)
            when = (
                _parse_time(obj.get(EVENT_TIME_KEY)) if isinstance(obj, dict) else None
            )
            session = path.name.removesuffix(".zst").removesuffix(".jsonl")
            return LoggedListing(entries, other, session, when)
    return None


def _antigravity_list(data: bytes) -> str:
    """The list that follows `Available skills:` in one row: the lines that start with
    `- `, each cut at the first control character (the row is binary around its text)."""
    text = data.decode("utf-8", errors="replace")
    start = text.find(AG_LISTING_MARKER)
    if start < 0:
        return ""
    lines: list[str] = []
    for line in text[start + len(AG_LISTING_MARKER) :].split("\n"):
        cut = re.search(r"[\x00-\x08\x0b-\x1f]", line)
        line = line[: cut.start()] if cut else line
        if line.startswith("- "):
            lines.append(line + "\n")
        elif lines or line.strip():
            break
        if cut:
            break
    return "".join(lines)


def _antigravity_newest_row(path: Path) -> tuple[Any, ...] | None:
    """The newest `gen_metadata` row that holds the marker, read from a private copy.

    The app keeps the database open in WAL mode, and a newest row can live only in the
    `-wal` file, which a read of the original in `immutable` mode ignores. So the
    database and its `-wal` file are copied (plain reads: no lock, nothing written to
    the original, R28) into a folder only this process can enter, the copy is opened
    read-only, and the folder is deleted after."""
    marker = AG_LISTING_MARKER.encode()
    sql = "SELECT data FROM gen_metadata WHERE instr(data, ?) > 0"
    with tempfile.TemporaryDirectory(prefix="skillm-antigravity-") as work:
        copy = Path(work) / path.name
        wal = path.with_name(path.name + "-wal")
        try:  # the log first: a checkpoint between the two copies then only repeats it
            shutil.copyfile(wal, copy.with_name(copy.name + "-wal"))
        except FileNotFoundError:
            pass  # no log, or the app folded it into the database and removed it
        shutil.copyfile(path, copy)
        connection = sqlite3.connect(f"file:{quote(str(copy))}?mode=ro", uri=True)
        try:
            try:
                row = connection.execute(
                    sql + " ORDER BY rowid DESC LIMIT 1", (marker,)
                )
            except sqlite3.OperationalError:
                row = connection.execute(sql + " LIMIT 1", (marker,))
            return row.fetchone()
        finally:
            connection.close()


# One result per conversation database: its listing, or None when it holds none. Valid
# while the size and modification time of the database and of its `-wal` file (absent
# or present) stay, so a walk back over files without a listing copies none of them
# again. Kept in memory for the server's life, never on disk (R24c).
_AntigravityStamp = tuple[tuple[int, int], tuple[int, int] | None]
_ANTIGRAVITY_LISTING_CACHE: dict[
    str, tuple[_AntigravityStamp, LoggedListing | None]
] = {}


def _file_stamp(path: Path) -> tuple[int, int] | None:
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None
    return info.st_size, info.st_mtime_ns


def _read_antigravity_copy(path: Path) -> LoggedListing | None:
    found = _antigravity_newest_row(path)
    if not found or not isinstance(found[0], bytes | str):
        return None
    data = found[0] if isinstance(found[0], bytes) else found[0].encode()
    entries, _ = _split_entries(_antigravity_list(data), _AG_ENTRY_RE)
    if not entries:
        return None
    modified = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    return LoggedListing(entries, len(AG_LISTING_MARKER) + 1, path.stem, modified)


def read_antigravity_listing(path: Path) -> LoggedListing | None:
    """R24c, R28: the list of available skills in one conversation database, from a
    private copy of it (see `_antigravity_newest_row`); only the newest row that holds
    it is read, and a database whose files did not change is not copied again."""
    db_stamp = _file_stamp(path)
    if db_stamp is None:
        raise FileNotFoundError(f"{path} is gone")
    stamp = (db_stamp, _file_stamp(path.with_name(path.name + "-wal")))
    cached = _ANTIGRAVITY_LISTING_CACHE.get(str(path))
    if cached is not None and cached[0] == stamp:
        return cached[1]
    listing = _read_antigravity_copy(path)
    _ANTIGRAVITY_LISTING_CACHE[str(path)] = (stamp, listing)
    return listing


def _listing_files(harness: str) -> list[_SessionFile]:
    paths = get_paths()
    if harness == "claude":
        files = _session_files(paths.claude_config, ("projects/*/*.jsonl",))
    elif harness == "codex":
        files = _session_files(paths.codex_home, CODEX_SESSION_GLOBS)
    else:
        files = _session_files(paths.antigravity_conversations, ("*.db",))
    return sorted(files, key=lambda f: f.mtime_ns, reverse=True)


_LISTING_READERS: dict[str, Callable[[Path], LoggedListing | None]] = {
    "claude": read_claude_listing,
    "codex": read_codex_listing,
    "antigravity": read_antigravity_listing,
}


def read_harness_listing(harness: str) -> ListingRead:
    """The listing of the newest session file that holds one, walking back by
    modification time; a file that cannot be read is skipped and said so."""
    files = _listing_files(harness)
    if not files:
        return ListingRead(None, "no session yet; open it once, then refresh")
    skipped = 0
    tried = files[:LISTING_WALK_LIMIT]
    for file in tried:
        try:
            found = _LISTING_READERS[harness](file.path)
        except (OSError, EOFError, ValueError, sqlite3.Error):
            skipped += 1
            continue
        if found is None:
            continue
        if found.when is None:
            found = replace(found, when=file.modified)
        note = f"{skipped} unreadable file(s) skipped" if skipped else None
        return ListingRead(found, note)
    why = f"no skill listing in its newest {len(tried)} session file(s)"
    if skipped:
        why += f"; {skipped} could not be read"
    return ListingRead(None, why)


def read_listings() -> dict[str, ListingRead]:
    """Every harness's listing, read now (R24c)."""
    return {key: read_harness_listing(key) for key, _ in LISTING_HARNESSES}


def _budget_fraction() -> tuple[float, str | None]:
    """The share of the context the listing may use, from Claude Code's user settings
    (R24c, R28: only this key is read), and a note when the setting is unusable."""
    data, problem = read_untrusted_json(get_paths().claude_config / "settings.json")
    if problem:
        return LISTING_DEFAULT_FRACTION, f"{problem}; the default budget of 1 % is used"
    value = data.get(LISTING_SETTING) if isinstance(data, dict) else None
    if value is None:
        return LISTING_DEFAULT_FRACTION, None
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0 < value <= 1
    ):
        return LISTING_DEFAULT_FRACTION, (
            f"{LISTING_SETTING} is not a share between 0 and 1; the default budget "
            "of 1 % is used"
        )
    return float(value), None


def _managed_names(rows: Sequence[Mapping[str, Any]], harness: str) -> set[str]:
    """The skills `skillm` installed into the folder `harness` reads (R24c)."""
    paths = get_paths()
    folder = str(paths.claude_skills if harness == "claude" else paths.shared_skills)
    return {
        r["name"]
        for r in rows
        if r["tier"] == TIER_INSTALLED and folder in r["install_folders"]
    }


def _listing_line(
    harness: str, label: str, read: ListingRead, managed: set[str]
) -> dict[str, object]:
    line: dict[str, object] = {
        "harness": harness,
        "name": label,
        "message": read.message,
    }
    found = read.listing
    if found is None:
        return {**line, "state": "none"}
    groups = {"installed": [0, 0], "shelves": [0, 0], "other": [0, found.other_chars]}
    for entry in found.entries:
        if entry.name in managed:
            kind = "installed"
        elif entry.name.startswith(SHELF_PREFIX):
            kind = "shelves"
        else:
            kind = "other"
        groups[kind][0] += 1
        groups[kind][1] += entry.chars
    chars = sum(c for _, c in groups.values())
    line.update(
        state="ok",
        session=found.session,
        time=found.when.isoformat() if found.when else None,
        entries=len(found.entries),
        chars=chars,
        tokens=chars // CHARS_PER_TOKEN,
        **{
            key: {"entries": n, "tokens": c // CHARS_PER_TOKEN}
            for key, (n, c) in groups.items()
        },
    )
    return line


def listing_document(
    rows: Sequence[Mapping[str, Any]], reads: Mapping[str, ListingRead]
) -> dict[str, object]:
    """The listing lines of R24c, one per harness, in estimated tokens; Claude Code's
    also against its budget."""
    lines = [
        _listing_line(key, label, reads[key], _managed_names(rows, key))
        for key, label in LISTING_HARNESSES
        if key in reads
    ]
    fraction, note = _budget_fraction()
    budget_chars = int(LISTING_CHARS_PER_PERCENT * fraction * 100)
    for line in lines:
        if line["harness"] != "claude":
            continue
        line["budget_tokens"] = budget_chars // CHARS_PER_TOKEN
        line["budget_percent"] = round(fraction * 100, 3)
        chars = line.get("chars")
        used = chars if isinstance(chars, int) else 0
        line["over_budget"] = used > budget_chars
        line["near_budget"] = used >= LISTING_NEAR_BUDGET * budget_chars
    return {"lines": lines, "note": note}


# --- Dashboard ---
# The page server (R23, R23b) and every change the Review tab can make (R24 to R24h,
# R45). The logic is here and in the install, shelf and scan-gate functions it calls;
# the page (further down) only shows what these return and posts the owner's clicks, so
# the tests cover the behavior without a browser. A click counts as the owner's yes
# (R46): it runs the same gate as `install --yes`, and a refusal comes back as data.

DASHBOARD_TOKEN_HEADER = "X-Skillm-Token"
DASHBOARD_JSON_CSP = "default-src 'none'; frame-ancestors 'none'"
DASHBOARD_BODY_MAX = 64 * 1024  # a request body over this is refused
DASHBOARD_NOTE_MAX = 2000
DASHBOARD_HINT_MAX = 300
DASHBOARD_TEXT_MAX = 256 * 1024  # the most of a SKILL.md the page shows
DASHBOARD_DESCRIPTION_MAX = 4096  # characters of a description in a row
DASHBOARD_MAX_CONNECTIONS = 16  # open connections at once; more are closed at once
DASHBOARD_REQUEST_SECONDS = 10.0  # the whole time for a request's headers and body
DASHBOARD_FORCE_SECONDS = 30.0  # Ctrl+C presses force an exit only after this long
TIERS = (TIER_INSTALLED, TIER_SHELVED, TIER_LIBRARY)
_RESULT_ID_RE = re.compile(r"^[0-9a-f]{12}$")
_TEXT_ID_RE = re.compile(r"^(rule-)?[0-9a-f]{12}$")  # a result id, or a rule refusal

# What one click came to.
ST_DONE = "done"
ST_UNCHANGED = "unchanged"  # the click named the current tier
ST_REFUSED = "refused"  # nothing was changed; the reason is in `message`
ST_CONFIRM_TRASH = "confirm_trash"  # a real folder: ask first (R24a, R27b)
ST_FLAGGED = "flagged"  # an unconfirmed warn or incomplete: confirm or cancel (R24e)
ST_BLOCKED = "blocked"  # a scanner refused the skill (R24e)
ST_FAILED = "failed"
ST_BUSY = "busy"  # another change is running, or the page is stopping
ST_CONFIRM_REPLACE = "confirm_replace"  # a shadowed skill would take the name (R43c)


@dataclass(frozen=True)
class ChangeRequest:
    """One tier click: the row as the page shows it, and the tier asked for."""

    name: str
    shown_tier: str
    shown_folder: str
    tier: str
    topic: str | None = None
    hint: str | None = None
    trash_ok: bool = False  # the owner answered the trash prompt (R24a)
    result_id: str | None = None  # the stored result the owner confirmed (R24e)
    # A Skills tab row is one skill, not a name: its source folder says so, and
    # `shown_folder` is then the skill's own folder (R43). `replace_ok` is the owner's
    # yes to the question a shadowed skill asks first (R43c).
    source: str | None = None
    replace_ok: bool = False
    # What the owner said yes to: the state of the links the click replaces, as the
    # question showed it (`ChangeResult.replaces`); a changed state asks again.
    replaces: str | None = None


@dataclass
class ChangeResult:
    status: str
    message: str = ""
    notes: list[str] = field(default_factory=list)
    scan: dict[str, object] | None = None
    undo: dict[str, object] | None = None
    no_undo: str | None = None  # why there is no undo, shown instead (R24f)
    row: dict[str, object] | None = None
    removed: bool = False  # a leftover that is gone (R24g)
    replaces: str | None = None  # the links a `confirm_replace` question is about
    kept_links: list[str] = field(default_factory=list)  # R52: links added in sources
    steps: list[str] = field(default_factory=list)  # what the change reported (R24e)

    def as_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "message": self.message,
            "notes": self.notes,
            "scan": self.scan,
            "undo": self.undo,
            "no_undo": self.no_undo,
            "row": self.row,
            "removed": self.removed,
            "replaces": self.replaces,
            "kept_links": self.kept_links,
            "steps": self.steps,
        }


def _refused(message: str, status: str = ST_REFUSED) -> ChangeResult:
    return ChangeResult(status, message)


def _optional_text(body: Mapping[str, object], key: str, limit: int) -> str | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"'{key}' must be text of at most {limit} characters")
    return value


def parse_change_request(body: Mapping[str, object]) -> ChangeRequest | str:
    """A change request from a page's JSON body, or why it is not one."""
    name, tier = body.get("name"), body.get("tier")
    shown_tier, folder = body.get("shown_tier"), body.get("shown_folder")
    if not isinstance(name, str) or not safe_folder_name(name):
        return "'name' is not a skill name"
    if tier not in TIERS or shown_tier not in TIERS:
        return "'tier' and 'shown_tier' must be installed, shelved or library"
    if not isinstance(folder, str) or not folder or len(folder) > 4096:
        return "'shown_folder' must be the folder the row shows"
    try:
        topic = _optional_text(body, "topic", 64)
        hint = _optional_text(body, "hint", DASHBOARD_HINT_MAX)
        result_id_text = _optional_text(body, "result_id", 12)
        source = _optional_text(body, "source", 4096)
        replaces = _optional_text(body, "replaces", 64)
    except ValueError as err:
        return str(err)
    if source is not None and not source:
        return "'source' must be the source folder of the skill the row shows"
    if tier == TIER_SHELVED and (topic is None or not _TOPIC_RE.match(topic)):
        return "a click on shelved needs a topic: lowercase letters, digits, hyphens"
    if result_id_text is not None and not _RESULT_ID_RE.match(result_id_text):
        return "'result_id' is not a result id"
    return ChangeRequest(
        name,
        str(shown_tier),
        folder,
        str(tier),
        topic if tier == TIER_SHELVED else None,
        hint if tier == TIER_SHELVED else None,
        body.get("trash_ok") is True,
        result_id_text,
        source,
        body.get("replace_ok") is True,
        replaces,
    )


@contextmanager
def _click_is_yes() -> Iterator[None]:
    """The owner's click is the `--yes` the gate asks for (R46, D58): the context says
    so for the length of one change, then goes back."""
    before = run_context()
    set_run_context(
        RunContext(json_output=before.json_output, yes=True, argv=before.argv)
    )
    try:
        yield
    finally:
        set_run_context(before)


# Where a name is now


def _places_for(name: str) -> list[_Place]:
    """Every place `name` is found as a Review row sees it: install folders, the
    shelf, leftover folders (R24)."""
    state = load_shelf_state()
    if isinstance(state, CliError):
        state = ShelfState()
    shelf_names = {f"{SHELF_PREFIX}{t}" for t in state.topics()}
    places = _install_places(shelf_names) + _shelf_places(state) + _leftover_places()
    return [p for p in places if p.name == name]


def _main_place(places: Sequence[_Place]) -> _Place | None:
    """The place the row of these places shows: installed, then shelved, then
    leftover, and the shared-name rule (R3) within the group (see `_row_for`)."""
    for kind in (TIER_INSTALLED, TIER_SHELVED, TIER_LEFTOVER):
        group = [p for p in places if p.kind == kind]
        if group:
            return min(group, key=_place_priority)
    return None


def _row_is_stale(req: ChangeRequest, main: _Place | None) -> str | None:
    """R24a: why the row no longer matches the disk, else None."""
    if main is None:
        if req.shown_tier == TIER_LIBRARY:
            return None
        return f"'{req.name}' is no longer in an install folder or on a shelf"
    if main.kind == TIER_LEFTOVER:
        return f"'{req.name}' is a leftover row: it has no tier control"
    if main.kind != req.shown_tier or not _same_folder(main.resolved, req.shown_folder):
        return (
            f"'{req.name}' is now {main.kind} from {home_short(main.resolved)}, but "
            f"the row shows {req.shown_tier} from {home_short(Path(req.shown_folder))}"
        )
    return None


def _pick_target(name: str, shown_folder: str) -> Skill | str:
    """The skill a click on a row installs or shelves: the one the shared-name rule
    (R3) picks, refused when its folder is not the one the row shows (R24a)."""
    found = find_all_by_name(name)
    if not found:
        return f"'{name}' is in no source, rescued folder or library any more"
    picked = min(found, key=_skill_priority)
    expected = _expected_target(picked)
    if not _same_folder(expected, shown_folder):
        return (
            f"'{name}' now resolves to {home_short(expected)}, but the row shows "
            f"{home_short(Path(shown_folder))}"
        )
    return picked


def _previous_choice(main: _Place | None, state: ShelfState) -> dict[str, object]:
    """The tier a change leaves, in the form an undo asks for (R24f)."""
    if main is not None and main.kind == TIER_SHELVED:
        entry = state.entries.get(main.name)
        return {
            "tier": TIER_SHELVED,
            "topic": main.topic,
            "hint": entry.hint if entry else None,
        }
    if main is not None and main.kind == TIER_INSTALLED:
        return {"tier": TIER_INSTALLED}
    return {"tier": TIER_LIBRARY}


# Errors from the gate and the install and shelf functions


def _scan_details(skill: Skill) -> dict[str, object] | None:
    """The stored model-scan result of a library skill, for the page (R24e)."""
    clone = library_repo_name(skill)
    if clone is None:
        return None
    try:
        entry = load_lock().skills.get(lock_key(clone, skill.name))
    except (CopyError, LockFileError):
        return None
    record = entry.model_scan if entry else None
    if record is None:
        return None
    return {
        "scanner": "model",
        "verdict": record.verdict,
        "result_id": result_id(record),
        "text_id": result_id(record),
        "findings": [scanner_text(x) for x in _finding_lines(record.arms)],
        "notes": [scanner_text(x) for x in _note_lines(record.arms)],
        "scanned_at": record.time,
        "confirmed_at": record.confirmed_at,
    }


def _error_result(err: CliError, skill: Skill | None) -> ChangeResult:
    """What a CliError from the gate or a command function means on the page."""
    message = scanner_text(err.message)
    context = err.context or {}
    if err.kind in (KIND_SCAN_FLAGGED, KIND_CONFLICT) and "result_id" in context:
        scan = _scan_details(skill) if skill else None
        return ChangeResult(ST_FLAGGED, message, scan=scan)
    if err.kind == KIND_SCAN_BLOCKED:
        scan = _scan_details(skill) if skill else None
        if context.get("scanner") == "rule" or scan is None:
            lines = [scanner_text(x) for x in (err.hint or "").splitlines()]
            scan = {
                "scanner": context.get("scanner", "rule"),
                "text_id": context.get("text_id"),
                "findings": lines,
            }
        return ChangeResult(ST_BLOCKED, message, scan=scan)
    return ChangeResult(ST_FAILED, message, notes=_hint_lines(err))


def _hint_lines(err: CliError) -> list[str]:
    return [scanner_text(x) for x in (err.hint or "").splitlines() if x.strip()]


# Real folders (R24a, R27b)


def _trash_gate(req: ChangeRequest, real: Sequence[_Place]) -> ChangeResult | None:
    """Before a real folder in an install folder leaves it: the refusal, or the
    question the page asks first, or None when the owner has answered yes."""
    found = find_all_by_name(req.name)
    if found:
        where = home_short(min(found, key=_skill_priority).path)
        return _refused(
            f"'{req.name}' also resolves to {where}, not to the real folder"
        )
    skill = find_skill(real[0].resolved)
    if skill is None or skill.name != req.name:
        return _refused(
            f"the SKILL.md in {home_short(real[0].entry)} names the skill "
            f"'{skill.name if skill else '?'}', not '{req.name}': move it by hand"
        )
    if not trash_available():
        return _refused(
            "no 'trash-put' command found, so nothing was changed (install trash-cli)"
        )
    dest = get_paths().rescued / req.name
    if os.path.lexists(dest) and _tree_digest(dest) != _tree_digest(real[0].resolved):
        return _refused(
            f"{home_short(dest)} already holds a different copy; nothing was changed"
        )
    if not req.trash_ok:
        folders = ", ".join(home_short(p.entry) for p in real)
        return ChangeResult(
            ST_CONFIRM_TRASH,
            f"{folders} is a real folder: it goes to the trash, and a copy stays in "
            f"{home_short(dest)}",
        )
    return None


def rescue_real_folders(name: str, real: Sequence[_Place]) -> CliError | None:
    """R27b: copy a real folder to `rescued/<name>` (slice 10's `_rescue_copy`), where
    it counts as the owner's own skill, then send every real folder of that name in
    the install folders to the trash, one `uninstall` line each (R26a). The copy is in
    place before the first goes."""
    dest, err = _rescue_copy(name, real[0].resolved)
    if err or dest is None:
        return err
    for place in real:
        if not trash_path(place.entry):
            return CliError(
                KIND_OPERATION_FAILED,
                f"{home_short(place.entry)} could not go to the trash; the copy is "
                f"in {home_short(dest)}",
            )
        problem = _log_change("uninstall", name, place.root, place.entry)
        if problem:
            log.warning(problem)
    return None


# The three directions of a click


_REAL_FOLDER_NO_UNDO = (
    "a real folder went to the trash: it comes back only from the trash or from the "
    "copy kept in the rescued folder"
)


def _leave_places(
    req: ChangeRequest, places: Sequence[_Place], notes: list[str]
) -> ChangeResult | None:
    """Take `req.name` off the shelf and out of the install folders; the failure, or
    None when it is out. Real folders are rescued last (R27b), links first."""
    installed = [p for p in places if p.kind == TIER_INSTALLED]
    links = [p for p in installed if p.is_link]
    real = [p for p in installed if not p.is_link]
    if any(p.kind == TIER_SHELVED for p in places):
        change = unshelve_skill(req.name, release=False)
        if isinstance(change, CliError):
            return _error_result(change, None)
        notes.append(f"taken off the shelf '{change.topic}'")
        shelved = [p for p in places if p.kind == TIER_SHELVED]
        notes += [
            scanner_text(f"removed the shelf entry for {home_short(p.resolved)}")
            for p in shelved
        ]
    failed = _unlink_places(req.name, links) if links else None
    if failed:
        return failed
    notes += [
        scanner_text(
            f"removed the link {home_short(p.entry)} to {home_short(p.resolved)}"
        )
        for p in links
    ]
    if not real:
        return None
    problem = rescue_real_folders(req.name, real)
    if problem:
        return _error_result(problem, None)
    notes.append(f"copy kept in {home_short(get_paths().rescued / req.name)}")
    return None


def _to_library(
    req: ChangeRequest, places: Sequence[_Place], previous: dict[str, object]
) -> ChangeResult:
    """R24a: off installed or off the shelf. Links go; a real folder goes to the
    trash with a copy kept; one `uninstall` line per install folder it left, as the
    command line writes (R26a)."""
    real = [p for p in places if p.kind == TIER_INSTALLED and not p.is_link]
    early = _trash_gate(req, real) if real else None
    if early:
        return early
    leaving = [p.entry for p in places if p.kind in (TIER_INSTALLED, TIER_SHELVED)]
    kept = keep_own_skill(req.name, leaving)  # R52
    if isinstance(kept, CliError):
        return _error_result(kept, None)
    notes: list[str] = []
    failed = _leave_places(req, places, notes)
    if failed:
        return failed
    notes += release_vetted_copies(req.name)
    message = f"'{req.name}' is in the library"
    if kept:
        names = ", ".join(home_short(k.link) for k in kept)
        message += f". Added {names} so skillm keeps it"
        notes += [f"{k.text()}; an undo leaves that link" for k in kept]
    result = ChangeResult(ST_DONE, message, notes=notes)
    result.kept_links = [str(k.link) for k in kept]
    if real:
        result.no_undo = _REAL_FOLDER_NO_UNDO
    else:
        result.undo = {"name": req.name, "shown_tier": TIER_LIBRARY, **previous}
    return result


def _unlink_places(name: str, links: Sequence[_Place]) -> ChangeResult | None:
    """Remove the links of `name` from their install folders, each removal logged as
    the command line logs it: one `uninstall` line per folder (R9, R26a)."""
    results = uninstall_from_folders(name, [p.root for p in links])
    failed = [r for r in results if r.status == LINK_FAILED]
    if failed:
        return ChangeResult(ST_FAILED, failed[0].message)
    return None


def _gate_options(req: ChangeRequest, eu: bool) -> TargetOptions:
    """What the scan gate gets from a click: the confirmed result's id when the owner
    pressed confirm (the `--confirm=ID` of R10k, stored only if this run reuses that
    very record), and the endpoint the dashboard was started with (R10e)."""
    named = req.result_id
    return TargetOptions(confirm=named is not None, confirm_id=named, eu=eu)


def _to_installed(
    req: ChangeRequest, picked: Skill, previous: dict[str, object], eu: bool = False
) -> ChangeResult:
    """R24a: install into the global install folders, as `install --yes` does; a
    library skill goes through the scan gate first (R24e)."""
    scope = resolve_scope(project=False)
    if isinstance(scope, CliError):
        return _error_result(scope, picked)
    done = _install_one(req.name, picked, _gate_options(req, eu), scope, False)
    if done.error:
        return _error_result(done.error, picked)
    failure = done.failure or next(
        (
            CliError(KIND_CONFLICT, x.message)
            for x in done.links
            if x.status == LINK_NOT_A_LINK
        ),
        None,
    )
    if failure:
        return ChangeResult(ST_FAILED, scanner_text(failure.message), notes=done.notes)
    notes = [scanner_text(n) for n in done.notes]
    if done.unshelved_from:
        notes.append(f"taken off the shelf '{done.unshelved_from}'")
    return ChangeResult(
        ST_DONE,
        f"'{req.name}' is installed",
        notes=notes,
        undo={"name": req.name, "shown_tier": TIER_INSTALLED, **previous},
    )


def _to_shelved(
    req: ChangeRequest, picked: Skill, previous: dict[str, object], eu: bool = False
) -> ChangeResult:
    """R24a: put the skill on the topic the owner picked, as `shelve --yes` does."""
    request = ShelveRequest(
        picked.name,
        req.topic or "",
        from_repo=skill_repo_name(picked),
        hint=req.hint,
        confirm=req.result_id is not None,
        confirm_id=req.result_id,
        eu=eu,
    )
    change = shelve_skill(request)
    if isinstance(change, CliError):
        return _error_result(change, picked)
    notes = [scanner_text(n) for n in change.notes]
    notes += [
        f"{home_short(f.path)}: {f.length} of {SHELF_DESCRIPTION_LIMIT} characters"
        for f in change.shelves
        if f.status == "written"
    ]
    return ChangeResult(
        ST_DONE,
        change.text(False).splitlines()[0],
        notes=notes,
        undo={"name": req.name, "shown_tier": TIER_SHELVED, **previous},
    )


# Notes, the listing figure, a SKILL.md, a leftover


def save_note(name: str, text: str) -> ChangeResult:
    """R24a: a note is saved at once in `notes.json` (format of `read_notes`); an empty
    text removes it. A notes file that cannot be read is never overwritten."""
    if not safe_folder_name(name):
        return _refused("'name' is not a skill name")
    if len(text) > DASHBOARD_NOTE_MAX:
        return _refused(f"a note is at most {DASHBOARD_NOTE_MAX} characters")
    notes, problem = read_notes()
    if problem:
        return ChangeResult(ST_FAILED, f"{problem}; the note was not saved")
    stripped = text.strip()
    if stripped:
        notes[name] = stripped
    else:
        notes.pop(name, None)
    path = get_paths().notes
    document = {"version": NOTES_VERSION, "notes": dict(sorted(notes.items()))}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(
            path, json.dumps(document, indent=2, ensure_ascii=False) + "\n", 0o600
        )
    except OSError as err:
        return ChangeResult(ST_FAILED, f"the note was not saved: {err.strerror or err}")
    return ChangeResult(ST_DONE, "note saved" if stripped else "note removed")


def shelf_topics() -> list[dict[str, object]]:
    """Each topic shelf with its description length out of the limit (R24h)."""
    state = load_shelf_state()
    if isinstance(state, CliError):
        return []
    found: list[dict[str, object]] = []
    for topic in state.topics():
        live = live_entries(state, topic)
        lead = state.lead(topic)
        lengths = {
            form: len(shelf_description(form, lead, live)) if live else 0
            for form in (SHELF_FORM_SHARED, SHELF_FORM_CLAUDE)
        }
        found.append(
            {
                "topic": topic,
                "skills": len(live),
                "names": sorted(e.name for e in live),
                "limit": SHELF_DESCRIPTION_LIMIT,
                "lengths": lengths,
            }
        )
    return found


def skill_text(name: str, folder: str) -> tuple[str | None, str]:
    """The `SKILL.md` of one of the skill's folders, as text (R24e): only a folder the
    name leads to now, never an arbitrary path, read by walking down from the root
    without following a link (slice 5's folder descriptors). A vetted copy that does
    not exist (a blocked or flagged skill is not vetted) shows the clone's file."""
    allowed: dict[str, str | None] = {
        os.path.realpath(p.resolved): None for p in _places_for(name)
    }
    for found in find_all_by_name(name):
        allowed[os.path.realpath(found.path)] = None
        allowed[os.path.realpath(_expected_target(found))] = os.path.realpath(
            found.path
        )
    real = os.path.realpath(folder)
    if real not in allowed:
        return None, "that folder is not one of the skill's folders"
    text, problem = _read_skill_md_below(real)
    fallback = allowed[real]
    if text is None and fallback is not None:
        return _read_skill_md_below(fallback)
    return text, problem


def remove_leftover(name: str, folder: str) -> ChangeResult:
    """R24g: send a leftover's link or folder to the trash and log it (R26a)."""
    if not trash_available():
        return _refused("no 'trash-put' command found, so nothing was changed")
    for left in find_leftovers():
        if left.name != name or not _same_folder(left.folder, folder):
            continue
        target = _link_text(left.entry) if left.is_link else str(left.resolved)
        if not trash_path(left.entry):
            return ChangeResult(
                ST_FAILED, f"{home_short(left.entry)} could not go to the trash"
            )
        problem = _log_change(ACT_LEFTOVER, name, left.folder, target)
        result = ChangeResult(
            ST_DONE,
            f"{home_short(left.entry)} went to the trash",
            notes=[problem] if problem else [],
            removed=True,
        )
        result.no_undo = "a removed leftover comes back only from the trash"
        return result
    return _refused(f"'{name}' is no longer a leftover in {home_short(Path(folder))}")


# The Skills tab (R43 to R43c): its rows, its filters, and the question a shadowed
# skill asks first

SKILL_SCAN_RESULTS = (*MODEL_EXIT_VERDICTS.values(), "none")  # the scan-result filter
SKILL_ORIGINS = ("own", "third-party", SOURCE_PROJECT)


def _page_skill_row(row: dict[str, object]) -> None:
    """Bound what a Skills row carries to the page: a long description is cut and
    marked, and so is the stored result's list of findings and notes."""
    _page_row(row)
    scan = row.get("scan")
    if isinstance(scan, dict):
        for key in ("findings", "notes"):
            lines = [_clip(str(line), _FINDING_CHARS) for line in scan[key]]
            if len(lines) > _FINDINGS_SHOWN:
                extra = len(lines) - _FINDINGS_SHOWN
                lines = lines[:_FINDINGS_SHOWN] + [f"... and {extra} more"]
            scan[key] = lines


def _scan_result_of(row: Mapping[str, Any]) -> str:
    scan = row.get("scan")
    return str(scan["verdict"]) if isinstance(scan, dict) else "none"


def _skill_filters(rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    """The values each filter of the Skills tab offers, with how many rows each one
    matches now (R43): every origin, tier and scan result is offered, also one no row
    has."""
    return {
        "origins": {o: sum(1 for r in rows if r["origin"] == o) for o in SKILL_ORIGINS},
        "tiers": {t: sum(1 for r in rows if r["tier"] == t) for t in TIERS},
        "scans": {
            v: sum(1 for r in rows if _scan_result_of(r) == v)
            for v in SKILL_SCAN_RESULTS
        },
    }


def skills_page_data(
    eu: bool = False, progress: Progress | None = None
) -> dict[str, object]:
    """What the Skills tab shows, read now (R43, R45): the rows of `list --json`, the
    values the filters offer, and what the tier control needs."""
    document = skills_document(progress=progress)
    rows = document["skills"]
    assert isinstance(rows, list)
    for row in rows:
        _page_skill_row(row)
    return {
        "skills": rows,
        "warnings": document["warnings"],
        "filters": _skill_filters(rows),
        "topics": shelf_topics(),
        "trash_available": trash_available(),
        "scan_endpoint": EU_BASE_URL if eu else GLOBAL_BASE_URL,
    }


def _skill_of_row(req: ChangeRequest) -> Skill | str:
    """The skill a Skills row shows: its name, in the folder the row shows, from the
    source it names; the reason when it is not there any more."""
    found = [
        s
        for s in scan_all_marked()
        if s.name == req.name and _same_folder(s.path, req.shown_folder)
    ]
    if not found:
        return (
            f"'{req.name}' is no longer found in {home_short(Path(req.shown_folder))}"
        )
    if skill_repo_name(found[0]) != req.source:
        return f"'{req.name}' is now in another source than the row shows"
    return found[0]


def _twin_in_clone(skill: Skill) -> str | None:
    """Why a shadowed library skill cannot change tier: its clone holds another folder
    under the same name, and the two share one vetted copy and one scan record, so a
    change could act on the other one (`shelve --from` picks the larger)."""
    clone = library_repo_name(skill)
    if clone is None or not skill.shadowed:
        return None
    rivals = [
        s
        for s in scan_all_marked()
        if s.name == skill.name
        and s.path != skill.path
        and library_repo_name(s) == clone
    ]
    if not rivals:
        return None
    return scanner_text(f"two folders in {clone} declare {skill.name}; rename one")


def _shadowed_gate(
    req: ChangeRequest, skill: Skill, places: Sequence[_Place]
) -> ChangeResult | None:
    """What a click on a shadowed skill gets before any change (R43c): a refusal when
    its clone holds the name twice, the replace question unless the yes names the
    links as they are now, else None."""
    twin = _twin_in_clone(skill)
    if twin:
        return _refused(twin)
    if req.tier == TIER_LIBRARY or not skill.shadowed:
        return None
    state = _link_state(places)
    if req.replace_ok and req.replaces == state:
        return None
    return _replace_question(req, skill, places, state)


def _skill_row_now(skill: Skill) -> dict[str, object]:
    """The Skills row of one skill as it is now, shadowed mark included."""
    marked = next(
        (s for s in scan_all_marked() if s.name == skill.name and s.path == skill.path),
        skill,
    )
    row = _skill_row(marked, _report_context())
    _page_skill_row(row)
    return row


def _describe_skill(skill: Skill) -> str:
    where = home_short(skill.path)
    return scanner_text(f"'{skill.name}' from {skill_repo_name(skill)} ({where})")


def _linked_skills(name: str, places: Sequence[_Place]) -> list[str]:
    """The skills the install folders and the shelf link under `name` now."""
    candidates = find_all_by_name(name)
    found: list[str] = []
    for place in places:
        if place.kind not in (TIER_INSTALLED, TIER_SHELVED):
            continue
        match = next(
            (
                s
                for s in candidates
                if _same_folder(_expected_target(s), place.resolved)
            ),
            None,
        )
        found.append(
            _describe_skill(match)
            if match
            else scanner_text(f"the folder {home_short(place.resolved)}")
        )
    return list(dict.fromkeys(found))


def _link_state(places: Sequence[_Place]) -> str:
    """A short digest of every link and shelf entry under a name: what a yes to the
    replace question is a yes to (R43c)."""
    lines = sorted(
        f"{p.kind}|{p.entry}|{p.resolved}"
        for p in places
        if p.kind in (TIER_INSTALLED, TIER_SHELVED)
    )
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()[:16]


def _replace_question(
    req: ChangeRequest, skill: Skill, places: Sequence[_Place], state: str
) -> ChangeResult:
    """R43c: a tier click on a shadowed skill asks first. It names the skill whose
    link the click would replace, or says that nothing is linked under the name yet.
    A yes counts only for the links it was asked about: when they changed since, the
    question comes again."""
    winner = min(find_all_by_name(req.name), key=_skill_priority)
    linked = _linked_skills(req.name, places)
    if linked:
        effect = f"This click replaces the link to {', '.join(linked)}."
    else:
        effect = (
            f"Nothing is linked under '{req.name}' now, so this click takes the name "
            "from the skill the shared-name rule picks."
        )
    again = "The links changed since you were asked. " if req.replace_ok else ""
    return ChangeResult(
        ST_CONFIRM_REPLACE,
        f"{again}{_describe_skill(skill)} is shadowed: the shared-name rule picks "
        f"{_describe_skill(winner)}. {effect}",
        replaces=state,
    )


def _skill_choice(
    tier: str, shelf: str | None, state: ShelfState, name: str
) -> dict[str, object]:
    """The tier a Skills row has now, in the form an undo asks for (R24f)."""
    if tier == TIER_SHELVED:
        entry = state.entries.get(name)
        return {"tier": tier, "topic": shelf, "hint": entry.hint if entry else None}
    return {"tier": tier}


def _skill_is_current(req: ChangeRequest, shelf: str | None, state: ShelfState) -> bool:
    """A click on the tier the row has changes nothing (R24a); on `shelved` it is the
    same topic with no new hint."""
    if req.tier != TIER_SHELVED:
        return True
    entry = state.entries.get(req.name)
    same_hint = req.hint is None or (
        entry is not None and _single_line(req.hint) == (entry.hint or "")
    )
    return shelf == req.topic and same_hint


# Reinstall (R44a)


@dataclass(frozen=True)
class ReinstallRequest:
    """One reinstall click: the library skill, by clone, and the result the owner
    confirmed when the gate flagged the first try (R24e)."""

    name: str
    clone: str
    result_id: str | None = None


def parse_reinstall_request(body: Mapping[str, object]) -> ReinstallRequest | str:
    """A reinstall request from a page's JSON body, or why it is not one."""
    name, clone = body.get("name"), body.get("source")
    if not isinstance(name, str) or not safe_folder_name(name):
        return "'name' is not a skill name"
    if not isinstance(clone, str) or not safe_folder_name(clone):
        return "'source' must be the library clone the skill is in"
    try:
        named = _optional_text(body, "result_id", 12)
    except ValueError as err:
        return str(err)
    if named is not None and not _RESULT_ID_RE.match(named):
        return "'result_id' is not a result id"
    return ReinstallRequest(name, clone, named)


def _library_skill_of(name: str, clone: str) -> Skill | str:
    found = [s for s in find_all_by_name(name) if library_repo_name(s) == clone]
    if not found:
        return f"'{name}' is not in the library clone '{clone}' any more"
    return min(found, key=_skill_priority)


def _vetted_record_of(name: str, clone: str) -> VettedRecord | ChangeResult:
    """The record of the skill's vetted copy when it can be reinstalled: a copy that
    matches its hash needs nothing, and a skill with none is installed by its tier
    control (R44a)."""
    try:
        entry = load_lock().skills.get(lock_key(clone, name))
        record = entry.vetted if entry else None
        if record is None:
            return _refused(f"'{name}' has no vetted copy to reinstall; install it")
        state = check_vetted_copy(vetted_path(clone, name), record.sha256)
    except (CopyError, LockFileError) as exc:
        return ChangeResult(ST_FAILED, scanner_text(f"'{name}': {exc}"))
    if state == "ok":
        return _refused(f"the vetted copy of '{name}' matches its recorded hash")
    return record


_NOT_THE_SKILL = (
    "the clone no longer holds this skill at its recorded commit; install it again"
)


def _commit_holds_the_skill(
    name: str, picked: Skill, record: VettedRecord
) -> ChangeResult | None:
    """R44a: the files at the recorded commit, at the skill's folder, must be the
    files the vetted copy was made from (their hash is the recorded one), or a moved
    checkout could put another skill behind the install links. The commit must be a
    full object id that git resolves to itself. A skill with no recorded commit (a
    download) has nothing to rebuild from. Returns the refusal, or None."""
    commit = record.commit
    if commit is None or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        return _refused(f"'{name}': {_NOT_THE_SKILL}")
    try:
        with make_scanned_copy(picked.path, commit=commit) as copy:
            holds = copy.commit == commit and copy.tree_hash == record.sha256
    except CopyError as exc:
        return ChangeResult(ST_FAILED, scanner_text(f"'{name}': {exc}"))
    return None if holds else _refused(f"'{name}': {_NOT_THE_SKILL}")


def reinstall_vetted_copy(request: ReinstallRequest, eu: bool = False) -> ChangeResult:
    """R44a: a new scanned copy from the commit the lock file records for the vetted
    copy (not the clone's checked-out one), through the gate of the install rules
    (R10 to R10k; the click is the yes), and on a pass a new vetted copy in the same
    place, which the install folders and shelves point at (R35). A flagged result waits
    for the owner's confirm by its id. Nothing changes unless the gate publishes, and
    there is no undo (R24f)."""
    name = request.name
    picked = _library_skill_of(name, request.clone)
    if isinstance(picked, str):
        return _refused(picked)
    record = _vetted_record_of(name, request.clone)
    if isinstance(record, ChangeResult):
        return record
    refusal = _commit_holds_the_skill(name, picked, record)
    if refusal:
        return refusal
    named = request.result_id
    opts = TargetOptions(confirm=named is not None, confirm_id=named, eu=eu)
    outcome = scan_gate(picked, opts, commit=record.commit)
    if outcome.error or outcome.target is None:
        return _error_result(
            outcome.error or CliError(KIND_OPERATION_FAILED, f"'{name}' was not made"),
            picked,
        )
    notes = [scanner_text(n) for n in outcome.notes]
    problem = _log_change("reinstall", name, outcome.target.parent, outcome.target)
    if problem:
        notes.append(problem)
    assert record.commit is not None
    result = ChangeResult(
        ST_DONE,
        f"'{name}' was reinstalled from {record.commit[:12]}",
        notes=notes,
        row=_skill_row_now(picked),
    )
    result.no_undo = "the earlier copy is gone; reinstall is not undone"
    return result


# The Health tab (R44): the doctor's items, and the controls that fix two kinds

DOCTOR_GROUPS = (
    "state",
    "skills",
    "links",
    "library",
    "shelves",
    "vetted",
    "duplicates",
    "leftovers",
)
_REINSTALL_CODES = ("vetted_changed", "vetted_missing")


def _health_control(item: DoctorItem) -> dict[str, str] | None:
    """The control of one item: reinstall for a changed or missing vetted copy,
    uninstall for a broken link; every other item has none (R44)."""
    if not item.skill or not item.folder:
        return None
    if item.code in _REINSTALL_CODES:
        return {
            "kind": "reinstall",
            "name": item.skill,
            "source": Path(item.folder).parent.name,
        }
    if item.code == "broken_link":
        return {"kind": "uninstall", "name": item.skill, "folder": item.folder}
    return None


def _health_groups(items: Sequence[DoctorItem]) -> list[dict[str, object]]:
    """The groups the doctor's rules put the items in, in the order of its checks,
    with the problems and notes of each."""
    order = [g for g in DOCTOR_GROUPS if any(i.group == g for i in items)]
    order += sorted({i.group for i in items} - set(DOCTOR_GROUPS))
    return [
        {
            "group": group,
            "problems": sum(
                1 for i in items if i.group == group and i.severity == SEVERITY_PROBLEM
            ),
            "notes": sum(
                1 for i in items if i.group == group and i.severity == SEVERITY_NOTE
            ),
        }
        for group in order
    ]


def health_document() -> dict[str, object]:
    """What the Health tab shows, read now (R44, R45): `doctor --json` (its `checks`
    member and the counts of problems and notes), the groups, and one control or none
    for each check, in the order of `checks`."""
    items = doctor_items()
    document = doctor_document(items)
    document["groups"] = _health_groups(items)
    document["controls"] = [_health_control(i) for i in items]
    document["fix_texts"] = [fix_text(i.fix) if i.fix else None for i in items]
    return document


def _is_broken_link(entry: Path) -> bool:
    """A link whose target is missing, looked at now."""
    return _is_link(entry) and not entry.exists()


def _unshelve_broken_link(name: str, entry: Path) -> ChangeResult:
    """A broken link in the shelf link folder: the skill leaves its shelf, which
    removes the link; a link no shelf entry knows is removed by itself. A vetted copy
    left with no link goes, the scan results stay (R9a, as `unshelve` does)."""
    if not _is_broken_link(entry):
        return _refused(f"{home_short(entry)} is not a broken link any more")
    change = unshelve_skill(name)
    if isinstance(change, CliError):
        if change.kind != KIND_NOT_FOUND:
            return _error_result(change, None)
        results = uninstall_from_folders(name, [entry.parent], action="unshelve")
        failed = [r for r in results if r.status == LINK_FAILED]
        if failed:
            return ChangeResult(ST_FAILED, failed[0].message)
        notes = release_vetted_copies(name)
    else:
        notes = list(change.notes)
    message = f"the broken link {home_short(entry)} was removed"
    return ChangeResult(ST_DONE, message, notes=[scanner_text(n) for n in notes])


def _removable_link(name: str, folder: str) -> tuple[Path, bool] | ChangeResult:
    """The link `folder` names and whether it is on the shelf, or why it is not one
    the page may remove: an absolute path of one link directly in an install folder or
    the shelf link folder, found broken now."""
    if "\x00" in folder or not os.path.isabs(folder):
        return _refused("'folder' must be the absolute path of the broken link")
    entry = Path(os.path.abspath(folder))
    if not safe_folder_name(name) or entry.name != name:
        return _refused("'name' and 'folder' do not name one link")
    here = os.path.realpath(entry.parent)
    on_shelf = here == os.path.realpath(get_paths().shelf_links)
    install = {os.path.realpath(root) for _scope, root in _scope_folders()}
    if not on_shelf and here not in install:
        return _refused(f"{home_short(entry)} is not in an install folder or the shelf")
    if not _is_broken_link(entry):
        return _refused(f"{home_short(entry)} is not a broken link any more")
    return entry, on_shelf


def uninstall_broken_link(name: str, folder: str) -> ChangeResult:
    """R44: remove one broken link the doctor named, from an install folder or the
    shelf link folder, as `uninstall` does (R9, R9a) and logs (R26a). Only a link that
    is broken now, directly in one of those folders, is removed; it is looked at again
    right before the removal, and one that changed is refused, not reported as done."""
    found = _removable_link(name, folder)
    if isinstance(found, ChangeResult):
        return found
    entry, on_shelf = found
    if on_shelf:
        result = _unshelve_broken_link(name, entry)
    elif not _is_broken_link(entry):
        return _refused(f"{home_short(entry)} is not a broken link any more")
    else:
        links = uninstall_from_folders(name, [entry.parent])
        if links[0].status == LINK_FAILED:
            return ChangeResult(ST_FAILED, links[0].message)
        result = ChangeResult(
            ST_DONE,
            f"the broken link {home_short(entry)} was removed",
            notes=release_vetted_copies(name),
        )
    if result.status == ST_DONE:
        result.no_undo = "a broken link led nowhere; nothing is brought back"
    return result


# The page's state: one change at a time


def _page_row(row: dict[str, object]) -> None:
    """Bound what a row carries to the page: a long description is cut and marked."""
    description = row.get("description")
    if isinstance(description, str):
        row["description"] = _clip(description, DASHBOARD_DESCRIPTION_MAX)


def _library_row(prev: Mapping[str, object], folder: str) -> dict[str, object]:
    """The row of a skill the owner moved to the library: it is in no install folder
    or shelf any more, so no data of the Review tab holds it; the page keeps showing it
    (R24f), built from the row it had."""
    row = dict(prev)
    suggestion = SUGGESTIONS.get(str(prev["state"]))
    row.update(
        tier=TIER_LIBRARY,
        shelf=None,
        leftover=False,
        real_folder=False,
        broken=False,
        folder=folder,
        shared_with=[],
        conflict=None,
        suggestion=None if suggestion in (None, TIER_LIBRARY) else suggestion,
        tokens=None,
        idle_tokens=prev.get("idle_tokens") or prev.get("tokens"),
        install_folders=[],
        leftover_folders=prev.get("leftover_folders") or [],
    )
    return row


PROGRESS_REVIEW = "review"  # the tabs whose build reports progress (R45)
PROGRESS_SKILLS = "skills"
PROGRESS_HEALTH = "health"
PROGRESS_CHANGE = "change"  # the step of the running change (R24e)
PROGRESS_TASKS = (PROGRESS_REVIEW, PROGRESS_SKILLS, PROGRESS_HEALTH, PROGRESS_CHANGE)


class _UsageFlight:
    """One read of the session logs that requests share while it runs."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.usage: UsageData | None = None
        self.error: Exception | None = None


class DashboardApp:
    """The page's state and every action it can make; no HTTP in here (R23, R45).

    `load` reads everything fresh (R45) and remembers the usage and the rows, so a
    change can refresh one row without reading the session logs again. Changes run one
    at a time: a second one is refused while one runs (R23).
    """

    def __init__(
        self,
        eu: bool = False,
        use_cache: bool = True,
        progress_sink: Callable[[str | None], None] | None = None,
    ) -> None:
        self.eu = eu  # the page's model scans go to OpenRouter's EU endpoint (R10e)
        self.use_cache = use_cache  # False: every session file is read again (R45)
        # What each tab's build is doing, polled by the page (R45).
        self.progress = {task: Progress(progress_sink) for task in PROGRESS_TASKS}
        self._flight_lock = threading.Lock()
        self._flight: _UsageFlight | None = None
        self.change_lock = threading.Lock()
        self.stopping = False
        self._stop_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self.usage = UsageData()
        self.rows: dict[str, dict[str, object]] = {}
        self.last_shelf: dict[str, str] = {}
        self.listing_reads: dict[str, ListingRead] = {}

    def load(self) -> dict[str, object]:
        """What the page shows, read from the disk now (R45)."""
        now = datetime.now(timezone.utc)
        problems: list[str] = []
        try:
            usage = self._shared_usage()
        except OSError as err:
            usage = UsageData()
            problems.append(f"the session logs cannot be listed ({err.strerror})")
        document = dashboard_document(now, usage)
        rows = document["rows"]
        assert isinstance(rows, list)
        with self._cache_lock:
            for row in rows:
                _page_row(row)
                row["last_shelf"] = self.last_shelf.get(row["name"]) or row["shelf"]
            self.usage = usage
            self.rows = {row["name"]: row for row in rows}
        document["warnings"] = problems + list(document["warnings"])  # type: ignore[call-overload]
        document["topics"] = shelf_topics()
        reads = read_listings()
        with self._cache_lock:
            self.listing_reads = reads
        document["listing"] = listing_document(rows, reads)
        document["trash_available"] = trash_available()
        document["scan_endpoint"] = EU_BASE_URL if self.eu else GLOBAL_BASE_URL
        return document

    def _shared_usage(self) -> UsageData:
        """The session logs read now. Requests that come while a read is running wait
        for it instead of starting their own: a reload or a second tab during a long
        read would otherwise multiply the work (R45)."""
        with self._flight_lock:
            flight = self._flight
            leader = flight is None
            if flight is None:
                flight = self._flight = _UsageFlight()
        if not leader:
            flight.done.wait()
        else:
            progress = self.progress[PROGRESS_REVIEW]
            try:
                flight.usage = usage_collect(
                    use_cache=self.use_cache, progress=progress
                )
            except Exception as err:  # noqa: BLE001 - every waiter gets the same error
                flight.error = err
            finally:
                progress.finish()
                with self._flight_lock:
                    self._flight = None
                flight.done.set()
        if flight.usage is None:
            raise flight.error or OSError("the session logs could not be read")
        return flight.usage

    def progress_of(self, task: str) -> dict[str, object] | None:
        """What the build of one tab is doing now, or None for an unknown tab."""
        progress = self.progress.get(task)
        return progress.document() if progress else None

    def summary(self) -> dict[str, object]:
        """The listing lines and the shelves, recomputed after a change (R24c, R24h);
        the logged listings are the ones last read, only the split is made again."""
        with self._cache_lock:
            rows = list(self.rows.values())
            reads = dict(self.listing_reads)
        return {"listing": listing_document(rows, reads), "topics": shelf_topics()}

    def begin_stop(self, timeout: float | None = None) -> bool:
        """Done and Ctrl+C: wait for the change or write that is running, then refuse
        more (R23). True once stopped, also when it was before; False when `timeout`
        seconds passed with one still running."""
        with self._stop_lock:
            if self.stopping:
                return True
            if not self.change_lock.acquire(timeout=-1 if timeout is None else timeout):
                return False
            self.stopping = True
            return True

    def _exclusive(self, action: Callable[[], ChangeResult]) -> ChangeResult:
        if self.stopping or not self.change_lock.acquire(blocking=False):
            why = (
                "the page is stopping" if self.stopping else "another change is running"
            )
            return ChangeResult(ST_BUSY, f"{why}; nothing was changed")
        steps = ChangeSteps(self.progress[PROGRESS_CHANGE])
        marker = _CHANGE_STEPS.set(steps)
        try:
            with _click_is_yes():
                result = action()
        finally:
            _CHANGE_STEPS.reset(marker)
            steps.progress.finish()
            self.change_lock.release()
        result.steps = steps.texts
        if steps.reused and result.status == ST_DONE:
            result.message += "; stored scan reused, nothing sent"
        return result

    def _write(self, action: Callable[[], ChangeResult]) -> ChangeResult:
        """A note: a short write under the same lock as the tier changes, so Done waits
        for it and two tabs never share a temporary file. It waits for a running change
        instead of being refused; a stopping page refuses."""
        while not self.change_lock.acquire(timeout=0.1):
            if self.stopping:
                break
        else:
            try:
                return action()
            finally:
                self.change_lock.release()
        return ChangeResult(ST_BUSY, "the page is stopping; nothing was changed")

    def change(self, req: ChangeRequest) -> ChangeResult:
        """One tier click (R24a), or the confirm control (R24e) when `req` names the
        result the owner confirmed."""
        return self._exclusive(lambda: self._run_change(req))

    def leftover(self, name: str, folder: str) -> ChangeResult:
        """The `remove leftover` control (R24g)."""
        return self._exclusive(lambda: remove_leftover(name, folder))

    def skills(self) -> dict[str, object]:
        """What the Skills tab shows, read from the disk now (R43, R45)."""
        return skills_page_data(self.eu, self.progress[PROGRESS_SKILLS])

    def health(self) -> dict[str, object]:
        """What the Health tab shows, read from the disk now (R44, R45)."""
        progress = self.progress[PROGRESS_HEALTH]
        progress.update("Checking skills, links and copies")
        try:
            document = health_document()
        finally:
            progress.finish()
        document["scan_endpoint"] = EU_BASE_URL if self.eu else GLOBAL_BASE_URL
        return document

    def reinstall(self, request: ReinstallRequest) -> ChangeResult:
        """The reinstall control of the Skills and Health tabs (R44a)."""
        return self._exclusive(lambda: reinstall_vetted_copy(request, self.eu))

    def uninstall_link(self, name: str, folder: str) -> ChangeResult:
        """The uninstall control of a broken link on the Health tab (R44)."""
        return self._exclusive(lambda: uninstall_broken_link(name, folder))

    def note(self, name: str, text: str) -> ChangeResult:
        return self._write(lambda: save_note(name, text))

    def refresh_listing(self) -> dict[str, object]:
        """Read the newest session of each harness again (R24c)."""
        reads = read_listings()
        with self._cache_lock:
            self.listing_reads = reads
            rows = list(self.rows.values())
        return listing_document(rows, reads)

    def _run_change(self, req: ChangeRequest) -> ChangeResult:
        if req.source is not None:
            return self._run_skill_change(req)
        places = _places_for(req.name)
        main = _main_place(places)
        stale = _row_is_stale(req, main)
        if stale:
            return _refused(f"{stale}; reload the page")
        loaded = load_shelf_state()
        state = loaded if isinstance(loaded, ShelfState) else ShelfState()
        if req.tier == req.shown_tier and _is_current_choice(req, main, state):
            return ChangeResult(ST_UNCHANGED, f"'{req.name}' is already {req.tier}")
        previous = _previous_choice(main, state)
        if req.tier == TIER_LIBRARY:
            result = _to_library(req, places, previous)
        else:
            result = _to_target(req, places, previous, self.eu)
        return self._finish(req, main, result)

    def _run_skill_change(self, req: ChangeRequest) -> ChangeResult:
        """A click on a Skills tab row (R43): the row is one skill, so the click acts
        on that skill, also when the shared-name rule picks another one; a shadowed
        skill asks first (R43c). The rest is the Review tab's rules (R24a, R24e)."""
        picked = _skill_of_row(req)
        if isinstance(picked, str):
            return _refused(f"{picked}; reload the page")
        ctx = _report_context()
        clone, _entry = _lock_entry(ctx, picked)
        tier, shelf, _folders = _tier_of(picked, clone, ctx)
        if tier != req.shown_tier:
            return _refused(
                f"'{req.name}' is now {tier}, but the row shows {req.shown_tier}; "
                "reload the page"
            )
        if req.tier == tier and _skill_is_current(req, shelf, ctx.state):
            return ChangeResult(ST_UNCHANGED, f"'{req.name}' is already {req.tier}")
        places = _places_for(req.name)
        asked = _shadowed_gate(req, picked, places)
        if asked:
            return asked
        previous = _skill_choice(tier, shelf, ctx.state, req.name)
        if req.tier == TIER_LIBRARY:
            result = _to_library(req, places, previous)
        else:
            result = _to_target(req, places, previous, self.eu, picked)
        if result.status != ST_DONE:
            return result
        result.row = _skill_row_now(picked)
        if result.undo is not None:
            result.undo.update(source=req.source, shown_folder=str(picked.path))
        return result

    def _finish(
        self, req: ChangeRequest, main: _Place | None, result: ChangeResult
    ) -> ChangeResult:
        """After a change that was made: the fresh row, the undo that goes with it."""
        if result.status != ST_DONE:
            return result
        if main is not None and main.kind == TIER_SHELVED and main.topic:
            self.last_shelf[req.name] = main.topic
        row = self._row_now(req.name)
        result.row = row
        if result.undo is not None:
            if row is None:
                result.undo = None
            else:
                result.undo["shown_folder"] = row["folder"]
        return result

    def _row_now(self, name: str) -> dict[str, object] | None:
        rows, _ = build_review_rows(self.usage, datetime.now(timezone.utc))
        fresh = next((r for r in rows if r.name == name), None)
        with self._cache_lock:
            if fresh is not None:
                row = fresh.as_dict()
                _page_row(row)
                row["last_shelf"] = self.last_shelf.get(name) or row["shelf"]
            else:
                prev = self.rows.get(name)
                if prev is None:
                    return None
                folder = str(prev["folder"])
                if prev["real_folder"]:  # its copy in the rescued folder now stands in
                    folder = _library_folder(name, folder)
                row = _library_row(prev, folder)
            self.rows[name] = row
            return row


def _library_folder(name: str, fallback: str) -> str:
    """The folder a skill in the library resolves to now: what an install or a shelf
    click on its row checks against (R24a)."""
    found = find_all_by_name(name)
    if not found:
        return fallback
    return str(
        Path(os.path.realpath(_expected_target(min(found, key=_skill_priority))))
    )


def _is_current_choice(
    req: ChangeRequest, main: _Place | None, state: ShelfState
) -> bool:
    """A click on the tier the row has changes nothing (R24a); on `shelved` it is the
    same topic with no new hint."""
    if req.tier != TIER_SHELVED:
        return True
    entry = state.entries.get(req.name)
    same_hint = req.hint is None or (
        entry is not None and _single_line(req.hint) == (entry.hint or "")
    )
    return main is not None and main.topic == req.topic and same_hint


def _rescue_first(req: ChangeRequest, real: Sequence[_Place]) -> ChangeResult | None:
    """A real folder that is to be installed or shelved first goes to the trash with
    a copy kept (R24a, R27b): the question or refusal, the failure, or None."""
    early = _trash_gate(req, real)
    if early:
        return early
    problem = rescue_real_folders(req.name, real)
    return _error_result(problem, None) if problem else None


def _to_target(
    req: ChangeRequest,
    places: Sequence[_Place],
    previous: dict[str, object],
    eu: bool = False,
    chosen: Skill | None = None,
) -> ChangeResult:
    """A click on installed or shelved: a real folder first goes to the trash with a
    copy kept, then the skill is picked (a Skills tab row names its own, `chosen`) and
    the change made. A flagged result the owner confirmed travels into the gate by its
    id (R10k, R24e)."""
    real = [p for p in places if p.kind == TIER_INSTALLED and not p.is_link]
    folder = req.shown_folder
    if real:
        early = _rescue_first(req, real)
        if early:
            return early
        folder = str(get_paths().rescued / req.name)
    picked = chosen if chosen and not real else _pick_target(req.name, folder)
    if isinstance(picked, str):
        return ChangeResult(ST_FAILED if real else ST_REFUSED, picked)
    make = _to_installed if req.tier == TIER_INSTALLED else _to_shelved
    result = make(req, picked, previous, eu)
    if result.status == ST_DONE and (real or req.result_id):
        result.undo = None
        result.no_undo = (
            _REAL_FOLDER_NO_UNDO
            if real
            else "the confirmation stays stored; use the tier control to move it"
        )
    return result


# The server (R23, R23b)


class DashboardServer(ThreadingHTTPServer):
    """The page's HTTP server on 127.0.0.1 and a free port, with its secret token."""

    daemon_threads = True

    def __init__(self, app: DashboardApp, token: str) -> None:
        super().__init__(("127.0.0.1", 0), _DashboardHandler)
        self.app = app
        self.token = token
        self.host_header = f"127.0.0.1:{self.server_address[1]}"
        self._slots = threading.BoundedSemaphore(DASHBOARD_MAX_CONNECTIONS)

    def process_request(self, request: Any, client_address: Any) -> None:
        """A connection over the cap is closed before a thread is made for it."""
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def address(self) -> str:
        return f"http://{self.host_header}/?token={self.token}"


class _DashboardHandler(BaseHTTPRequestHandler):
    """Every request needs the token and the printed Host (403 otherwise); a change is
    a POST with the token in a header and a JSON body of bounded size (R23)."""

    server: DashboardServer
    timeout = 30  # seconds a client may stall, so a slow one cannot hold a thread
    server_version = "skillm-dashboard"
    sys_version = ""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """No access log: a request line holds the token."""

    def handle_one_request(self) -> None:
        """The headers and the body must arrive within DASHBOARD_REQUEST_SECONDS in
        all, not only without a pause: a client that drips bytes is cut off."""
        self._reading = threading.Timer(DASHBOARD_REQUEST_SECONDS, self._give_up)
        self._reading.daemon = True
        self._reading.start()
        try:
            super().handle_one_request()
        except OSError:  # a client that left, or one that was cut off at the deadline
            self.close_connection = True
        finally:
            self._reading.cancel()

    def _give_up(self) -> None:
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            return

    def _request_read(self) -> None:
        """The request has been read: its deadline no longer applies."""
        self._reading.cancel()

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch("PATCH")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._dispatch("OPTIONS")

    def _routes(self) -> dict[tuple[str, str], Callable[[Any], None]]:
        return {
            ("GET", "/"): self._page,
            ("GET", "/api/data"): self._data,
            ("GET", "/api/summary"): self._summary,
            ("GET", "/api/skill-text"): self._skill_text,
            ("GET", "/api/skills"): self._skills,
            ("GET", "/api/health"): self._health,
            ("GET", "/api/progress"): self._progress,
            ("GET", "/api/listing"): self._listing,
            ("POST", "/api/change"): self._post_change,
            ("POST", "/api/confirm"): self._post_confirm,
            ("POST", "/api/leftover"): self._post_leftover,
            ("POST", "/api/reinstall"): self._post_reinstall,
            ("POST", "/api/uninstall"): self._post_uninstall,
            ("POST", "/api/note"): self._post_note,
            ("POST", "/api/done"): self._post_done,
        }

    def _dispatch(self, method: str) -> None:
        try:
            parts = urlsplit(self.path)
            if method != "POST":
                self._request_read()
            if not self._allowed(method, parts):
                if self._is_bare_reload(method, parts):
                    self._send_bounce()
                else:
                    self._json(403, {"error": "forbidden"})
                return
            routes = self._routes()
            handler = routes.get((method, parts.path))
            if handler is None:
                known = any(path == parts.path for _, path in routes)
                self._json(405 if known else 404, {"error": "no such request"})
                return
            handler(parts)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return
        except Exception:  # noqa: BLE001 - one bad request must not stop the server
            log.exception("dashboard: a request failed")
            try:
                self._json(500, {"error": "internal error"})
            except OSError:
                return

    def _allowed(self, method: str, parts: Any) -> bool:
        """R23: the Host header is the printed address and the token is right. A
        change needs the token in a header; a page or data read may carry it in the
        address. A browser's request from another origin is refused."""
        if self.headers.get("Host") != self.server.host_header:
            return False
        supplied = self._supplied_token(method, parts)
        if supplied is None:
            return False
        if not secrets.compare_digest(supplied.encode(), self.server.token.encode()):
            return False
        origin = self.headers.get("Origin")
        return origin is None or origin == f"http://{self.server.host_header}"

    def _supplied_token(self, method: str, parts: Any) -> str | None:
        supplied = self.headers.get(DASHBOARD_TOKEN_HEADER)
        if supplied is None and method == "GET":
            supplied = (parse_qs(parts.query).get("token") or [None])[0]
        return supplied

    def _is_bare_reload(self, method: str, parts: Any) -> bool:
        """A tab reloaded after the page took the token out of its address: the page
        itself, with the right Host and no token at all."""
        return (
            method == "GET"
            and parts.path == "/"
            and self.headers.get("Host") == self.server.host_header
            and self._supplied_token(method, parts) is None
        )

    def _send_bounce(self) -> None:
        """Status 403 as R23 says, with a body that sends the tab back with the token it
        kept in `sessionStorage` (it never reaches the server any other way)."""
        nonce = secrets.token_urlsafe(16)
        page = DASHBOARD_BOUNCE.replace("__NONCE__", nonce).encode("utf-8")
        csp = f"default-src 'none'; script-src 'nonce-{nonce}'; frame-ancestors 'none'"
        self._send(403, page, "text/html; charset=utf-8", csp)

    # Responses

    def _send(self, status: int, body: bytes, kind: str, csp: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", csp)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, data: object) -> None:
        body = json.dumps(data, ensure_ascii=True).encode("ascii")
        self._send(status, body, "application/json; charset=utf-8", DASHBOARD_JSON_CSP)

    def _read_json(self) -> dict[str, Any] | None:
        """The request's JSON object, or None after an error response was sent."""
        kind = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        length = self.headers.get("Content-Length", "")
        if kind != "application/json":
            self._json(415, {"error": "a change is posted as application/json"})
        elif not (length.isascii() and length.isdigit()):
            self._json(411, {"error": "a change needs a Content-Length"})
        elif int(length) > DASHBOARD_BODY_MAX:
            self._json(
                413, {"error": f"a request body is at most {DASHBOARD_BODY_MAX} bytes"}
            )
        else:
            try:
                raw = self.rfile.read(int(length))
                self._request_read()
                body = json.loads(raw)
            except ValueError:
                body = None
            if isinstance(body, dict):
                return body
            self._json(400, {"error": "the body must be a JSON object"})
        return None

    # Routes

    def _page(self, parts: Any) -> None:
        nonce = secrets.token_urlsafe(16)
        page = DASHBOARD_PAGE.replace("__NONCE__", nonce).encode("utf-8")
        csp = (
            "default-src 'none'; "
            f"script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            "connect-src 'self'; base-uri 'none'; form-action 'none'; "
            "frame-ancestors 'none'"
        )
        self._send(200, page, "text/html; charset=utf-8", csp)

    def _data(self, parts: Any) -> None:
        self._json(200, self.server.app.load())

    def _summary(self, parts: Any) -> None:
        self._json(200, self.server.app.summary())

    def _skills(self, parts: Any) -> None:
        self._json(200, self.server.app.skills())

    def _health(self, parts: Any) -> None:
        self._json(200, self.server.app.health())

    def _listing(self, parts: Any) -> None:
        self._json(200, self.server.app.refresh_listing())

    def _progress(self, parts: Any) -> None:
        task = (parse_qs(parts.query).get("task") or [PROGRESS_REVIEW])[0]
        document = self.server.app.progress_of(task)
        if document is None:
            self._json(404, {"error": "no such tab"})
            return
        self._json(200, document)

    def _skill_text(self, parts: Any) -> None:
        query = parse_qs(parts.query)
        named = (query.get("result") or [None])[0]
        if named is not None:  # a result that waits: the text its scan read (R24e)
            text = scanned_text(named) if _TEXT_ID_RE.match(named) else None
            problem = (
                "" if text is not None else "no scanned text is kept for that result"
            )
        else:
            name = (query.get("name") or [""])[0]
            folder = (query.get("folder") or [""])[0]
            text, problem = skill_text(name, folder)
        self._json(200 if text is not None else 404, {"text": text, "problem": problem})

    def _answer(self, result: ChangeResult) -> None:
        self._json(409 if result.status == ST_BUSY else 200, result.as_dict())

    def _post_change(self, parts: Any) -> None:
        body = self._read_json()
        if body is None:
            return
        request = parse_change_request(body)
        if isinstance(request, str):
            self._json(400, {"error": request})
            return
        self._answer(self.server.app.change(request))

    def _post_confirm(self, parts: Any) -> None:
        body = self._read_json()
        if body is None:
            return
        request = parse_change_request(body)
        if isinstance(request, str):
            self._json(400, {"error": request})
        elif request.result_id is None:
            self._json(400, {"error": "a confirmation names the result it confirms"})
        else:
            self._answer(self.server.app.change(request))

    def _post_leftover(self, parts: Any) -> None:
        body = self._read_json()
        if body is None:
            return
        name, folder = body.get("name"), body.get("folder")
        if not (isinstance(name, str) and isinstance(folder, str)):
            self._json(400, {"error": "'name' and 'folder' are needed"})
            return
        self._answer(self.server.app.leftover(name, folder))

    def _post_reinstall(self, parts: Any) -> None:
        body = self._read_json()
        if body is None:
            return
        request = parse_reinstall_request(body)
        if isinstance(request, str):
            self._json(400, {"error": request})
            return
        self._answer(self.server.app.reinstall(request))

    def _post_uninstall(self, parts: Any) -> None:
        body = self._read_json()
        if body is None:
            return
        name, folder = body.get("name"), body.get("folder")
        if not (isinstance(name, str) and isinstance(folder, str)):
            self._json(400, {"error": "'name' and 'folder' are needed"})
            return
        self._answer(self.server.app.uninstall_link(name, folder))

    def _post_note(self, parts: Any) -> None:
        body = self._read_json()
        if body is None:
            return
        name, text = body.get("name"), body.get("text")
        if not (isinstance(name, str) and isinstance(text, str)):
            self._json(400, {"error": "'name' and 'text' are needed"})
            return
        self._answer(self.server.app.note(name, text))

    def _post_done(self, parts: Any) -> None:
        body = self._read_json()
        if body is None:
            return
        self.server.app.begin_stop()
        self._json(200, {"status": ST_DONE, "message": "the dashboard has stopped"})
        threading.Thread(target=self.server.shutdown, daemon=True).start()


def _wait_for_the_change(app: DashboardApp) -> int:
    """Ctrl+C: wait for the change or write that is running, then stop (R23). Another
    Ctrl+C only says it is still waiting; once DASHBOARD_FORCE_SECONDS have passed a
    third one gives up with exit 1."""
    first = time.monotonic()
    presses = 1
    said = False
    while True:
        try:
            if app.begin_stop(timeout=0.2):
                return EXIT_OK
            if not said:
                said = True
                print(
                    "skillm dashboard: waiting for the change that is running to end",
                    file=sys.stderr,
                    flush=True,
                )
        except KeyboardInterrupt:
            presses += 1
            left = DASHBOARD_FORCE_SECONDS - (time.monotonic() - first)
            if presses >= 3 and left <= 0:
                print(
                    "skillm dashboard: gave up waiting; the change may be unfinished",
                    file=sys.stderr,
                    flush=True,
                )
                return EXIT_FAILURE
            print(
                "skillm dashboard: still waiting for the change that is running; "
                f"Ctrl+C forces an exit after {max(left, 0):.0f} more seconds",
                file=sys.stderr,
                flush=True,
            )


def serve_dashboard(eu: bool = False, use_cache: bool = True) -> int:
    """`skillm dashboard`: serve the page until Done or Ctrl+C, then exit 0 (R23). With
    `eu` the page's model scans go to OpenRouter's EU endpoint (R10e); without
    `use_cache` every session file is read again (R45)."""
    if _refuse_unsafe_managed_folders() or migrate_old_layout():
        return EXIT_FAILURE
    app = DashboardApp(eu=eu, use_cache=use_cache, progress_sink=stderr_progress_sink())
    server = DashboardServer(app, secrets.token_urlsafe(32))
    print(f"skillm dashboard: {server.address()}", flush=True)
    print("Press Done in the page, or Ctrl+C, to stop.", file=sys.stderr, flush=True)
    code = EXIT_OK
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        code = _wait_for_the_change(app)
    finally:
        server.server_close()
    return code


# The page (R23b: nothing is loaded from the network; R24d: every value from a skill,
# a log or a clone is put in with `textContent`, never as markup). The two nonce
# placeholders are filled per response, so the script and the style run only with the
# server's own nonce under the Content-Security-Policy.

_PAGE_CSS = """
:root {
  color-scheme: light dark;
  --bg: #fbfbfa; --fg: #1d1d1f; --muted: #6b6b70; --line: #e4e4e2; --card: #fff; --on-color: #fff;
  --installed: #2f7d4f; --shelved: #2f63b5; --project: #8a5a12; --library: #6b6b70; --remove: #b3261e;
  --pass: #2f7d4f; --warn: #a86a00; --block: #b3261e; --incomplete: #7a4fb5; --accent: #2f63b5;
  --hover: rgba(0,0,0,.035); --hh: 120px;
}
@media (prefers-color-scheme: dark) {
  :root { --bg: #161618; --fg: #ececec; --muted: #9a9aa0; --line: #2c2c30; --card: #1e1e21; --on-color: #121214;
    --installed: #5cc28a; --shelved: #7aa7f0; --project: #e0a84a; --library: #a0a0a8; --remove: #f07a72;
    --pass: #5cc28a; --warn: #e0a84a; --block: #f07a72; --incomplete: #b99af0; --accent: #7aa7f0;
    --hover: rgba(255,255,255,.05); }
}
* { box-sizing: border-box; }
body { margin: 0; font: 14px/1.45 system-ui, sans-serif; background: var(--bg); color: var(--fg); }
header#hdr { position: sticky; top: 0; z-index: 10; background: var(--bg); border-bottom: 1px solid var(--line); padding: 6px 20px 0; }
.top { display: flex; align-items: center; gap: 12px; }
h1 { font-size: 16px; margin: 0; white-space: nowrap; }
.meta { color: var(--muted); font-size: 12px; flex: 1; min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.strip { display: flex; flex-wrap: wrap; align-items: flex-start; gap: 6px 28px; padding: 6px 0 4px; }
.listings { display: flex; flex-direction: column; gap: 3px; flex: 1 1 0; min-width: 640px; }
.lrow { display: grid; grid-template-columns: 90px 240px 140px 1fr; column-gap: 10px; align-items: center; font-size: 12px; font-variant-numeric: tabular-nums; }
.lrow .lname { font-weight: 600; font-size: 13px; }
.lrow .lfig { white-space: nowrap; text-align: right; }
.lrow .ldet { color: var(--muted); min-width: 0; }
.lrow .lsub { grid-column: 2 / -1; color: var(--muted); margin-top: -1px; }
.side { display: flex; flex-direction: column; gap: 4px; flex: 0 0 230px; }
.bar { position: relative; display: flex; height: 8px; background: var(--line); border-radius: 4px; margin: 3px 0; overflow: hidden; }
.bar span { display: block; height: 100%; }
.bar .s1 { background: var(--installed); } .bar .s2 { background: var(--shelved); } .bar .s3 { background: var(--library); }
.marker { position: absolute; top: 0; bottom: 0; width: 2px; background: var(--fg); opacity: .7; }
.sw { display: inline-block; width: 8px; height: 8px; border-radius: 2px; margin-right: 3px; }
.sw.s1 { background: var(--installed); } .sw.s2 { background: var(--shelved); } .sw.s3 { background: var(--library); }
.over { color: var(--block); }
.warnings { color: var(--warn); }
.muted { color: var(--muted); }
.small { font-size: 12px; color: var(--muted); }
.nowrap { white-space: nowrap; }
nav { display: flex; gap: 2px; }
button.tab { border: 0; border-bottom: 2px solid transparent; border-radius: 0; background: transparent; padding: 5px 14px; font-weight: 600; color: var(--muted); }
button.tab[aria-current="page"] { color: var(--fg); border-bottom-color: var(--accent); }
.count { font-weight: 400; font-size: 11px; color: var(--muted); }
.count.bad { color: var(--block); font-weight: 600; }
.controls, .filters { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 12px 0; }
.spacer { flex: 1; }
input, select { font: inherit; padding: 4px 8px; border: 1px solid var(--line); border-radius: 6px; background: var(--card); color: var(--fg); }
input[type=number] { width: 84px; font-size: 12px; padding: 2px 6px; }
input[type=checkbox] { padding: 0; }
button { font: inherit; padding: 4px 10px; border: 1px solid var(--line); border-radius: 6px; background: var(--card); color: var(--fg); cursor: pointer; }
button:hover:enabled { border-color: var(--muted); }
button:disabled { opacity: .5; cursor: default; }
button.primary { background: var(--accent); color: var(--on-color); border-color: var(--accent); }
button.sm { font-size: 12px; padding: 2px 8px; }
button.lk { white-space: nowrap; border: 0; background: transparent; padding: 0; color: var(--accent); font-size: 12px; text-decoration: underline; }
button.ex { border: 0; background: transparent; padding: 0 4px 0 0; color: var(--muted); font-size: 12px; text-decoration: none; }
button:focus-visible, input:focus-visible, select:focus-visible, summary:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
main { padding: 0 20px 80px; }
table { width: 100%; border-collapse: collapse; }
th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--line); vertical-align: top; }
th { position: sticky; top: var(--hh); z-index: 3; background: var(--bg); font-size: 12px; color: var(--muted); font-weight: 600; white-space: nowrap; border-bottom: 0; box-shadow: inset 0 -1px var(--line); }
th button { border: 0; background: transparent; padding: 0; font-size: 12px; font-weight: 600; color: var(--muted); }
th.r, td.num { text-align: right; }
td.num { font-variant-numeric: tabular-nums; white-space: nowrap; }
tbody tr:hover td { background: var(--hover); }
tr.changed td:first-child { box-shadow: inset 3px 0 var(--project); }
.name { font-weight: 600; white-space: nowrap; }
.nw { white-space: nowrap; }
.ell { display: inline-block; vertical-align: bottom; max-width: 330px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.desc { max-width: 460px; }
.dline { display: flex; align-items: baseline; }
.namecol { width: 36%; }
.dfull { max-width: 460px; white-space: normal; overflow-wrap: anywhere; }
.mono, code { font-family: ui-monospace, monospace; font-size: 12px; overflow-wrap: anywhere; }
code { background: var(--line); padding: 0 4px; border-radius: 3px; }
.tiers { display: inline-flex; border: 1px solid var(--line); border-radius: 6px; overflow: hidden; }
.tiers button { border: 0; border-radius: 0; padding: 3px 7px; font-size: 12px; background: transparent; }
.tiers button + button { border-left: 1px solid var(--line); }
.tiers button[aria-pressed="true"] { color: var(--on-color); opacity: 1; }
.tiers button[aria-pressed="true"][data-t="installed"] { background: var(--installed); }
.tiers button[aria-pressed="true"][data-t="shelved"] { background: var(--shelved); }
.tiers button[aria-pressed="true"][data-t="library"] { background: var(--library); }
.tag, .badge { display: inline-block; font-size: 11px; padding: 0 6px; border-radius: 4px; border: 1px solid var(--line); color: var(--muted); white-space: nowrap; }
.badge { margin-left: 6px; }
.v-pass { border-color: var(--pass); color: var(--pass); }
.v-warn { border-color: var(--warn); color: var(--warn); }
.v-block { border-color: var(--block); color: var(--block); }
.v-incomplete { border-color: var(--incomplete); color: var(--incomplete); }
.t-real { border-color: var(--warn); color: var(--warn); font-weight: 400; }
.chip { display: inline-block; font-size: 11px; padding: 0 6px; border-radius: 4px; border: 1px solid var(--project); color: var(--project); font-weight: 600; }
.st-active { color: var(--installed); } .st-dormant { color: var(--warn); } .st-unused { color: var(--remove); } .st-new { color: var(--accent); }
.msg { margin-top: 4px; font-size: 12px; max-width: 190px; white-space: normal; overflow-wrap: anywhere; }
.msg.done { color: var(--pass); } .msg.refused, .msg.failed, .msg.busy, .msg.blocked { color: var(--block); }
.msg.flagged, .msg.confirm_trash, .msg.confirm_replace, .msg.working { color: var(--warn); }
.spin { display: inline-block; width: 9px; height: 9px; margin-right: 4px; vertical-align: -1px; border: 2px solid currentColor; border-right-color: transparent; border-radius: 50%; animation: spin 0.8s linear infinite; }
.secs { margin-left: 4px; color: var(--muted); font-variant-numeric: tabular-nums; }
@keyframes spin { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) { .spin { animation: none; } }
.panel { margin-top: 5px; padding: 6px 8px; border: 1px solid var(--line); border-left: 3px solid var(--warn); border-radius: 6px; background: var(--card); width: 190px; max-width: 100%; font-size: 12px; white-space: normal; }
.panel p { margin: 3px 0; }
.panel label { display: block; margin: 4px 0; }
.panel input, .panel select { font-size: 12px; padding: 2px 6px; max-width: 100%; }
.panel button { margin: 4px 4px 0 0; font-size: 12px; padding: 2px 8px; }
pre.skilltext { max-height: 22rem; overflow: auto; white-space: pre-wrap; word-break: break-word; border: 1px solid var(--line); padding: 6px; background: var(--bg); font-size: 12px; }
ul.plain { margin: 3px 0; padding-left: 18px; }
input.note { width: 100%; min-width: 120px; font-size: 12px; padding: 3px 6px; }
.notetxt { font-size: 12px; cursor: pointer; border-bottom: 1px dotted var(--muted); background: transparent; border-top: 0; border-left: 0; border-right: 0; border-radius: 0; padding: 0; text-align: left; }
details summary { cursor: pointer; color: var(--muted); font-size: 12px; }
.shelves { background: var(--card); border: 1px solid var(--line); border-radius: 8px; padding: 8px 12px 6px; margin: 0 0 14px; }
.shelves .cap { margin-bottom: 4px; }
.shelves th { position: static; box-shadow: none; background: transparent; font-size: 12px; color: var(--muted); font-weight: 600; white-space: nowrap; }
.shelves td, .shelves th { padding: 4px 14px 4px 0; }
.shelves tbody tr:last-child td { border-bottom: 0; }
.shelves tr.sel td { background: var(--hover); }
.shelves td.skl { font-size: 12px; color: var(--muted); width: 40%; max-width: 0; }
.shelves .skl-line { display: flex; align-items: baseline; gap: 6px; overflow: hidden; white-space: nowrap; }
.shelves .skl-text { flex: none; }
.shelves .skl-open { white-space: normal; overflow-wrap: anywhere; }
.shelves button.lk { flex: none; }
.group { background: var(--card); border: 1px solid var(--line); border-radius: 8px; margin-bottom: 12px; }
.group h3 { margin: 0; padding: 8px 12px; font-size: 13px; border-bottom: 1px solid var(--line); display: flex; gap: 8px; align-items: center; }
.group h3 .small { font-weight: 400; }
.group ul { margin: 0; padding: 6px 12px 8px 30px; }
.group li { margin: 5px 0; }
.group.pass > summary { padding: 8px 12px; font-size: 13px; }
.group.pass > .inner { padding: 0 12px 4px; }
.group .more { padding: 0 12px 8px 30px; }
.pill { font-size: 11px; padding: 0 6px; border-radius: 9px; color: var(--on-color); }
.pill.problem { background: var(--block); } .pill.note { background: var(--library); } .pill.ok { background: var(--pass); }
.empty { padding: 28px 8px; text-align: center; color: var(--muted); }
"""

_PAGE_JS = r"""
'use strict';
const TIERS = ['installed', 'shelved', 'library'];
const TIER_ORDER = { installed: 0, shelved: 1, library: 2, leftover: 3 };
const DESC_CUT = 90;
const SHELF_LIMIT_WARN = 0.9;
// Install folders by the harness that reads them (R45a).
const HARNESS_FOLDERS = [['/.claude/skills', 'Claude Code'], ['/.agents/skills', 'shared']];
const STATE_TIPS = {
  new: 'installed under 7 days ago', active: 'used in the last 90 days',
  dormant: 'used, but not in the last 90 days', unused: 'never used',
};
// The token comes in the address once; it moves into this tab's sessionStorage and
// leaves the address and the history entry, and a reload takes it back from there.
const token = (() => {
  let kept = '';
  try { kept = sessionStorage.getItem('skillm-token') || ''; } catch (_) { kept = ''; }
  const given = new URLSearchParams(location.search).get('token');
  if (given) {
    try { sessionStorage.setItem('skillm-token', given); } catch (_) { /* kept in memory only */ }
    history.replaceState(null, '', location.pathname);
    return given;
  }
  return kept;
})();
let data = null;
let rows = [];
const pinned = new Set();
const states = new Map();
const rowEls = new Map();
const filters = { text: '', tier: '', state: '', origin: '', installer: '', shelf: '', differs: false };
// The default order: installed, shelved, library, then by name (R45a).
let sortKey = 'tier';
let sortDir = 1;
let working = false;
let lastTopic = '';
let skillTexts = new Map();

// Invisible format characters (Unicode Cf: bidi controls, joiners and the like) show
// as their code point, so a name or a path cannot pass for another one. Display only:
// what a request carries is the value as it is.
const INVISIBLE = /\p{Cf}/gu;
function showable(text) {
  return String(text).replace(INVISIBLE, (c) => '\u27e8U+' + c.codePointAt(0).toString(16).toUpperCase().padStart(4, '0') + '\u27e9');
}
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = showable(text);
  return node;
}
function add(parent, ...kids) {
  for (const kid of kids) if (kid) parent.append(kid);
  return parent;
}
function button(label, onClick, opts) {
  const cls = [opts && opts.primary ? 'primary' : '', opts && opts.cls ? opts.cls : ''].filter(Boolean).join(' ');
  const node = el('button', cls, label);
  node.type = 'button';
  if (opts && opts.disabled) node.disabled = true;
  if (opts && opts.pressed !== undefined) node.setAttribute('aria-pressed', String(opts.pressed));
  if (opts && opts.tier) node.dataset.t = opts.tier;
  node.addEventListener('click', onClick);
  return node;
}
function field(label, input) {
  const wrap = el('label', '', label + ' ');
  wrap.append(input);
  return wrap;
}
function fmt(n) { return String(Math.round(n)).replace(/\B(?=(\d{3})+(?!\d))/g, '\u00a0'); }
function tokensText(n) { return n === null || n === undefined ? '-' : '~' + fmt(n); }
function dateOf(text) { return text ? text.slice(0, 10) : 'never'; }
// A description as one line: whitespace folded, cut with an ellipsis (R45a).
function cutLine(text, max) {
  const line = String(text || '').replace(/\s+/g, ' ').trim();
  return line.length > max ? line.slice(0, max - 1).trimEnd() + '\u2026' : line;
}
function harnessNames(folders) {
  const names = folders.map((f) => {
    const hit = HARNESS_FOLDERS.find(([tail]) => f.endsWith(tail));
    return hit ? hit[1] : f;
  });
  return [...new Set(names)].join(', ');
}
function setCount(tab, text, bad) {
  const node = document.getElementById('c-' + tab);
  if (!node) return;
  node.textContent = text;
  node.className = 'count' + (bad ? ' bad' : '');
}
function syncHeaderHeight() {
  const hdr = document.getElementById('hdr');
  if (hdr) document.documentElement.style.setProperty('--hh', hdr.offsetHeight + 'px');
}
if (typeof window !== 'undefined') window.addEventListener('resize', syncHeaderHeight);
// The line of a description with its expand control; opened, it shows the full text
// and the skill's folder, which are shown nowhere else (R45a).
function descBlock(row, st, redraw, prefix) {
  const open = Boolean(st.open);
  const box = el('div');
  const head = el('div', 'dline');
  const toggle = button(open ? '\u25be' : '\u25b8', () => { st.open = !open; redraw(); }, { cls: 'ex' });
  toggle.setAttribute('aria-expanded', String(open));
  toggle.setAttribute('aria-label', (open ? 'hide' : 'show') + ' the full description and the folder of ' + row.name);
  const line = open ? '' : cutLine(row.description, DESC_CUT);
  add(head, toggle, el('span', open ? 'small' : 'small ell', [prefix, line].filter(Boolean).join(' \u00b7 ')));
  box.append(head);
  if (open) {
    if (row.description) box.append(el('div', 'small dfull', row.description));
    box.append(el('div', 'mono muted', row.folder));
  }
  return box;
}

async function api(path, body) {
  const options = { headers: { 'X-Skillm-Token': token } };
  if (body !== undefined) {
    options.method = 'POST';
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  try {
    const response = await fetch(path, options);
    let json = null;
    try { json = await response.json(); } catch (err) { json = null; }
    return { ok: response.ok, status: response.status, json };
  } catch (err) {
    return { ok: false, status: 0, json: { error: 'the dashboard cannot be reached: ' + err } };
  }
}

// Rows

function stateOf(name) {
  if (!states.has(name)) states.set(name, {});
  return states.get(name);
}
function visible(row) {
  if (pinned.has(row.name)) return true;
  const f = filters;
  if (f.tier && row.tier !== f.tier) return false;
  if (f.state && row.state !== f.state) return false;
  if (f.origin && row.origin !== f.origin) return false;
  if (f.installer && row.installer.name !== f.installer) return false;
  if (f.shelf && !onShelf(row, f.shelf)) return false;
  if (f.differs && !row.suggestion) return false;
  if (f.text) {
    const hay = [row.name, row.description, row.folder, row.note].join(' ').toLowerCase();
    if (!hay.includes(f.text.toLowerCase())) return false;
  }
  return true;
}
const sorters = {
  name: (r) => r.name.toLowerCase(),
  tier: (r) => (TIER_ORDER[r.tier] === undefined ? 9 : TIER_ORDER[r.tier]),
  suggestion: (r) => r.suggestion || '',
  uses: (r) => r.uses.total,
  last_used: (r) => r.last_used || '',
  state: (r) => r.state,
  tokens: (r) => (r.tokens === null ? -1 : r.tokens),
  installed: (r) => r.installed_at || '',
  note: (r) => (r.note || '').toLowerCase(),
};
function sortedRows() {
  const key = sorters[sortKey];
  return rows.filter(visible).sort((a, b) => {
    const x = key(a), y = key(b);
    if (x < y) return -sortDir;
    if (x > y) return sortDir;
    const n = a.name.toLowerCase(), m = b.name.toLowerCase();
    if (n !== m) return n < m ? -1 : 1;
    return a.name < b.name ? -1 : a.name > b.name ? 1 : 0;
  });
}

function reviewNameCell(row) {
  const cell = el('td', 'namecol');
  const st = stateOf(row.name);
  const title = el('div', 'name');
  title.append(el('span', '', row.name));
  if (row.real_folder) title.append(el('span', 'tag t-real badge', 'real folder'));
  if (row.broken) title.append(el('span', 'tag v-block badge', 'broken'));
  cell.append(title);
  cell.append(descBlock(row, st, () => refreshRow(row.name), row.origin));
  if (row.conflict) cell.append(el('div', 'small warnings', row.conflict));
  return cell;
}

function tierCell(row) {
  const cell = el('td');
  const st = stateOf(row.name);
  if (row.tier === 'leftover') {
    cell.append(el('div', '', 'leftover'));
    cell.append(button('remove leftover', () => removeLeftover(row), { disabled: working }));
  } else if (!(st.prompt && st.prompt.kind === 'blocked')) {
    cell.append(tierControl(row, (tier) => onTier(row, tier), working));
  }
  if (st.prompt) cell.append(promptPanel(row, st));
  if (st.message) cell.append(msgLine(st));
  if (st.notes && st.notes.length) {
    const list = el('ul', 'plain small muted');
    for (const note of st.notes) list.append(el('li', '', note));
    cell.append(list);
  }
  if (st.undo) cell.append(button('undo', () => undo(row, st.undo), { disabled: working }));
  if (st.noUndo) cell.append(el('div', 'small muted', 'No undo: ' + st.noUndo));
  return cell;
}

function promptPanel(row, st) {
  const p = st.prompt;
  const panel = el('div', 'panel');
  if (p.kind === 'shelve') return shelvePanel(panel, row, st);
  if (p.kind === 'trash') {
    panel.append(el('p', '', st.message));
    add(panel,
      button('Move to the trash', () => request(row, Object.assign({}, p.payload, { trash_ok: true })), { primary: true, disabled: working }),
      button('Cancel', () => closePrompt(row)));
    return panel;
  }
  return scanPanel(panel, row, st);
}

function shelvePanel(panel, row, st) {
  const topics = data.topics.map((t) => t.topic);
  const select = el('select');
  select.setAttribute('aria-label', 'topic');
  const preset = row.last_shelf || lastTopic || topics[0] || '';
  for (const topic of topics) {
    const option = el('option', '', topic);
    option.value = topic;
    if (topic === preset) option.selected = true;
    select.append(option);
  }
  const fresh = el('input');
  fresh.placeholder = 'or a new topic';
  if (preset && !topics.includes(preset)) fresh.value = preset;
  const hint = el('input');
  hint.placeholder = 'optional hint';
  hint.maxLength = 300;
  add(panel, el('p', '', 'Shelve ' + row.name + ' on which topic?'),
    field('Topic', select), field('New topic', fresh), field('Hint', hint));
  const go = button('Shelve', () => {
    const topic = (fresh.value.trim() || select.value || '').trim();
    if (!/^[a-z0-9]+(-[a-z0-9]+)*$/.test(topic)) {
      st.message = 'A topic is lowercase letters, digits and hyphens.';
      st.status = 'refused';
      refreshRow(row.name);
      return;
    }
    lastTopic = topic;
    const payload = { tier: 'shelved', topic };
    if (hint.value.trim()) payload.hint = hint.value.trim();
    request(row, payload);
  }, { primary: true, disabled: working });
  add(panel, go, button('Cancel', () => closePrompt(row)));
  return panel;
}

function scanPanel(panel, row, st) {
  const p = st.prompt;
  const scan = p.scan || {};
  const id = scan.result_id ? ' (result ' + scan.result_id + ')' : '';
  panel.append(el('p', '', 'Scan: ' + (scan.verdict || scan.scanner || 'refused') + id));
  if (scan.findings && scan.findings.length) {
    const list = el('ul', 'plain small');
    for (const line of scan.findings) list.append(el('li', '', line));
    panel.append(list);
  }
  if (scan.notes && scan.notes.length) {
    const list = el('ul', 'plain small muted');
    for (const line of scan.notes) list.append(el('li', '', line));
    panel.append(list);
  }
  panel.append(button('Show SKILL.md', () => showSkillText(row, scan)));
  if (p.kind === 'flagged' && scan.result_id) {
    const payload = Object.assign({}, p.payload, { result_id: scan.result_id });
    add(panel,
      button('Confirm and go on', () => request(row, payload, '/api/confirm'), { primary: true, disabled: working }),
      button('Cancel', () => closePrompt(row)));
  } else {
    panel.append(button('Close', () => closePrompt(row)));
  }
  const shown = skillTexts.get(textKey(row, scan));
  if (shown) panel.append(el('pre', 'skilltext', shown));
  return panel;
}

function buildRow(row) {
  const tr = el('tr', pinned.has(row.name) ? 'changed' : '');
  const uses = row.uses;
  const suggestion = el('td');
  if (row.suggestion) suggestion.append(el('span', 'chip', row.suggestion));
  const used = el('td', 'num', String(uses.total));
  used.append(el('div', 'small', uses.claude + ' CC \u00b7 ' + uses.codex + ' Cx'));
  const state = el('td', 'st-' + row.state, row.state);
  if (STATE_TIPS[row.state]) state.setAttribute('title', STATE_TIPS[row.state]);
  const tokens = el('td', 'num', tokensText(row.tokens));
  if (row.idle_tokens !== null && row.tier !== 'installed') {
    tokens.append(el('span', 'small', ' (' + tokensText(row.idle_tokens) + ' installed)'));
  }
  add(tr, reviewNameCell(row), tierCell(row), suggestion, used,
    el('td', 'small nw', dateOf(row.last_used)), state, tokens, installedCell(row), noteCell(row));
  return tr;
}

function installedCell(row) {
  const cell = el('td');
  cell.append(el('div', 'small nw', row.installer.name + ' \u00b7 ' + dateOf(row.installed_at)));
  if (row.tier === 'shelved') cell.append(el('div', 'small nw', 'via its shelf'));
  else if (row.install_folders.length) cell.append(el('div', 'small nw', 'in: ' + harnessNames(row.install_folders)));
  if (row.leftover_folders.length) cell.append(el('div', 'small nw', 'leftover in ' + harnessNames(row.leftover_folders)));
  if (row.installer.evidence) {
    const details = el('details');
    add(details, el('summary', '', 'evidence'), el('div', 'mono small', row.installer.evidence));
    cell.append(details);
  }
  return cell;
}

// A note is behind a `+ note` link; a saved one shows as text and opens on a click.
function noteCell(row) {
  const cell = el('td');
  const st = stateOf(row.name);
  if (!st.noteOpen) {
    const open = () => { st.noteOpen = true; refreshRow(row.name); };
    if (row.note) {
      const text = el('button', 'notetxt', row.note);
      text.type = 'button';
      text.setAttribute('title', 'click to edit');
      text.addEventListener('click', open);
      cell.append(text);
    } else {
      cell.append(button('+ note', open, { cls: 'lk' }));
    }
    return cell;
  }
  const input = el('input', 'note');
  input.value = row.note || '';
  input.maxLength = 2000;
  input.placeholder = 'note';
  input.setAttribute('aria-label', 'note for ' + row.name);
  const status = el('div', 'small muted');
  // Replacing the row blurs the field, whose blur handler closes again: close once.
  const close = () => { if (!st.noteOpen) return; st.noteOpen = false; refreshRow(row.name); };
  input.addEventListener('change', async () => {
    const res = await api('/api/note', { name: row.name, text: input.value });
    if (res.ok && res.json.status === 'done') {
      row.note = input.value.trim() || null;
      close();
      return;
    }
    status.textContent = showable(res.json && res.json.message ? res.json.message : (res.json && res.json.error) || 'not saved');
  });
  input.addEventListener('blur', () => { if (input.value.trim() === (row.note || '')) close(); });
  input.addEventListener('keydown', (event) => { if (event.key === 'Escape') close(); });
  add(cell, input, status);
  setTimeout(() => input.focus(), 0);
  return cell;
}

function refreshRow(name) {
  const old = rowEls.get(name);
  const row = rows.find((r) => r.name === name);
  if (!old || !row) return;
  const fresh = buildRow(row);
  old.replaceWith(fresh);
  rowEls.set(name, fresh);
}
function refreshAll() { for (const row of rows) refreshRow(row.name); }

function renderTable() {
  const body = document.getElementById('rows');
  body.replaceChildren();
  rowEls.clear();
  const shown = sortedRows();
  for (const row of shown) {
    const tr = buildRow(row);
    rowEls.set(row.name, tr);
    body.append(tr);
  }
  document.getElementById('empty').hidden = shown.length > 0;
  if (reviewCount) reviewCount.textContent = shown.length + ' of ' + rows.length;
}

// Changes

function setWorking(on) {
  working = on;
  refreshAll();
}

// A running change (R24e, D109): the row shows a spinner, the seconds elapsed and the
// step the server reports. A step stays at least 2 s, and 0,25 s more for each word
// past 8, before the next step or the result replaces it; steps and the result wait in
// a queue. The first text is a placeholder and has no minimum.
const STEP_MIN_MS = 2000;
const STEP_WORD_MS = 250;
const STEP_FREE_WORDS = 8;
const STEP_POLL_MS = 500;
function stepHold(text) {
  const words = String(text).trim().split(/\s+/).length;
  return STEP_MIN_MS + Math.max(0, words - STEP_FREE_WORDS) * STEP_WORD_MS;
}
function startWork(st, redraw, scanning) {
  const work = { queue: [], seen: new Set(), shownAt: 0, hold: 0, timer: null, idle: null, over: false };
  st.status = 'working';
  st.message = scanning ? 'Checking the stored scan\u2026' : 'Working\u2026';
  st.workStart = Date.now();
  work.pump = () => {
    clearTimeout(work.timer);
    work.timer = null;
    const wait = work.shownAt + work.hold - Date.now();
    if (wait > 0) {
      if (work.queue.length || work.idle) work.timer = setTimeout(work.pump, wait);
      return;
    }
    if (work.queue.length) {
      st.message = work.queue.shift();
      work.shownAt = Date.now();
      work.hold = stepHold(st.message);
      redraw();
      if (work.queue.length || work.idle) work.timer = setTimeout(work.pump, work.hold);
    } else if (work.idle) {
      work.idle();
    }
  };
  work.push = (text) => {
    if (!text || work.seen.has(text)) return;
    work.seen.add(text);
    work.queue.push(text);
    work.pump();
  };
  work.poller = setInterval(async () => {
    const res = await api('/api/progress?task=change');
    if (!work.over && res.ok && res.json && res.json.running) work.push(res.json.text);
  }, STEP_POLL_MS);
  work.ticker = setInterval(redraw, 1000);
  return work;
}
// The result is in: stop asking, queue the steps it lists, and resolve once the last
// step has had its time; the seconds keep counting until then.
function endWork(work, steps) {
  work.over = true;
  clearInterval(work.poller);
  for (const text of steps || []) work.push(text);
  return new Promise((resolve) => {
    work.idle = () => {
      clearInterval(work.ticker);
      resolve();
    };
    work.pump();
  });
}
// One change's message; while it works it carries the spinner and the seconds.
function msgLine(st) {
  const cls = 'msg ' + (st.status || '');
  if (st.status !== 'working') return el('div', cls, st.message);
  const box = el('div', cls);
  const spin = el('span', 'spin');
  spin.setAttribute('aria-hidden', 'true');
  const seconds = Math.max(0, Math.floor((Date.now() - (st.workStart || Date.now())) / 1000));
  add(box, spin, el('span', 'step', st.message), el('span', 'secs', seconds + ' s'));
  return box;
}
function textKey(row, scan) {
  return scan.text_id ? 'result:' + scan.text_id : 'folder:' + row.name + ':' + row.folder;
}
function closePrompt(row) {
  const st = stateOf(row.name);
  if (st.prompt && st.prompt.scan) skillTexts.delete(textKey(row, st.prompt.scan));
  st.prompt = null;
  st.message = '';
  refreshRow(row.name);
}
function onTier(row, tier) {
  const st = stateOf(row.name);
  st.undo = null;
  st.noUndo = null;
  if (tier === 'shelved') {
    st.prompt = { kind: 'shelve' };
    st.message = '';
    refreshRow(row.name);
    return;
  }
  if (tier === row.tier) {
    st.message = row.name + ' is already ' + tier + '.';
    st.status = 'done';
    refreshRow(row.name);
    return;
  }
  request(row, { tier });
}
function undo(row, undoBody) {
  const st = stateOf(row.name);
  st.undo = null;
  request(row, undoBody, '/api/change', true);
}

async function request(row, payload, path, isUndo) {
  const st = stateOf(row.name);
  const body = isUndo ? payload : Object.assign({ name: row.name, shown_tier: row.tier, shown_folder: row.folder }, payload);
  const scanning = row.origin === 'third-party' && body.tier !== 'library';
  const work = startWork(st, () => refreshRow(row.name), scanning);
  st.prompt = null;
  st.notes = [];
  setWorking(true);
  const res = await api(path || '/api/change', body);
  await endWork(work, res.json && res.json.steps);
  setWorking(false);
  handle(row, body, res);
}

function handle(row, body, res) {
  const st = stateOf(row.name);
  const result = res.json || {};
  if (!res.ok && !result.status) {
    st.message = result.error || 'The request failed.';
    st.status = 'failed';
  } else {
    st.message = result.message || '';
    st.status = result.status;
    st.notes = result.notes || [];
    if (result.status === 'done' || result.status === 'unchanged') applyResult(row, result);
    if (result.status === 'confirm_trash') st.prompt = { kind: 'trash', payload: payloadOf(body) };
    if (result.status === 'flagged') st.prompt = { kind: 'flagged', scan: result.scan, payload: payloadOf(body) };
    if (result.status === 'blocked') st.prompt = { kind: 'blocked', scan: result.scan, payload: payloadOf(body) };
  }
  refreshRow(row.name);
  refreshSummary();
}
function payloadOf(body) {
  const payload = { tier: body.tier };
  if (body.topic) payload.topic = body.topic;
  if (body.hint) payload.hint = body.hint;
  return payload;
}
function applyResult(row, result) {
  const st = stateOf(row.name);
  st.undo = result.undo;
  st.noUndo = result.no_undo;
  if (result.removed) {
    st.message = result.message;
    return;
  }
  if (result.row) {
    const at = rows.findIndex((r) => r.name === row.name);
    if (at >= 0) rows[at] = result.row;
    pinned.add(row.name);
  }
}
async function removeLeftover(row) {
  const st = stateOf(row.name);
  setWorking(true);
  const res = await api('/api/leftover', { name: row.name, folder: row.leftover_folders[0] || '' });
  setWorking(false);
  const result = res.json || {};
  st.message = result.message || result.error || '';
  st.status = result.status || 'failed';
  st.noUndo = result.no_undo;
  refreshRow(row.name);
  refreshSummary();
}
async function showSkillText(row, scan) {
  // A result that waits shows the text its scan read, by the result's id; any other
  // view reads the folder the name leads to now.
  const query = scan.text_id ? 'result=' + encodeURIComponent(scan.text_id)
    : 'name=' + encodeURIComponent(row.name) + '&folder=' + encodeURIComponent(row.folder);
  const res = await api('/api/skill-text?' + query);
  const text = res.json && res.json.text !== null && res.json.text !== undefined ? res.json.text : (res.json && res.json.problem) || 'SKILL.md cannot be shown.';
  skillTexts.set(textKey(row, scan), text);
  refreshRow(row.name);
}

// The page

function barSegment(cls, width) {
  const part = el('span', cls);
  part.style.width = Math.max(0, Math.min(100, width)) + '%';
  return part;
}
function swatch(cls, text) {
  const item = el('span', 'nowrap');
  add(item, el('i', 'sw ' + cls), document.createTextNode(showable(text)));
  return item;
}
// A listing time as the owner's local date and time.
function whenText(iso) {
  const t = new Date(iso);
  if (!iso || Number.isNaN(t.getTime())) return 'an unknown time';
  const two = (n) => String(n).padStart(2, '0');
  return t.getFullYear() + '-' + two(t.getMonth() + 1) + '-' + two(t.getDate()) + ' ' + two(t.getHours()) + ':' + two(t.getMinutes());
}
function listingBar(line, scale) {
  const bar = el('div', 'bar');
  if (line.state !== 'ok') return bar;
  bar.setAttribute('role', 'img');
  bar.setAttribute('aria-label', line.name + ' skill listing');
  bar.append(barSegment('s1', 100 * line.installed.tokens / scale));
  bar.append(barSegment('s2', 100 * line.shelves.tokens / scale));
  bar.append(barSegment('s3', 100 * line.other.tokens / scale));
  if (line.budget_tokens) {
    const marker = el('div', 'marker');
    marker.style.left = (100 * line.budget_tokens / scale) + '%';
    bar.append(marker);
  }
  return bar;
}
function listingDetail(line) {
  const detail = el('span', 'ldet');
  if (line.state !== 'ok') {
    detail.textContent = showable(line.message || 'no session yet; open it once');
    return detail;
  }
  const part = (cls, label, g) => swatch(cls, label + ' ' + g.entries + ' ' + (g.entries === 1 ? 'skill ' : 'skills ') + tokensText(g.tokens));
  // The same parts for every harness (R24c); one without a budget adds that, no limit.
  add(detail, part('s1', 'installed', line.installed), document.createTextNode(' · '),
    part('s2', 'shelves', line.shelves), document.createTextNode(' · '),
    part('s3', 'not managed by skillm', line.other));
  if (!line.budget_tokens) {
    detail.append(document.createTextNode(' · session ' + whenText(line.time) + ' · no known budget'));
  }
  return detail;
}
function listingFigure(line) {
  const fig = el('span', 'lfig');
  if (line.state !== 'ok') return fig;
  let text = tokensText(line.tokens);
  if (line.budget_tokens) {
    const share = line.chars / (line.budget_tokens * 4);
    text += ' / ' + tokensText(line.budget_tokens) + ' · ' + Math.round(100 * share) + ' %';
    fig.className = 'lfig' + (line.over_budget ? ' over' : line.near_budget ? ' warnings' : '');
  }
  fig.textContent = text;
  return fig;
}
// The line under Claude Code's: the budget warning, the session, the refresh control.
function listingSub(line, say) {
  const sub = el('span', 'lsub');
  if (line.state === 'ok') {
    if (line.near_budget) {
      sub.append(el('span', line.over_budget ? 'over' : 'warnings',
        'at ' + Math.round(100 * line.chars / (line.budget_tokens * 4)) + ' % of the budget; entries past it get cut'));
      sub.append(document.createTextNode(' · '));
    }
    sub.append(document.createTextNode('from the session of ' + whenText(line.time) + ' · ' + line.entries + ' entries · '));
  }
  const refresh = button('Refresh', refreshListing, { cls: 'lk' });
  refresh.id = 'refresh';
  refresh.title = 'Read the newest session log of each app again';
  const said = el('span', 'small', say || '');
  said.id = 'refresh-msg';
  add(sub, refresh, document.createTextNode(' '), said);
  return sub;
}
function listingRow(line, scale, say) {
  const row = el('div', 'lrow');
  add(row, el('span', 'lname', line.name), listingBar(line, scale), listingFigure(line), listingDetail(line));
  if (line.harness === 'claude') row.append(listingSub(line, say));
  return row;
}
function renderListing(listing, say) {
  const box = document.getElementById('listing');
  box.replaceChildren();
  const sizes = listing.lines.map((l) => Math.max(l.tokens || 0, l.budget_tokens || 0));
  const scale = Math.max(1, ...sizes) * 1.1;
  for (const line of listing.lines) box.append(listingRow(line, scale, say));
  if (listing.note) box.append(el('div', 'small warnings', listing.note));
  renderSide();
}
// Read the newest session of each app again, and say whether anything newer came.
async function refreshListing() {
  const res = await api('/api/listing');
  if (!res.ok || !res.json || !data) return;
  const key = (l) => [l.state, l.session, l.time, l.entries, l.chars].join('|');
  const same = res.json.lines.map(key).join(';') === data.listing.lines.map(key).join(';');
  data.listing = res.json;
  renderListing(data.listing, same ? 'read again: no newer session than the ones above' : 'read again: newer sessions read');
  setTimeout(() => { const m = document.getElementById('refresh-msg'); if (m) m.textContent = ''; }, 3500);
}
// The right of the strip: the counts and the scan endpoint in small text (R45a).
function renderSide() {
  const side = document.getElementById('side');
  side.replaceChildren();
  add(side, el('span', 'small', tierCounts.installed + ' installed · ' + tierCounts.shelved + ' shelved'),
    el('span', 'small', 'Model scans started from this page go to ' + data.scan_endpoint + '.'));
  syncHeaderHeight();
}
let tierCounts = { installed: 0, shelved: 0 };
function countTiers(list) {
  return { installed: list.filter((r) => r.tier === 'installed').length, shelved: list.filter((r) => r.tier === 'shelved').length };
}
// The topic shelves as a table above the skill table on Review and Skills: each
// shelf's skills on one line with "+N more", and each form's description length
// out of the limit (R24h, R45a). Every name goes in as text.
const shelfOpen = new Set();
let shelfLines = [];
let shelfFilter = () => '';
let shelfTopics = [];
function skillsCell(t) {
  const cell = el('td', 'skl');
  const names = t.names;
  const more = el('button', 'lk shelf-more');
  more.type = 'button';
  const open = shelfOpen.has(t.topic);
  more.setAttribute('aria-expanded', String(open));
  more.setAttribute('aria-label', (open ? 'show fewer' : 'show all') + ' skills of shelf-' + t.topic);
  more.addEventListener('click', () => {
    if (shelfOpen.has(t.topic)) shelfOpen.delete(t.topic); else shelfOpen.add(t.topic);
    drawShelves(shelfTopics);
  });
  if (open) {
    more.textContent = 'show fewer ▴';
    add(cell, el('span', 'skl-open', names.join(', ')), document.createTextNode(' '), more);
    return cell;
  }
  const line = el('div', 'skl-line');
  const text = el('span', 'skl-text', names.join(', '));
  more.hidden = true;
  add(line, text, more);
  cell.append(line);
  shelfLines.push({ line, text, more, names });
  return cell;
}
// One line per shelf: as many names as fit the cell, then "+N more"; measured after layout.
function fitShelves() {
  for (const { line, text, more, names } of shelfLines) {
    if (!line.clientWidth) continue;
    text.textContent = names.join(', ');
    more.hidden = true;
    if (line.scrollWidth <= line.clientWidth) continue;
    more.hidden = false;
    let k = names.length;
    for (; k > 0; k--) {
      text.textContent = names.slice(0, k).join(', ') + ',';
      more.textContent = '+' + (names.length - k) + ' more ▸';
      if (line.scrollWidth <= line.clientWidth) break;
    }
    if (k === 0) { text.textContent = ''; more.textContent = '+' + names.length + ' more ▸'; }
  }
}
if (typeof window !== 'undefined') window.addEventListener('resize', fitShelves);
function shelvesBox(topics) {
  const box = el('div', 'shelves');
  if (!topics.length) {
    add(box, el('div', 'small', 'No topic shelves yet.'));
    return box;
  }
  const table = el('table');
  const head = el('tr');
  const labels = [['Shelf', ''], ['Skills', ''], ['Description, Claude Code', 'r'], ['Description, Codex and Antigravity', 'r']];
  for (const [label, cls] of labels) head.append(el('th', cls, label));
  const thead = el('thead');
  thead.append(head);
  const body = el('tbody');
  for (const t of topics) {
    const tr = el('tr', shelfFilter() === t.topic ? 'sel' : '');
    tr.append(el('td', 'name', 'shelf-' + t.topic), skillsCell(t));
    for (const form of ['claude', 'shared']) {
      const high = t.lengths[form] > t.limit * SHELF_LIMIT_WARN;
      tr.append(el('td', 'num' + (high ? ' warnings' : ''), t.lengths[form] + ' of ' + t.limit));
    }
    body.append(tr);
  }
  add(table, thead, body);
  add(box, el('div', 'small cap', 'Topic shelves: description length of each shelf, by form, out of the limit.'), table);
  return box;
}
// Fill the shelves box of the open tab again (after a change, or a "+N more" click).
function drawShelves(topics) {
  shelfTopics = topics;
  const holder = document.getElementById('shelves-box');
  if (!holder) return;
  shelfLines = [];
  holder.replaceChildren(shelvesBox(topics));
  fitShelves();
  syncHeaderHeight();
}
function shelfSelect(current, onChange) {
  const select = el('select');
  select.setAttribute('aria-label', 'shelf');
  const add1 = (value, label) => {
    const o = el('option', '', label);
    o.value = value;
    select.append(o);
  };
  add1('', 'Any shelf');
  for (const t of shelfTopics) add1(t.topic, 'shelf-' + t.topic);
  add1('__none', 'not on a shelf');
  select.value = current;
  select.addEventListener('change', () => { onChange(select.value); drawShelves(shelfTopics); });
  return select;
}
// A row's shelf filter: one shelf's topic, or "not on a shelf".
function onShelf(row, wanted) {
  const topic = String(row.shelf || '').replace(/^shelf-/, '');
  return wanted === '__none' ? !topic : topic === wanted;
}
async function refreshSummary() {
  const res = await api('/api/summary');
  if (!res.ok || !res.json) return;
  data.topics = res.json.topics;
  data.listing = res.json.listing;
  tierCounts = countTiers(rows);
  renderListing(data.listing);
  drawShelves(data.topics);
  setCount('review', String(rows.length));
}
// After a change on the Skills or Health tab the header, which every tab shows, is
// redrawn from fresh data, not from the rows of the last Review load (R24c). Only the
// header figures and the shelves are taken; the Review rows are read again when that
// tab opens.
async function refreshHeader() {
  const res = await api('/api/data');
  if (!res.ok || !res.json || !data) return;
  data.topics = res.json.topics;
  data.listing = res.json.listing;
  tierCounts = countTiers(res.json.rows);
  renderListing(data.listing);
  drawShelves(data.topics);
  setCount('review', String(res.json.rows.length));
}

let reviewCount = null;
function filterControls() {
  const bar = el('div', 'filters');
  const text = el('input');
  text.type = 'search';
  text.size = 28;
  text.placeholder = 'filter by text';
  const choice = (key, label, any, values) => {
    const select = el('select');
    select.setAttribute('aria-label', label);
    const first = el('option', '', any);
    first.value = '';
    select.append(first);
    for (const v of values) { const o = el('option', '', v); o.value = v; select.append(o); }
    select.addEventListener('change', () => { filters[key] = select.value; changed(); });
    return select;
  };
  const installers = [...new Set(rows.map((r) => r.installer.name))].sort();
  const differs = el('input');
  differs.type = 'checkbox';
  differs.addEventListener('change', () => { filters.differs = differs.checked; changed(); });
  text.addEventListener('input', () => { filters.text = text.value; changed(); });
  reviewCount = el('span', 'small');
  add(bar, text, choice('tier', 'tier', 'All tiers', ['installed', 'shelved', 'library', 'leftover']),
    choice('state', 'state', 'Any state', ['new', 'active', 'dormant', 'unused']),
    choice('origin', 'origin', 'Any origin', [...new Set(['own', 'third-party', ...rows.map((r) => r.origin)])]),
    choice('installer', 'installer', 'Any installer', installers),
    shelfSelect(filters.shelf, (v) => { filters.shelf = v; changed(); }),
    field('tier differs from the suggestion', differs), el('span', 'spacer'), reviewCount);
  return bar;
}
function changed() {
  pinned.clear();
  renderTable();
}
function tableHead() {
  const cols = [['name', 'Skill', false, 'namecol'], ['tier', 'Tier'], ['suggestion', 'Suggestion'], ['uses', 'Uses', true],
    ['last_used', 'Last used'], ['state', 'State'], ['tokens', 'Tokens', true], ['installed', 'Installed'], ['note', 'Note']];
  const tr = el('tr');
  for (const [key, label, num, cls] of cols) {
    const th = el('th', [num ? 'r' : '', cls || ''].filter(Boolean).join(' '));
    th.scope = 'col';
    th.setAttribute('aria-sort', sortKey === key ? (sortDir < 0 ? 'descending' : 'ascending') : 'none');
    th.append(button(label + (sortKey === key ? (sortDir < 0 ? ' \u25bc' : ' \u25b2') : ''), () => {
      if (sortKey === key) sortDir = -sortDir; else { sortKey = key; sortDir = key === 'tokens' || key === 'uses' || key === 'last_used' ? -1 : 1; }
      buildTable();
    }));
    tr.append(th);
  }
  return tr;
}
function buildTable() {
  const holder = document.getElementById('table');
  holder.replaceChildren();
  const table = el('table');
  const head = el('thead');
  head.append(tableHead());
  const body = el('tbody');
  body.id = 'rows';
  add(table, head, body);
  holder.append(table);
  renderTable();
}

function buildHeader() {
  const meta = document.getElementById('meta');
  meta.textContent = showable(data.usage.text);
  meta.setAttribute('title', showable(data.usage.text));
  const strip = document.getElementById('strip');
  strip.replaceChildren();
  const listing = el('div', 'listings');
  listing.id = 'listing';
  const side = el('div', 'side');
  side.id = 'side';
  add(strip, listing, side);
}

function build() {
  const app = document.getElementById('app');
  app.replaceChildren();
  buildHeader();
  if (data.warnings.length) {
    const list = el('ul', 'plain warnings small');
    for (const w of data.warnings) list.append(el('li', '', w));
    app.append(list);
  }
  if (!data.trash_available) app.append(el('p', 'small warnings', 'No trash-put command: moves that send a real folder to the trash are refused.'));
  const holder = el('div');
  holder.id = 'table';
  const empty = el('p', 'empty', 'No skill matches.');
  empty.id = 'empty';
  empty.hidden = true;
  const shelves = el('div');
  shelves.id = 'shelves-box';
  shelfTopics = data.topics;
  shelfFilter = () => filters.shelf;
  add(app, filterControls(), shelves, holder, empty);
  tierCounts = countTiers(rows);
  renderListing(data.listing);
  drawShelves(data.topics);
  setCount('review', String(rows.length));
  buildTable();
  syncHeaderHeight();
}

async function done() {
  const res = await api('/api/done', {});
  if (res.ok) {
    try { sessionStorage.removeItem('skillm-token'); } catch (_) { /* nothing kept */ }
  }
  const app = document.getElementById('app');
  app.replaceChildren(el('p', '', res.ok ? 'The dashboard has stopped. You can close this tab.' : 'Done failed: ' + ((res.json && res.json.error) || res.status)));
}

// While a tab builds its data the page asks the server what it is doing and says so
// (R45), with the seconds it has waited, so it never sits on a bare "Loading.".
function watchProgress(task) {
  const started = Date.now();
  let stopped = false;
  const tick = async () => {
    const res = await api('/api/progress?task=' + encodeURIComponent(task));
    const box = document.getElementById('loading');
    if (stopped || !box) return;
    const said = res.ok && res.json && res.json.text ? res.json.text : 'Loading';
    const seconds = Math.round((Date.now() - started) / 1000);
    box.textContent = said + (seconds >= 1 ? ' (' + seconds + ' s)' : '');
  };
  const timer = setInterval(tick, 500);
  tick();
  return () => { stopped = true; clearInterval(timer); };
}

async function load() {
  const stop = watchProgress('review');
  const res = await api('/api/data');
  stop();
  if (!res.ok || !res.json) {
    document.getElementById('app').replaceChildren(el('p', 'over', (res.json && res.json.error) || 'The data cannot be read.'));
    return;
  }
  data = res.json;
  rows = data.rows;
  pinned.clear();
  states.clear();
  build();
  if (!countsAsked) { countsAsked = true; loadCounts(); }
}
// The tab counts need every tab's size, so the page asks once, at the start, for the
// two other tabs' data and keeps only their counts; opening a tab still reads it fresh.
let countsAsked = false;
async function loadCounts() {
  const [listed, checked] = await Promise.all([api('/api/skills'), api('/api/health')]);
  if (listed.ok && listed.json && !skillsData) setCount('skills', String(listed.json.skills.length));
  if (checked.ok && checked.json && !healthData) setHealthCount(checked.json);
}


// The Skills and Health tabs (R43 to R45): each reads its data when it is opened
// (R45), every value goes in as text (R24d), and every change comes back as data.

let panelBusy = false;

function outcomeNotes(st) {
  const list = el('ul', 'plain small muted');
  for (const note of st.notes) list.append(el('li', '', note));
  return list;
}
function scanBlock(panel, st, redraw) {
  const p = st.prompt;
  const scan = p.scan || {};
  const id = scan.result_id ? ' (result ' + scan.result_id + ')' : '';
  panel.append(el('p', '', 'Scan: ' + (scan.verdict || scan.scanner || 'refused') + id));
  for (const [lines, cls] of [[scan.findings, 'plain small'], [scan.notes, 'plain small muted']]) {
    if (!lines || !lines.length) continue;
    const list = el('ul', cls);
    for (const line of lines) list.append(el('li', '', line));
    panel.append(list);
  }
  const body = p.payload;
  if (scan.text_id || body.shown_folder) {
    panel.append(button('Show SKILL.md', () => showOutcomeText(st, scan, redraw)));
  }
  if (p.kind === 'flagged' && scan.result_id) {
    const payload = Object.assign({}, body, { result_id: scan.result_id });
    const path = p.path === '/api/change' ? '/api/confirm' : p.path;
    add(panel,
      button('Confirm and go on', () => runChange(st, redraw, path, payload, p.onDone), { primary: true, disabled: panelBusy }),
      button('Cancel', () => closeOutcome(st, redraw)));
  } else if (!p.stored) {
    panel.append(button('Close', () => closeOutcome(st, redraw)));
  }
  if (st.text) panel.append(el('pre', 'skilltext', st.text));
  return panel;
}
async function showOutcomeText(st, scan, redraw) {
  const body = st.prompt.payload;
  const query = scan.text_id ? 'result=' + encodeURIComponent(scan.text_id)
    : 'name=' + encodeURIComponent(body.name) + '&folder=' + encodeURIComponent(body.shown_folder);
  const res = await api('/api/skill-text?' + query);
  const json = res.json || {};
  st.text = json.text !== null && json.text !== undefined ? json.text : json.problem || 'SKILL.md cannot be shown.';
  redraw();
}
function closeOutcome(st, redraw) {
  st.prompt = null;
  st.text = null;
  st.message = '';
  redraw();
}
function replacePanel(panel, st, redraw) {
  const p = st.prompt;
  panel.append(el('p', '', st.message));
  add(panel,
    button('Replace the link', () => runChange(st, redraw, p.path, Object.assign({}, p.payload, { replace_ok: true, replaces: p.replaces }), p.onDone), { primary: true, disabled: panelBusy }),
    button('Cancel', () => closeOutcome(st, redraw)));
  return panel;
}
// One change's outcome beside its control: the question it asks, its message and
// notes, and its undo or the reason it has none (R24f).
function outcome(st, redraw, extra) {
  const box = el('div');
  if (st.prompt) {
    const panel = el('div', 'panel');
    const kind = st.prompt.kind;
    if (kind === 'shelve' && extra && extra.shelvePanel) box.append(extra.shelvePanel(panel));
    else if (kind === 'confirm_replace') box.append(replacePanel(panel, st, redraw));
    else box.append(scanBlock(panel, st, redraw));
  }
  if (st.message) box.append(msgLine(st));
  if (st.notes && st.notes.length) box.append(outcomeNotes(st));
  if (st.undo && extra && extra.undo) box.append(button('undo', () => extra.undo(st.undo), { disabled: panelBusy }));
  if (st.noUndo) box.append(el('div', 'small muted', 'No undo: ' + st.noUndo));
  return box;
}
const ASKING = ['confirm_replace', 'flagged', 'blocked'];
async function runChange(st, redraw, path, body, onDone, scanning) {
  const work = startWork(st, redraw, scanning);
  st.prompt = null;
  st.text = null;
  st.notes = [];
  st.undo = null;
  st.noUndo = null;
  panelBusy = true;
  redraw();
  const res = await api(path, body);
  await endWork(work, res.json && res.json.steps);
  panelBusy = false;
  const result = res.json || {};
  if (!res.ok && !result.status) {
    st.message = result.error || 'The request failed.';
    st.status = 'failed';
  } else {
    st.message = result.message || '';
    st.status = result.status;
    st.notes = result.notes || [];
    if (result.status === 'done' || result.status === 'unchanged') {
      st.undo = result.undo;
      st.noUndo = result.no_undo;
      if (onDone) await onDone(result);
    } else if (ASKING.includes(result.status)) {
      st.prompt = { kind: result.status, scan: result.scan, payload: body, path, onDone, replaces: result.replaces };
    }
  }
  redraw();
  if (result.status === 'done') refreshHeader();
}

// Skills tab

let skillsData = null;
let skillRows = [];
const skillStates = new Map();
const skillEls = new Map();
const skillPinned = new Set();
const skillFilters = { text: '', origin: '', tier: '', scan: '', shelf: '' };
// The default order: installed, shelved, library, then by name (R45a).
let skillSort = 'tier';
let skillDir = 1;
let skillCount = null;
const skillSorters = {
  name: (r) => r.name.toLowerCase(),
  source: (r) => r.source.toLowerCase(),
  tier: (r) => (TIER_ORDER[r.tier] === undefined ? 9 : TIER_ORDER[r.tier]),
  tokens: (r) => r.active_tokens,
  desc: (r) => (r.description || '').toLowerCase(),
  vetted: (r) => (r.vetted ? r.vetted.state : ''),
  scan: (r) => scanResult(r),
};
function skillKey(row) { return row.name + '\u0000' + row.folder; }
function skillState(row) {
  const key = skillKey(row);
  if (!skillStates.has(key)) skillStates.set(key, {});
  return skillStates.get(key);
}
function scanResult(row) { return row.scan ? row.scan.verdict : 'none'; }
function skillVisible(row) {
  if (skillPinned.has(skillKey(row))) return true;
  const f = skillFilters;
  if (f.origin && row.origin !== f.origin) return false;
  if (f.tier && row.tier !== f.tier) return false;
  if (f.scan && scanResult(row) !== f.scan) return false;
  if (f.shelf && !onShelf(row, f.shelf)) return false;
  if (f.text) {
    const hay = [row.name, row.description, row.source, row.folder, row.clone].join(' ').toLowerCase();
    if (!hay.includes(f.text.toLowerCase())) return false;
  }
  return true;
}
function sortedSkills() {
  const key = skillSorters[skillSort];
  return skillRows.filter(skillVisible).sort((a, b) => {
    const x = key(a), y = key(b);
    if (x < y) return -skillDir;
    if (x > y) return skillDir;
    const n = a.name.toLowerCase(), m = b.name.toLowerCase();
    if (n !== m) return n < m ? -1 : 1;
    return skillKey(a) < skillKey(b) ? -1 : 1;
  });
}
function skillRedraw(row) { return () => refreshSkill(row); }
function skillNameCell(row) {
  const cell = el('td');
  const title = el('div', 'name');
  title.append(el('span', '', row.name));
  if (row.shadowed) title.append(el('span', 'badge', 'shadowed'));
  if (row.link === 'clone') title.append(el('span', 'badge', 'linked to its clone'));
  cell.append(title);
  cell.append(el('div', 'small', row.origin));
  return cell;
}
// A library row whose stored scan is `block` shows as blocked from the first load
// (R24e, R43): its findings and the SKILL.md control, and no tier control. The prompt
// it gets has no Close, since nothing would change on reopening. An installed or
// shelved row (a blocked `update`, or `--force`) keeps its control, so it can leave.
function skillStoredBlock(row) {
  if (row.tier !== 'library' || !row.scan || row.scan.verdict !== 'block') return null;
  return { kind: 'blocked', stored: true, scan: row.scan, payload: { name: row.name, shown_folder: row.folder } };
}
function skillSyncStoredBlock(row, st) {
  const stored = skillStoredBlock(row);
  if (stored && !st.prompt && st.status !== 'working') st.prompt = stored;
  else if (!stored && st.prompt && st.prompt.stored) st.prompt = null;
}
// The tier control of both tabs: one segmented group, the shelf and a `change` link
// under it when the skill is shelved (R45a).
function tierControl(row, onPick, disabled) {
  const wrap = el('div');
  const box = el('div', 'tiers');
  for (const tier of TIERS) {
    box.append(button(tier, () => onPick(tier), { disabled, pressed: row.tier === tier, tier }));
  }
  wrap.append(box);
  if (row.shelf) {
    const line = el('div', 'small nw');
    add(line, el('span', '', 'on ' + (String(row.shelf).startsWith('shelf-') ? '' : 'shelf-') + row.shelf + ' \u00b7 '),
      button('change', () => onPick('shelved'), { disabled, cls: 'lk' }));
    wrap.append(line);
  }
  return wrap;
}
function skillTierCell(row) {
  const cell = el('td');
  const st = skillState(row);
  skillSyncStoredBlock(row, st);
  const blocked = st.prompt && st.prompt.kind === 'blocked';
  if (!blocked) cell.append(tierControl(row, (tier) => onSkillTier(row, tier), panelBusy));
  cell.append(outcome(st, skillRedraw(row), {
    shelvePanel: (panel) => skillShelvePanel(panel, row, st),
    undo: (body) => skillChange(row, body, true),
  }));
  return cell;
}
function skillShelvePanel(panel, row, st) {
  const topics = skillsData.topics.map((t) => t.topic);
  const select = el('select');
  select.setAttribute('aria-label', 'topic');
  const preset = row.shelf || lastTopic || topics[0] || '';
  for (const topic of topics) {
    const option = el('option', '', topic);
    option.value = topic;
    if (topic === preset) option.selected = true;
    select.append(option);
  }
  const fresh = el('input');
  fresh.placeholder = 'or a new topic';
  if (preset && !topics.includes(preset)) fresh.value = preset;
  const hint = el('input');
  hint.placeholder = 'optional hint';
  hint.maxLength = 300;
  add(panel, el('p', '', 'Shelve ' + row.name + ' on which topic?'),
    field('Topic', select), field('New topic', fresh), field('Hint', hint));
  add(panel, button('Shelve', () => {
    const topic = (fresh.value.trim() || select.value || '').trim();
    if (!/^[a-z0-9]+(-[a-z0-9]+)*$/.test(topic)) {
      st.message = 'A topic is lowercase letters, digits and hyphens.';
      st.status = 'refused';
      refreshSkill(row);
      return;
    }
    lastTopic = topic;
    const payload = { tier: 'shelved', topic };
    if (hint.value.trim()) payload.hint = hint.value.trim();
    skillChange(row, payload);
  }, { primary: true, disabled: panelBusy }), button('Cancel', () => closeOutcome(st, skillRedraw(row))));
  return panel;
}
function onSkillTier(row, tier) {
  const st = skillState(row);
  st.undo = null;
  st.noUndo = null;
  if (tier === 'shelved') {
    st.prompt = { kind: 'shelve' };
    st.message = '';
    refreshSkill(row);
    return;
  }
  if (tier === row.tier) {
    st.message = row.name + ' is already ' + tier + '.';
    st.status = 'done';
    refreshSkill(row);
    return;
  }
  skillChange(row, { tier });
}
function skillChange(row, payload, isUndo) {
  const body = isUndo ? payload : Object.assign({ name: row.name, shown_tier: row.tier, shown_folder: row.folder, source: row.source }, payload);
  const scanning = row.origin === 'third-party' && body.tier !== 'library';
  return runChange(skillState(row), skillRedraw(row), '/api/change', body, (result) => applySkillRow(row, result), scanning);
}
function applySkillRow(row, result) {
  if (!result.row) return;
  const at = skillRows.findIndex((r) => skillKey(r) === skillKey(row));
  if (at >= 0) skillRows[at] = result.row;
  skillPinned.add(skillKey(result.row));
  const old = skillStates.get(skillKey(row));
  if (old && skillKey(row) !== skillKey(result.row)) skillStates.set(skillKey(result.row), old);
}
function skillSourceCell(row) {
  const cell = el('td', 'mono', row.source);
  const commit = row.vetted && row.vetted.commit ? row.vetted.commit.slice(0, 7) : '';
  if (commit) cell.append(el('div', 'small', 'commit ' + commit));
  return cell;
}
function skillVettedCell(row) {
  const cell = el('td');
  if (!row.clone) {
    cell.append(el('span', 'muted', '-'));
    return cell;
  }
  const v = row.vetted || { state: 'none', commit: null };
  if (v.state === 'ok') cell.append(el('span', 'tag v-pass', 'ok'));
  else if (v.state === 'changed') cell.append(el('span', 'tag v-block', 'changed since copy'));
  else if (v.state === 'missing') cell.append(el('span', 'tag v-block', 'copy missing'));
  else cell.append(el('span', 'small', 'none'));
  cell.append(el('div', 'small', 'clone ' + row.clone));
  if (v.state === 'changed' || v.state === 'missing') {
    cell.append(button('Reinstall', () => skillReinstall(row), { disabled: panelBusy, cls: 'sm rein' }));
  }
  return cell;
}
function skillReinstall(row) {
  const st = skillState(row);
  st.undo = null;
  const body = { name: row.name, source: row.clone };
  return runChange(st, skillRedraw(row), '/api/reinstall', body, (result) => applySkillRow(row, result), true);
}
function skillScanCell(row) {
  const cell = el('td');
  const scan = row.scan;
  if (!scan) {
    cell.append(el('span', 'small', row.clone ? 'not scanned yet' : '-'));
    if (row.rule_scan) cell.append(el('div', 'small', 'rule scan: ' + (row.rule_scan.passed ? 'passed' : 'refused') + ' (' + row.rule_scan.version + ')'));
    return cell;
  }
  const asks = scan.verdict === 'warn' || scan.verdict === 'incomplete';
  const confirmed = scan.confirmed_at ? ' \u00b7 confirmed ' + dateOf(scan.confirmed_at) : (asks ? ' \u00b7 not confirmed' : '');
  const line = el('div');
  add(line, el('span', 'tag v-' + scan.verdict, scan.verdict), el('span', 'small', ' ' + dateOf(scan.time) + confirmed));
  cell.append(line);
  if (scan.incomplete_reason) cell.append(el('div', 'small', 'reason: ' + scan.incomplete_reason));
  const details = el('details');
  details.open = scan.verdict === 'block';
  details.append(el('summary', '', scan.findings.length || scan.notes.length ? 'findings and notes' : 'result'));
  const list = el('ul', 'plain small');
  list.append(el('li', '', 'result ' + scan.result_id));
  if (row.rule_scan) list.append(el('li', '', 'rule scan: ' + (row.rule_scan.passed ? 'passed' : 'refused') + ' (' + row.rule_scan.version + ')'));
  for (const text of scan.findings) list.append(el('li', '', 'finding: ' + text));
  for (const text of scan.notes) list.append(el('li', '', 'note: ' + text));
  details.append(list);
  cell.append(details);
  return cell;
}
function buildSkillRow(row) {
  const tr = el('tr', skillPinned.has(skillKey(row)) ? 'changed' : '');
  const tokens = el('td', 'num', tokensText(row.idle_tokens) + ' / ' + tokensText(row.active_tokens));
  if (row.tokens_approximate) tokens.append(el('div', 'small', 'active from the file size'));
  const desc = el('td', 'desc');
  desc.append(descBlock(row, skillState(row), skillRedraw(row), ''));
  add(tr, skillNameCell(row), skillTierCell(row), skillSourceCell(row), skillScanCell(row),
    skillVettedCell(row), tokens, desc);
  return tr;
}
function refreshSkill(row) {
  const key = skillKey(row);
  const old = skillEls.get(key);
  const current = skillRows.find((r) => skillKey(r) === key);
  if (!old || !current) return;
  const fresh = buildSkillRow(current);
  old.replaceWith(fresh);
  skillEls.set(key, fresh);
}
function refreshAllSkills() { for (const row of skillRows) refreshSkill(row); }
function renderSkillRows() {
  const body = document.getElementById('skill-rows');
  body.replaceChildren();
  skillEls.clear();
  const shown = sortedSkills();
  for (const row of shown) {
    const tr = buildSkillRow(row);
    skillEls.set(skillKey(row), tr);
    body.append(tr);
  }
  document.getElementById('skill-empty').hidden = shown.length > 0;
  if (skillCount) skillCount.textContent = shown.length + ' of ' + skillRows.length;
}
function skillFilterBar() {
  const bar = el('div', 'filters');
  const text = el('input');
  text.type = 'search';
  text.size = 30;
  text.placeholder = 'filter by text';
  text.addEventListener('input', () => { skillFilters.text = text.value; skillFiltersChanged(); });
  const choice = (key, label, any, counts) => {
    const select = el('select');
    select.setAttribute('aria-label', label);
    const first = el('option', '', any);
    first.value = '';
    select.append(first);
    for (const value of Object.keys(counts)) {
      const option = el('option', '', value + ' (' + counts[value] + ')');
      option.value = value;
      select.append(option);
    }
    select.addEventListener('change', () => { skillFilters[key] = select.value; skillFiltersChanged(); });
    return select;
  };
  const f = skillsData.filters;
  skillCount = el('span', 'small');
  add(bar, text, choice('origin', 'origin', 'Any origin', f.origins), choice('tier', 'tier', 'All tiers', f.tiers),
    choice('scan', 'scan result', 'Any scan result', f.scans),
    shelfSelect(skillFilters.shelf, (v) => { skillFilters.shelf = v; skillFiltersChanged(); }),
    el('span', 'spacer'), skillCount);
  return bar;
}
function skillFiltersChanged() {
  skillPinned.clear();
  renderSkillRows();
}
function skillHead() {
  const cols = [['name', 'Skill'], ['tier', 'Tier'], ['source', 'Source'], ['scan', 'Last scan'],
    ['vetted', 'Vetted copy'], ['tokens', 'Tokens idle / active', true], ['desc', 'Description']];
  const tr = el('tr');
  for (const [key, label, num] of cols) {
    const th = el('th', num ? 'r' : '');
    th.scope = 'col';
    th.setAttribute('aria-sort', skillSort === key ? (skillDir < 0 ? 'descending' : 'ascending') : 'none');
    th.append(button(label + (skillSort === key ? (skillDir < 0 ? ' \u25bc' : ' \u25b2') : ''), () => {
      if (skillSort === key) skillDir = -skillDir; else { skillSort = key; skillDir = key === 'tokens' ? -1 : 1; }
      buildSkillTable();
    }));
    tr.append(th);
  }
  return tr;
}
function buildSkillTable() {
  const holder = document.getElementById('skill-table');
  holder.replaceChildren();
  const table = el('table');
  const head = el('thead');
  head.append(skillHead());
  const body = el('tbody');
  body.id = 'skill-rows';
  add(table, head, body);
  holder.append(table);
  renderSkillRows();
}
function buildSkills() {
  const app = document.getElementById('app');
  app.replaceChildren();
  setCount('skills', String(skillRows.length));
  if (skillsData.warnings.length) {
    const list = el('ul', 'plain warnings small');
    for (const w of skillsData.warnings) list.append(el('li', '', w));
    app.append(list);
  }
  const holder = el('div');
  holder.id = 'skill-table';
  const empty = el('p', 'empty', 'No skill matches.');
  empty.id = 'skill-empty';
  empty.hidden = true;
  const shelves = el('div');
  shelves.id = 'shelves-box';
  shelfTopics = skillsData.topics;
  shelfFilter = () => skillFilters.shelf;
  add(app, skillFilterBar(), shelves, holder, empty);
  drawShelves(skillsData.topics);
  buildSkillTable();
}
async function loadSkills() {
  const stop = watchProgress('skills');
  const res = await api('/api/skills');
  stop();
  if (!res.ok || !res.json) {
    document.getElementById('app').replaceChildren(el('p', 'over', (res.json && res.json.error) || 'The skills cannot be read.'));
    return;
  }
  skillsData = res.json;
  skillRows = skillsData.skills;
  skillStates.clear();
  skillPinned.clear();
  buildSkills();
}

// Health tab

let healthData = null;
const healthStates = new Map();
let healthLog = [];
const HEALTH_SHOWN = 5;
const healthExpanded = new Set();
let healthPassOpen = false;
const GROUP_LABELS = {
  state: 'State files', skills: 'Skills', links: 'Links', library: 'Library', shelves: 'Shelves',
  vetted: 'Vetted copies', duplicates: 'Shared names', leftovers: 'Leftovers',
};
function healthState(item) {
  const key = item.code + '|' + (item.folder || '') + '|' + (item.skill || '');
  if (!healthStates.has(key)) healthStates.set(key, {});
  return healthStates.get(key);
}
function healthControlBody(control) {
  return control.kind === 'reinstall'
    ? { name: control.name, source: control.source }
    : { name: control.name, folder: control.folder };
}
async function healthChange(item, control) {
  const st = healthState(item);
  const path = control.kind === 'reinstall' ? '/api/reinstall' : '/api/uninstall';
  const done = async (result) => {
    healthLog.push(result.message);
    await refreshHealth();
  };
  await runChange(st, renderHealth, path, healthControlBody(control), done, control.kind === 'reinstall');
}
function healthItem(item, control, fixText, mixed) {
  const li = el('li');
  const st = healthState(item);
  if (mixed) li.append(el('span', 'pill ' + item.severity, item.severity));
  li.append(el('span', '', (mixed ? ' ' : '') + item.message + ' '));
  if (control) li.append(button(control.kind === 'reinstall' ? 'Reinstall' : 'Uninstall', () => healthChange(item, control), { disabled: panelBusy, cls: 'sm ' + control.kind }));
  if (fixText) li.append(el('div', 'small mono', 'fix: ' + fixText));
  li.append(outcome(st, renderHealth));
  return li;
}
function plural(n, one, many) { return n + ' ' + (n === 1 ? one : many); }
function setHealthCount(d) {
  setCount('health', d.problems ? plural(d.problems, 'problem', 'problems') : 'ok', d.problems > 0);
}
// One group: its badge, its counts, the first five items and `show all N` for the rest.
function healthGroup(g, d) {
  const section = el('div', 'group');
  const kind = g.problems ? 'problem' : 'note';
  const head = el('h3');
  add(head, el('span', 'pill ' + kind, kind), el('span', '', GROUP_LABELS[g.group] || g.group),
    el('span', 'small', plural(g.problems, 'problem', 'problems') + ', ' + plural(g.notes, 'note', 'notes')));
  const list = el('ul');
  const items = [];
  d.checks.forEach((item, at) => { if (item.group === g.group) items.push([item, d.controls[at], d.fix_texts[at]]); });
  const all = healthExpanded.has(g.group) || items.length <= HEALTH_SHOWN;
  for (const [item, control, fixText] of all ? items : items.slice(0, HEALTH_SHOWN)) {
    list.append(healthItem(item, control, fixText, g.problems > 0 && g.notes > 0));
  }
  add(section, head, list);
  if (items.length > HEALTH_SHOWN) {
    const more = el('div', 'more');
    more.append(button(all ? 'show fewer' : 'show all ' + items.length, () => {
      if (all) healthExpanded.delete(g.group); else healthExpanded.add(g.group);
      renderHealth();
    }, { cls: 'lk more-link' }));
    section.append(more);
  }
  return section;
}
// The checks that found nothing, folded into one closed list.
function healthPassing(d) {
  const found = new Set(d.groups.map((g) => g.group));
  const passing = Object.keys(GROUP_LABELS).filter((key) => !found.has(key));
  if (!passing.length) return null;
  const details = el('details', 'group pass');
  details.open = healthPassOpen;
  details.addEventListener('toggle', () => { healthPassOpen = details.open; });
  details.append(el('summary', '', 'Passing checks (' + passing.length + ')'));
  const inner = el('div', 'inner');
  for (const key of passing) {
    const row = el('p', 'small');
    add(row, el('span', 'pill ok', 'ok'), el('span', '', ' ' + GROUP_LABELS[key] + ': nothing to report'));
    inner.append(row);
  }
  details.append(inner);
  return details;
}
function renderHealth() {
  const box = document.getElementById('health');
  if (!box) return;
  box.replaceChildren();
  const d = healthData;
  setHealthCount(d);
  const summary = el('p', 'small', plural(d.problems, 'problem', 'problems') + ', ' + plural(d.notes, 'note', 'notes') + '. Problems make ');
  summary.id = 'health-counts';
  add(summary, el('code', '', 'skillm doctor'), document.createTextNode(' exit 1; notes do not.'));
  box.append(summary);
  if (healthLog.length) {
    const list = el('ul', 'plain small');
    for (const line of healthLog) list.append(el('li', 'msg done', line));
    box.append(list);
  }
  if (!d.checks.length) box.append(el('p', 'muted', 'No problems found.'));
  for (const g of d.groups) box.append(healthGroup(g, d));
  const passing = healthPassing(d);
  if (passing) box.append(passing);
}
async function refreshHealth() {
  const res = await api('/api/health');
  if (res.ok && res.json) {
    healthData = res.json;
    renderHealth();
  }
}
async function loadHealth() {
  const app = document.getElementById('app');
  const stop = watchProgress('health');
  const res = await api('/api/health');
  stop();
  if (!res.ok || !res.json) {
    app.replaceChildren(el('p', 'over', (res.json && res.json.error) || 'The health checks cannot be read.'));
    return;
  }
  healthData = res.json;
  healthStates.clear();
  healthExpanded.clear();
  healthLog = [];
  const holder = el('div');
  holder.id = 'health';
  app.replaceChildren(holder);
  renderHealth();
}

// Tabs

const tabLoaders = { review: load, skills: loadSkills, health: loadHealth };
async function showTab(name) {
  for (const tab of document.querySelectorAll('nav .tab')) {
    if (tab.dataset.tab === name) tab.setAttribute('aria-current', 'page');
    else tab.removeAttribute('aria-current');
  }
  const loading = el('p', '', 'Loading.');
  loading.id = 'loading';
  document.getElementById('app').replaceChildren(loading);
  await tabLoaders[name]();
}
for (const tab of document.querySelectorAll('nav .tab')) {
  tab.addEventListener('click', () => showTab(tab.dataset.tab));
}
// A reload clears the rows' states, so it waits while any row holds something the
// owner would lose: a result, an undo, a question, an open note or description.
const KEPT_STATE = ['message', 'prompt', 'status', 'undo', 'noUndo', 'noteOpen', 'open', 'text'];
function pageAtRest() {
  if (working || panelBusy) return false;
  return [states, skillStates, healthStates].every((m) =>
    [...m.values()].every((st) => KEPT_STATE.every((k) => !st[k])));
}
let returning = false;
document.addEventListener('visibilitychange', async () => {
  if (document.visibilityState !== 'visible' || returning || !pageAtRest()) return;
  const open = [...document.querySelectorAll('nav .tab')].find((t) => t.getAttribute('aria-current') === 'page');
  returning = true;
  try { await tabLoaders[open ? open.dataset.tab : 'review'](); } finally { returning = false; }
});

document.getElementById('done').addEventListener('click', done);
load();
"""

DASHBOARD_BOUNCE = (
    '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
    '<meta name="referrer" content="no-referrer"><title>skillm dashboard</title>'
    "</head><body><p>Forbidden: this address needs the token skillm printed.</p>\n"
    '<script nonce="__NONCE__">\n'
    "try {\n"
    "  const kept = sessionStorage.getItem('skillm-token');\n"
    "  if (kept) location.replace('/?token=' + encodeURIComponent(kept));\n"
    "} catch (_) { /* storage is blocked: the printed address is the way in */ }\n"
    "</script></body></html>\n"
)

DASHBOARD_PAGE = (
    "<!doctype html>\n"
    '<html lang="en">\n<head>\n<meta charset="utf-8">\n'
    '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
    '<meta name="referrer" content="no-referrer">\n'
    "<title>skillm dashboard</title>\n"
    '<style nonce="__NONCE__">' + _PAGE_CSS + "</style>\n</head>\n<body>\n"
    '<header id="hdr"><div class="top"><h1>skillm dashboard</h1>'
    '<div class="meta" id="meta"></div>'
    '<button type="button" id="done">Done</button></div>\n'
    '<div class="strip" id="strip"></div>\n'
    '<nav aria-label="Tabs">'
    '<button type="button" class="tab" data-tab="review" aria-current="page">'
    'Review <span class="count" id="c-review"></span></button>'
    '<button type="button" class="tab" data-tab="skills">'
    'Skills <span class="count" id="c-skills"></span></button>'
    '<button type="button" class="tab" data-tab="health">'
    'Health <span class="count" id="c-health"></span></button></nav>'
    "</header>\n"
    '<main id="app"><p id="loading">Loading.</p></main>\n'
    '<script nonce="__NONCE__">' + _PAGE_JS + "</script>\n</body>\n</html>\n"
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
def _add_path_parser(sub: _SubParsers) -> None:
    p = sub.add_parser(
        "path",
        help="print the folder of a skill (never scans; a library skill only when "
        "installed or shelved)",
    )
    p.add_argument(
        "--from", dest="from_repo", help="pick skill from specific library repo"
    )
    p.add_argument("skill", help="skill name")
    p.set_defaults(func=cmd_path)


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
        "--project",
        action="store_true",
        help="write the project root's install folders instead of the global ones",
    )
    p.add_argument(
        "--agent",
        choices=extra_agent_names(),
        help="also write this harness's skills folder",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="skip both scans for library skills (the files are still copied)",
    )
    add_confirm_option(p)
    p.add_argument(
        "--eu",
        action="store_true",
        help="send the model scan to OpenRouter's EU endpoint",
    )
    p.add_argument(
        "--from", dest="from_repo", help="pick skill from specific library repo"
    )
    p.add_argument("skills", nargs="+", help="skill name(s)")
    p.set_defaults(func=cmd_install, writes=True)


@_parser_builder
def _add_confirm_parser(sub: _SubParsers) -> None:
    p = sub.add_parser(
        "confirm", help="confirm the last stored warn or incomplete scan of a skill"
    )
    p.add_argument(
        "--from", dest="from_repo", help="pick skill from specific library repo"
    )
    p.add_argument("skill", help="library skill name")
    p.add_argument(
        "id",
        nargs="?",
        type=_result_id_arg,
        help="the result id a refusal printed: confirm only that result",
    )
    p.set_defaults(func=cmd_confirm, writes=True)


@_parser_builder
def _add_uninstall_parser(sub: _SubParsers) -> None:
    p = sub.add_parser("uninstall", help="uninstall skills")
    p.add_argument(
        "--project",
        action="store_true",
        help="remove from the project root's install folders instead of the global ones",
    )
    p.add_argument(
        "--agent",
        choices=extra_agent_names(),
        help="also remove from this harness's skills folder",
    )
    p.add_argument("skills", nargs="+", help="skill name(s)")
    p.set_defaults(func=cmd_uninstall, writes=True)


@_parser_builder
def _add_shelve_parser(sub: _SubParsers) -> None:
    p = sub.add_parser("shelve", help="put a skill on a topic shelf")
    p.add_argument("skill", help="skill name")
    p.add_argument(
        "--shelf", required=True, metavar="TOPIC", help="topic shelf, e.g. web"
    )
    p.add_argument(
        "--from", dest="from_repo", help="pick skill from specific library repo"
    )
    p.add_argument(
        "--hint", help="short note after the name on the shelf; empty clears"
    )
    p.add_argument(
        "--about", help="lead sentence of the topic's shelf; empty restores the default"
    )
    p.add_argument(
        "--force", action="store_true", help="skip security scan for library skills"
    )
    add_confirm_option(p)
    p.add_argument(
        "--eu",
        action="store_true",
        help="send the model scan to OpenRouter's EU endpoint",
    )
    p.set_defaults(func=cmd_shelve, writes=True)


@_parser_builder
def _add_unshelve_parser(sub: _SubParsers) -> None:
    p = sub.add_parser("unshelve", help="take a skill off its shelf")
    p.add_argument("skill", help="skill name")
    p.set_defaults(func=cmd_unshelve, writes=True)


@_parser_builder
def _add_add_parser(sub: _SubParsers) -> None:
    p = sub.add_parser("add", help="add skill repo or single skill to library")
    p.add_argument(
        "source",
        help="git URL, owner/repo, local path, or .md URL (single skill)",
    )
    p.add_argument("--force", action="store_true", help="overwrite existing")
    p.set_defaults(func=cmd_add, writes=True)


@_parser_builder
def _add_remove_parser(sub: _SubParsers) -> None:
    p = sub.add_parser("remove", help="remove from library")
    p.add_argument("name", help="repo/folder name in library/")
    p.set_defaults(func=cmd_remove, writes=True)


@_parser_builder
def _add_update_parser(sub: _SubParsers) -> None:
    p = sub.add_parser(
        "update", help="fetch library clones and re-scan the skills that changed"
    )
    p.add_argument("repo", nargs="?", help="specific clone (default: every git clone)")
    p.add_argument(
        "--force",
        action="store_true",
        help="skip both scans: changed skills are taken in as they are",
    )
    p.add_argument(
        "--eu",
        action="store_true",
        help="send the model scan to OpenRouter's EU endpoint",
    )
    p.set_defaults(func=cmd_update, writes=True)


@_parser_builder
def _add_apply_parser(sub: _SubParsers) -> None:
    p = sub.add_parser(
        "apply",
        help="show, or with --go make, the tier changes of a decisions file",
        description=(
            "Read a decisions file and print one line per change it needs now. "
            "With --go make the changes: real folders go to the trash, a copy of a "
            "copy-only skill stays in the rescued folder, and library skills go "
            "through the scans (they need --yes)."
        ),
    )
    p.add_argument("file", help="the decisions file (JSON)")
    p.add_argument(
        "--go", action="store_true", help="make the changes instead of printing them"
    )
    p.add_argument(
        "--confirm",
        action="store_true",
        help="confirm stored warn or incomplete results this run reuses",
    )
    p.add_argument(
        "--eu",
        action="store_true",
        help="send the model scan to OpenRouter's EU endpoint",
    )
    p.set_defaults(func=cmd_apply, writes=True)


@_parser_builder
def _add_doctor_parser(sub: _SubParsers) -> None:
    p = sub.add_parser(
        "doctor", help="report problems and notes about skills and folders"
    )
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


_ROW_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["name", "tier", "state", "uses", "tokens", "installer", "note"],
    "properties": {
        "name": {"type": "string"},
        "tier": {
            "type": "string",
            "enum": ["installed", "shelved", "library", "leftover"],
        },
        "shelf": {"type": ["string", "null"]},
        "leftover": {"type": "boolean"},
        "origin": {"type": "string", "enum": ["own", "third-party", "project"]},
        "description": {"type": ["string", "null"]},
        "folder": {"type": "string"},
        "real_folder": {"type": "boolean"},
        "broken": {"type": "boolean"},
        "shared_with": {"type": "array", "items": {"type": "string"}},
        "conflict": {"type": ["string", "null"]},
        "suggestion": {"type": ["string", "null"]},
        "uses": {
            "type": "object",
            "required": ["claude", "codex", "total"],
            "properties": {
                "claude": {"type": "integer"},
                "codex": {"type": "integer"},
                "total": {"type": "integer"},
            },
        },
        "last_used": {"type": ["string", "null"]},
        "state": {"type": "string", "enum": ["new", "active", "dormant", "unused"]},
        "tokens": {"type": ["integer", "null"]},
        "idle_tokens": {"type": ["integer", "null"]},
        "installer": {
            "type": "object",
            "required": ["name", "evidence"],
            "properties": {
                "name": {"type": "string"},
                "evidence": {"type": ["string", "null"]},
            },
        },
        "installed_at": {"type": ["string", "null"]},
        "install_folders": {"type": "array", "items": {"type": "string"}},
        "leftover_folders": {"type": "array", "items": {"type": "string"}},
        "note": {"type": ["string", "null"]},
    },
}

register_command_meta(
    "dashboard",
    CommandMeta(
        effects="read_only",
        output={
            "type": "object",
            "required": ["generated_at", "usage", "rows", "warnings"],
            "properties": {
                "generated_at": {"type": "string"},
                "usage": {"type": "object"},
                "rows": {"type": "array", "items": _ROW_SCHEMA},
                "warnings": {"type": "array", "items": {"type": "string"}},
            },
        },
        output_description=(
            "With --json: the Review tab's rows (R24) and the page header's usage "
            "figures (R25b), as one document; nothing is served. Without --json the "
            "command serves the page on 127.0.0.1 at a free port, prints its address "
            "with a secret token as one line, and runs until the page's Done control "
            "or Ctrl+C, then exits 0; the tier changes the owner clicks are made and "
            "logged by the page, not by this call. --eu sends the model scans the "
            "page starts to OpenRouter's EU endpoint (R10e). Every value from a skill "
            "or a log is plain text."
        ),
        exit_codes={
            "1": "failure: the skillm folder or the library is a link, or Ctrl+C was "
            "pressed three times after 30 s of waiting for a change that is running"
        },
        # The served page is not a document: its address line stays text in a pipe
        # (O2c); only `--json` prints the rows.
        format_defaults=TEXT_FORMAT_DEFAULTS,
    ),
)


@_parser_builder
def _add_dashboard_parser(sub: _SubParsers) -> None:
    p = sub.add_parser(
        "dashboard",
        help="serve the dashboard page on this machine (--json prints the Review rows)",
    )
    p.add_argument(
        "--eu",
        action="store_true",
        help="send the model scans the page starts to OpenRouter's EU endpoint",
    )
    p.add_argument(
        "--no-cache",
        action="store_true",
        help="read every session file again instead of using the usage cache",
    )
    p.set_defaults(func=cmd_dashboard)


def cmd_dashboard(args: argparse.Namespace) -> int:
    """`dashboard --json` prints the rows and the header (R23a); without it the page
    is served until Done or Ctrl+C (R23)."""
    if run_context().json_output:
        progress = Progress(stderr_progress_sink())
        document = dashboard_document(use_cache=not args.no_cache, progress=progress)
        progress.finish()
        emit_result(document)
        return EXIT_OK
    if run_context().dry_run:
        return fail(
            CliError(
                KIND_INVALID_INPUT,
                "skillm dashboard: --dry-run has nothing to preview without --json",
                hint="`skillm dashboard --json --dry-run` prints the rows",
                next_argv=["skillm", "dashboard", "--json"],
            )
        )
    return serve_dashboard(eu=args.eu, use_cache=not args.no_cache)


_EPILOG = """\
Library warning:
  The library holds untrusted third-party skills. An agent must not open their
  files: it reaches them only through skillm (list, info, path). install,
  shelve and confirm need the owner's yes before --yes. Without --yes they only
  say what they would do, and an agent must ask the owner in this conversation
  before re-running with --yes.

Discovery:
  path SKILL                Print the skill's folder (one line; never scans)
  list [QUERY]              List available skills, optionally filter
  list --installed          Show installed skills (global, and the project's)
  info SKILL                Show skill details, with a library skill's scan result

Install (default: global; --project for the project root):
  install SKILL [...]       Install skills (library skills pass both scans first
                            and need --yes)
  install --from REPO SKILL Disambiguate when skill exists in multiple repos
  install --confirm --yes   Also confirm the stored warn or incomplete result
  confirm SKILL             Confirm a skill's last stored warn or incomplete scan
  install --agent NAME ...  Also write one more harness's skills folder
  uninstall SKILL [...]     Uninstall skills (same scope rule)

Shelves (global only; a shelf lists skills by name, one generated skill per topic):
  shelve SKILL --shelf TOPIC [--hint TEXT] [--about TEXT] [--from REPO]
                            Put a skill on the topic's shelf (uninstalls it)
  unshelve SKILL            Take a skill off its shelf

Decisions:
  apply FILE [--go]         Show, or with --go make, the tier changes of a decisions file

Library:
  add SOURCE                Add skill repo to library (git URL, owner/repo, local path)
  remove NAME               Remove repo from library
  update [NAME]             Update git-based library repos

Dashboard:
  dashboard                 Serve the page on this machine (prints its address with a
                            secret token; Done in the page or Ctrl+C stops it)
  dashboard --eu            Send the model scans the page starts to the EU endpoint
  dashboard --json          Print the Review tab's rows and usage header as JSON
  dashboard --no-cache      Read every session file again, not the usage cache

Infrastructure:
  doctor                    Diagnose issues (--json prints its result as JSON)
  schema [COMMAND]          Print the command index or one command's contract as JSON

Output:
  Text at a terminal; every command with a JSON result prints it when stdout is not a
  terminal (`path` still prints its one line), and --json asks for it at a terminal.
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


def _json_by_default(command: str | None) -> bool:
    """O2c: when stdout is not a terminal a command prints JSON unless it declares
    another format for that case; `--json` asks for JSON everywhere (O2b)."""
    meta = COMMAND_META.get(command or "", _FALLBACK_META)
    declared = (meta.format_defaults or TOOL_FORMAT_DEFAULTS)["non_tty"]
    return declared == "json" and not sys.stdout.isatty()


def _refuse_unsafe_managed_folders() -> bool:
    """Log and return True when the skillm folder, the library or a clone is a link."""
    problems = managed_folder_problems()
    for problem in problems:
        log.error(f"Refusing to write: {problem}. Resolve it by hand.")
    return bool(problems)


def _run(argv: Sequence[str]) -> int:
    parser = build_parser()
    if argcomplete:
        argcomplete.autocomplete(parser)

    args = parser.parse_args(argv)
    set_run_context(
        RunContext(
            json_output=args.json_output,
            json_default=_json_by_default(args.command),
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

    # `apply` without --go only prints its plan (R27), so it writes nothing.
    writes = getattr(args, "writes", False) and not (
        args.command == "apply" and not (args.go and not args.dry_run)
    )
    if writes and _refuse_unsafe_managed_folders():
        return 1
    if args.command == "remove" and not require_trash("remove"):
        return 1  # R27b: before the migration moves anything
    if writes and args.command == "apply" and not require_trash("apply"):
        return 1  # R27b, R41: before the migration moves anything
    # R48: only a command that writes (set_defaults(writes=True)) moves old folders.
    # A preview (--dry-run) writes nothing, the migration included.
    if writes and not run_context().dry_run and migrate_old_layout():
        return 1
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
