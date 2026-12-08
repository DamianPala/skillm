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
import json
import logging
import os
import sys
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from typing import NoReturn

from skillm import __version__
from skillm.backend.apply import ApplyItem
from skillm.backend.apply import ApplyOptions
from skillm.backend.apply import build_apply_plan
from skillm.backend.apply import run_apply
from skillm.backend.discovery import classify_source
from skillm.backend.discovery import library_repo_name
from skillm.backend.doctor import _doctor_text
from skillm.backend.doctor import doctor_document
from skillm.backend.doctor import doctor_items
from skillm.backend.frontmatter import Skill
from skillm.backend.frontmatter import safe_folder_name
from skillm.backend.fsutil import CopyError
from skillm.backend.fsutil import _is_git_name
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
from skillm.backend.links import LINK_INSTALLED
from skillm.backend.links import LINK_REMOVED
from skillm.backend.links import LINK_REPLACED
from skillm.backend.links import LINK_WOULD_INSTALL
from skillm.backend.links import LINK_WOULD_REMOVE
from skillm.backend.links import LINK_WOULD_REPLACE
from skillm.backend.links import SkillResult
from skillm.backend.links import TargetOptions
from skillm.backend.links import _link_lines
from skillm.backend.links import extra_agent_names
from skillm.backend.links import resolve_scope
from skillm.backend.links import resolve_skill
from skillm.backend.lock import LockFileError
from skillm.backend.lock import load_lock
from skillm.backend.lookup import lookup_path
from skillm.backend.migration import _refuse_unsafe_managed_folders
from skillm.backend.migration import migrate_old_layout
from skillm.backend.paths import append_action_log
from skillm.backend.paths import get_paths
from skillm.backend.paths import set_sources_dir
from skillm.backend.reports import _info_text
from skillm.backend.reports import _installed_text
from skillm.backend.reports import _skills_text
from skillm.backend.reports import installed_document
from skillm.backend.reports import skill_info
from skillm.backend.reports import skills_document
from skillm.backend.review import dashboard_document
from skillm.backend.scan.gate import require_library_yes
from skillm.backend.scan.gate import result_id
from skillm.backend.scan.release import _confirm_ids_apart
from skillm.backend.scan.release import _confirm_problem
from skillm.backend.scan.release import _confirm_report
from skillm.backend.scan.release import _confirm_store
from skillm.backend.scan.release import _other_stored_result
from skillm.backend.scan.release import _result_id_arg
from skillm.backend.scan.release import release_vetted_copies
from skillm.backend.shelf_state import ShelveRequest
from skillm.backend.shelves import shelve_skill
from skillm.backend.shelves import unshelve_skill
from skillm.backend.trash import require_trash
from skillm.backend.trash import trash_path
from skillm.backend.update import SKILL_KEPT
from skillm.backend.update import _clone_lines
from skillm.backend.update import _update_failures
from skillm.backend.update import update_libraries
from skillm.backend.update import update_targets
from skillm.backend.usage.progress import Progress
from skillm.backend.usage.progress import stderr_progress_sink
from skillm.backend.usage.readers import SHELF_PREFIX
from skillm.core.errors import COMMAND_META
from skillm.core.errors import CliError
from skillm.core.errors import CommandMeta
from skillm.core.errors import EXIT_CODES
from skillm.core.errors import EXIT_OK
from skillm.core.errors import KIND_INTERRUPTED
from skillm.core.errors import KIND_INVALID_INPUT
from skillm.core.errors import KIND_ISSUES_FOUND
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
from skillm.dashboard.server import serve_dashboard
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
