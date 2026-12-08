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

import argparse
import hashlib
import json
import logging
import os
import re
import secrets
import socket
import sys
import threading
import time
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from datetime import timezone
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from typing import NoReturn
from urllib.parse import parse_qs
from urllib.parse import urlsplit

from skillm import __version__
from skillm.backend.apply import ApplyItem
from skillm.backend.apply import ApplyOptions
from skillm.backend.apply import build_apply_plan
from skillm.backend.apply import run_apply
from skillm.backend.copies import make_scanned_copy
from skillm.backend.discovery import _skill_priority
from skillm.backend.discovery import classify_source
from skillm.backend.discovery import find_all_by_name
from skillm.backend.discovery import library_repo_name
from skillm.backend.discovery import scan_all_marked
from skillm.backend.discovery import skill_repo_name
from skillm.backend.doctor import DoctorItem
from skillm.backend.doctor import SEVERITY_NOTE
from skillm.backend.doctor import SEVERITY_PROBLEM
from skillm.backend.doctor import _doctor_text
from skillm.backend.doctor import doctor_document
from skillm.backend.doctor import doctor_items
from skillm.backend.doctor import fix_text
from skillm.backend.frontmatter import SOURCE_PROJECT
from skillm.backend.frontmatter import Skill
from skillm.backend.frontmatter import safe_folder_name
from skillm.backend.fsutil import CopyError
from skillm.backend.fsutil import _is_git_name
from skillm.backend.fsutil import _same_folder
from skillm.backend.fsutil import lock_key
from skillm.backend.library import _add_git
from skillm.backend.library import _add_local
from skillm.backend.library import _add_url
from skillm.backend.library import _drop_clone_extras
from skillm.backend.library import _failure_error
from skillm.backend.library import _find_removable
from skillm.backend.library import _in_use
from skillm.backend.library import _install_one
from skillm.backend.library import _removal_roots
from skillm.backend.library import _repeat_flags
from skillm.backend.library import _report
from skillm.backend.library import _uninstall_one
from skillm.backend.library import skills_in_folder
from skillm.backend.links import LINK_COPIED
from skillm.backend.links import LINK_FAILED
from skillm.backend.links import LINK_INSTALLED
from skillm.backend.links import LINK_REMOVED
from skillm.backend.links import LINK_REPLACED
from skillm.backend.links import LINK_WOULD_INSTALL
from skillm.backend.links import LINK_WOULD_REMOVE
from skillm.backend.links import LINK_WOULD_REPLACE
from skillm.backend.links import SkillResult
from skillm.backend.links import TargetOptions
from skillm.backend.links import _is_link
from skillm.backend.links import _link_lines
from skillm.backend.links import _log_change
from skillm.backend.links import extra_agent_names
from skillm.backend.links import resolve_scope
from skillm.backend.links import resolve_skill
from skillm.backend.links import uninstall_from_folders
from skillm.backend.listings import ListingRead
from skillm.backend.listings import listing_document
from skillm.backend.listings import read_listings
from skillm.backend.lock import LockFileError
from skillm.backend.lock import VettedRecord
from skillm.backend.lock import load_lock
from skillm.backend.lookup import _scope_folders
from skillm.backend.lookup import lookup_path
from skillm.backend.migration import _refuse_unsafe_managed_folders
from skillm.backend.migration import migrate_old_layout
from skillm.backend.paths import append_action_log
from skillm.backend.paths import get_paths
from skillm.backend.paths import home_short
from skillm.backend.paths import set_sources_dir
from skillm.backend.reports import _info_text
from skillm.backend.reports import _installed_text
from skillm.backend.reports import _lock_entry
from skillm.backend.reports import _report_context
from skillm.backend.reports import _skill_row
from skillm.backend.reports import _skills_text
from skillm.backend.reports import _tier_of
from skillm.backend.reports import installed_document
from skillm.backend.reports import skill_info
from skillm.backend.reports import skills_document
from skillm.backend.review import SUGGESTIONS
from skillm.backend.review import TIER_INSTALLED
from skillm.backend.review import TIER_LIBRARY
from skillm.backend.review import TIER_SHELVED
from skillm.backend.review import _Place
from skillm.backend.review import build_review_rows
from skillm.backend.review import dashboard_document
from skillm.backend.scan.gate import ChangeSteps
from skillm.backend.scan.gate import _CHANGE_STEPS
from skillm.backend.scan.gate import require_library_yes
from skillm.backend.scan.gate import result_id
from skillm.backend.scan.gate import scan_gate
from skillm.backend.scan.release import _confirm_ids_apart
from skillm.backend.scan.release import _confirm_problem
from skillm.backend.scan.release import _confirm_report
from skillm.backend.scan.release import _confirm_store
from skillm.backend.scan.release import _other_stored_result
from skillm.backend.scan.release import _result_id_arg
from skillm.backend.scan.release import release_vetted_copies
from skillm.backend.scan.rule import EU_BASE_URL
from skillm.backend.scan.rule import GLOBAL_BASE_URL
from skillm.backend.scan.rule import MODEL_EXIT_VERDICTS
from skillm.backend.scan.rule import _FINDINGS_SHOWN
from skillm.backend.scan.rule import _FINDING_CHARS
from skillm.backend.scan.rule import _clip
from skillm.backend.scan.rule import scanned_text
from skillm.backend.shelf_state import ShelfState
from skillm.backend.shelf_state import ShelveRequest
from skillm.backend.shelf_state import _single_line
from skillm.backend.shelf_state import load_shelf_state
from skillm.backend.shelves import _expected_target
from skillm.backend.shelves import shelve_skill
from skillm.backend.shelves import unshelve_skill
from skillm.backend.trash import require_trash
from skillm.backend.trash import trash_available
from skillm.backend.trash import trash_path
from skillm.backend.update import SKILL_KEPT
from skillm.backend.update import _clone_lines
from skillm.backend.update import _update_failures
from skillm.backend.update import update_libraries
from skillm.backend.update import update_targets
from skillm.backend.usage.progress import Progress
from skillm.backend.usage.progress import stderr_progress_sink
from skillm.backend.usage.readers import SHELF_PREFIX
from skillm.backend.usage.readers import UsageData
from skillm.backend.usage.readers import usage_collect
from skillm.backend.vetted import check_vetted_copy
from skillm.backend.vetted import vetted_path
from skillm.core.errors import COMMAND_META
from skillm.core.errors import CliError
from skillm.core.errors import CommandMeta
from skillm.core.errors import EXIT_CODES
from skillm.core.errors import EXIT_FAILURE
from skillm.core.errors import EXIT_OK
from skillm.core.errors import KIND_INTERRUPTED
from skillm.core.errors import KIND_INVALID_INPUT
from skillm.core.errors import KIND_ISSUES_FOUND
from skillm.core.errors import KIND_NOT_FOUND
from skillm.core.errors import KIND_OPERATION_FAILED
from skillm.core.errors import KIND_PRECONDITION_FAILED
from skillm.core.errors import RunContext
from skillm.core.errors import SCHEMA_COMMAND
from skillm.core.errors import SCHEMA_VERSION
from skillm.core.errors import STANDARD_NAME
from skillm.core.errors import STANDARD_VERSION
from skillm.core.errors import TOOL_FORMAT_DEFAULTS
from skillm.core.errors import _Command
from skillm.core.errors import _FALLBACK_META
from skillm.core.errors import refuse_unsupported_dry_run
from skillm.core.errors import run_context
from skillm.core.errors import set_run_context
from skillm.core.output import emit_error
from skillm.core.output import emit_result
from skillm.core.output import fail
from skillm.core.output import log
from skillm.core.output import require_yes
from skillm.core.output import scanner_text
from skillm.dashboard.changes import ChangeRequest
from skillm.dashboard.changes import ChangeResult
from skillm.dashboard.changes import DASHBOARD_BODY_MAX
from skillm.dashboard.changes import DASHBOARD_DESCRIPTION_MAX
from skillm.dashboard.changes import DASHBOARD_FORCE_SECONDS
from skillm.dashboard.changes import DASHBOARD_JSON_CSP
from skillm.dashboard.changes import DASHBOARD_MAX_CONNECTIONS
from skillm.dashboard.changes import DASHBOARD_REQUEST_SECONDS
from skillm.dashboard.changes import DASHBOARD_TOKEN_HEADER
from skillm.dashboard.changes import ST_BUSY
from skillm.dashboard.changes import ST_CONFIRM_REPLACE
from skillm.dashboard.changes import ST_DONE
from skillm.dashboard.changes import ST_FAILED
from skillm.dashboard.changes import ST_REFUSED
from skillm.dashboard.changes import ST_UNCHANGED
from skillm.dashboard.changes import TIERS
from skillm.dashboard.changes import _REAL_FOLDER_NO_UNDO
from skillm.dashboard.changes import _RESULT_ID_RE
from skillm.dashboard.changes import _TEXT_ID_RE
from skillm.dashboard.changes import _click_is_yes
from skillm.dashboard.changes import _error_result
from skillm.dashboard.changes import _main_place
from skillm.dashboard.changes import _optional_text
from skillm.dashboard.changes import _pick_target
from skillm.dashboard.changes import _places_for
from skillm.dashboard.changes import _previous_choice
from skillm.dashboard.changes import _refused
from skillm.dashboard.changes import _row_is_stale
from skillm.dashboard.changes import _to_installed
from skillm.dashboard.changes import _to_library
from skillm.dashboard.changes import _to_shelved
from skillm.dashboard.changes import _trash_gate
from skillm.dashboard.changes import parse_change_request
from skillm.dashboard.changes import remove_leftover
from skillm.dashboard.changes import rescue_real_folders
from skillm.dashboard.changes import save_note
from skillm.dashboard.changes import shelf_topics
from skillm.dashboard.changes import skill_text
from skillm.dashboard.page import DASHBOARD_BOUNCE
from skillm.dashboard.page import DASHBOARD_PAGE
import skillm.commands.metadata  # noqa: F401 (preserve import-time registration)

try:
    import argcomplete  # pyright: ignore[reportMissingImports]  # optional
except ImportError:
    argcomplete = None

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


def cmd_path(args: argparse.Namespace) -> int:
    found = lookup_path(args.skill, args.from_repo)
    if isinstance(found, CliError):
        return fail(found)
    skill, folder = found
    data = {"name": skill.name, "path": str(folder), "origin": skill.origin}
    emit_result(data, scanner_text(str(folder)))  # one line, whatever the folder (R20)
    return EXIT_OK


def cmd_list(args: argparse.Namespace) -> int:
    query = getattr(args, "query", None)
    if getattr(args, "installed", False):
        doc = installed_document(query)
        emit_result(doc, _installed_text(doc))
    else:
        doc = skills_document(query)
        emit_result(doc, _skills_text(doc, query))
    return EXIT_OK


def cmd_info(args: argparse.Namespace) -> int:
    doc = skill_info(args.skill, args.from_repo)
    if isinstance(doc, CliError):
        return fail(doc)
    emit_result(doc, _info_text(doc))
    return EXIT_OK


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
