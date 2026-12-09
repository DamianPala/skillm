from collections.abc import Sequence
from pathlib import Path
from typing import TypedDict, Unpack

from skillm.backend.apply import (
    ApplyItem,
    ApplyOptions,
    apply_preview,
    build_apply_plan,
    run_apply,
)
from skillm.backend.discovery import library_repo_name
from skillm.backend.doctor import _doctor_text, doctor_document, doctor_items
from skillm.backend.frontmatter import Skill, safe_folder_name
from skillm.backend.fsutil import CopyError, _is_git_name, lock_key
from skillm.backend.git import redact_source_error, redact_url_userinfo
from skillm.backend.library import (
    _clone_lock_keys,
    _drop_clone_extras,
    _failure_error,
    _find_removable,
    _in_use,
    _install_one,
    _removal_roots,
    _repeat_flags,
    _report,
    _uninstall_one,
    _vetted_skills_of,
    execute_add,
    plan_add,
    skills_in_folder,
)
from skillm.backend.links import (
    LINK_COPIED,
    LINK_INSTALLED,
    LINK_REMOVED,
    LINK_REPLACED,
    LINK_WOULD_INSTALL,
    LINK_WOULD_REMOVE,
    LINK_WOULD_REPLACE,
    SkillResult,
    TargetOptions,
    _is_link,
    _link_lines,
    _link_text,
    resolve_scope,
    resolve_skill,
)
from skillm.backend.lock import LockFileError, load_lock
from skillm.backend.lookup import lookup_path
from skillm.backend.migration import migrate_old_layout
from skillm.backend.paths import append_action_log, get_paths, home_short
from skillm.backend.reports import (
    _info_text,
    _installed_text,
    _skills_text,
    installed_document,
    skill_info,
    skills_document,
)
from skillm.backend.review import dashboard_document
from skillm.backend.scan.gate import require_library_yes, result_id
from skillm.backend.scan.release import (
    _confirm_problem,
    _confirm_report,
    _confirm_store,
    _other_stored_result,
    release_vetted_outcome,
)
from skillm.backend.shelf_state import ShelveRequest
from skillm.backend.shelves import shelve_skill, unshelve_skill
from skillm.backend.trash import trash_problem
from skillm.backend.update import (
    SKILL_KEPT,
    _clone_lines,
    _update_failures,
    update_libraries,
    update_preview,
    update_targets,
)
from skillm.backend.usage.progress import Progress, stderr_progress_sink
from skillm.backend.usage.readers import SHELF_PREFIX
from skillm.core.errors import (
    EXIT_OK,
    KIND_INVALID_INPUT,
    KIND_ISSUES_FOUND,
    KIND_NOT_FOUND,
    KIND_OPERATION_FAILED,
    KIND_PRECONDITION_FAILED,
    CliError,
    run_context,
)
from skillm.core.output import emit_result, fail, log, preview_fields, require_yes, scanner_text


def cmd_install(
    *,
    project: bool,
    agent: str | None,
    force: bool,
    confirm: bool,
    confirm_id: str | None,
    eu: bool,
    skills: Sequence[str],
    from_repo: str | None,
) -> int:
    scope = resolve_scope(project=project, agent=agent)
    if isinstance(scope, CliError):
        return fail(scope)
    opts = TargetOptions(
        force=force,
        confirm=confirm or confirm_id is not None,
        confirm_id=confirm_id,
        eu=eu,
        repeat_flags=_repeat_flags(project=project, agent=agent, eu=eu),
    )
    dry_run = run_context().dry_run
    names = list(dict.fromkeys(skills))
    resolved = [resolve_skill(name, from_repo) for name in names]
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


def cmd_uninstall(*, skills: Sequence[str], project: bool, agent: str | None) -> int:
    names = list(dict.fromkeys(skills))
    unsafe = [n for n in names if not safe_folder_name(n)]
    if unsafe:
        return fail(
            CliError(
                KIND_INVALID_INPUT,
                f"'{unsafe[0]}' is not a skill folder name",
                hint="A name is one folder name: no path separator, no leading dot",
            )
        )
    scope = resolve_scope(project=project, agent=agent, for_install=False)
    if isinstance(scope, CliError):
        return fail(scope)
    dry_run = run_context().dry_run
    results = [_uninstall_one(n, scope, dry_run) for n in names]
    if not dry_run:  # R9a
        for result in results:
            if result.error is None:
                notes, changed = release_vetted_outcome(result.skill)
                result.notes += notes
                result.mutated |= changed
    done = "Would remove" if dry_run else "Removed"
    return _report("uninstall", scope, results, done, (LINK_REMOVED, LINK_WOULD_REMOVE))


# --- Commands: Library ---


def _entry_data(entry: Path) -> dict[str, str]:
    return {"name": entry.name, "path": str(entry)}


def _migrate_library_layout() -> None:
    if migrate_old_layout(structured=True):
        raise CliError(KIND_OPERATION_FAILED, "Layout migration failed. See diagnostics above.")


def cmd_add(*, source: str, force: bool) -> int:
    dry_run = run_context().dry_run
    completed: list[str] = []
    try:
        plan = plan_add(source, force)
        entry = _entry_data(plan.entry)
        data: dict[str, object] = {
            "source": redact_url_userinfo(source),
            "kind": plan.kind,
            "entry": entry,
            "changed": not dry_run,
            "dry_run": dry_run,
        }
        if plan.replacing:
            data["replaced"] = entry
        if dry_run:
            data.update(preview_fields([str(plan.entry)]))
            verb = "replace" if plan.replacing else "create"
            emit_result(data, f"Would {verb} {home_short(plan.entry)}")
        else:
            _migrate_library_layout()
            data["skills"] = execute_add(plan, completed)
            emit_result(data)
    except CliError as err:
        return fail(err.with_completed(completed))
    except (OSError, ValueError) as err:
        detail = redact_source_error(str(err), source)
        return fail(CliError(KIND_OPERATION_FAILED, f"add: {detail}").with_completed(completed))
    return EXIT_OK


def _remove_entry(entry: Path, completed: list[str]) -> None:
    is_link = _is_link(entry)
    names = (
        [entry.name]
        if is_link
        else [skill.name for skill in skills_in_folder(entry)] or [entry.name]
    )
    if is_link:
        try:
            append_action_log("remove", entry.name, entry.parent, _link_text(entry))
        except OSError as err:
            reason = err.strerror or str(err)
            raise CliError(
                KIND_OPERATION_FAILED,
                f"remove: cannot write the action log before removing "
                f"{home_short(entry)}: {reason}",
            ) from err
    if problem := trash_problem(entry):
        raise CliError(KIND_OPERATION_FAILED, problem)
    completed.append(str(entry))
    if not is_link:
        for skill_name in names:
            append_action_log("remove", skill_name, entry.parent, entry)


def _plan_removal(name: str) -> tuple[Path, bool, list[str], list[str], list[str]]:
    missing = CliError(KIND_NOT_FOUND, f"'{name}' not found in the sources folder or the library")
    if not safe_folder_name(name) or _is_git_name(name):
        raise missing
    found = _find_removable(name)
    paths = get_paths()
    entry, _, is_clone = found or (paths.library / name, paths.library, True)
    target = paths.library / name if is_clone else entry
    roots = _removal_roots(entry, paths.vetted / name if is_clone else None)
    if entry != target:
        roots.extend(_removal_roots(target, None))
    if problem := _in_use(name, roots):
        raise problem
    keys = _clone_lock_keys(name, load_lock()) if is_clone else []
    copies = (
        [str(paths.vetted / name / skill) for skill in _vetted_skills_of(name)] if is_clone else []
    )
    if not (found or copies or keys):
        raise missing
    trashed = [str(target)] if found else []
    return target, is_clone, trashed, copies, keys


def cmd_remove(*, name: str) -> int:
    """Remove a source link or a library clone, refusing while it is in use (R50)."""
    dry_run = run_context().dry_run
    completed: list[str] = []
    try:
        entry, is_clone, trashed, vetted, keys = _plan_removal(name)
        if not dry_run:
            _migrate_library_layout()
            if trashed:
                _remove_entry(entry, completed)
            if is_clone:
                vetted, keys = _drop_clone_extras(name, completed)
            kind = "the library" if is_clone else "the sources folder"
            log.info(f"Removed '{name}' from {kind}")
    except CliError as err:
        return fail(err.with_completed(completed))
    except (CopyError, LockFileError, OSError) as err:
        return fail(CliError(KIND_OPERATION_FAILED, f"remove: {err}").with_completed(completed))
    data: dict[str, object] = {
        "entry": _entry_data(entry),
        "changed": not dry_run and bool(trashed or vetted or keys),
        "dry_run": dry_run,
        "trashed": trashed,
        "vetted_copies": vetted,
        "lock_entries": keys,
    }
    if dry_run:
        data.update(preview_fields([*trashed, *vetted, *keys]))
    emit_result(data, f"Would remove '{name}'" if dry_run else "")
    return EXIT_OK


def cmd_confirm(*, skill: str, from_repo: str | None, id: str | None) -> int:
    """Store the owner's confirmation of a library skill's last stored `warn` or
    confirmable `incomplete` result (R10j); it needs `--yes` (R46)."""
    resolved = resolve_skill(skill, from_repo)
    if isinstance(resolved, CliError):
        return fail(resolved)
    clone = library_repo_name(resolved) if resolved.source == "library" else None
    if clone is None:
        return fail(
            CliError(
                KIND_PRECONDITION_FAILED,
                f"'{resolved.name}' is not a library skill: only a third-party skill "
                "has a scan result to confirm",
            )
        )
    try:
        key = lock_key(clone, resolved.name)
        entry = load_lock().skills.get(key)
    except (CopyError, LockFileError) as exc:
        return fail(CliError(KIND_OPERATION_FAILED, f"'{resolved.name}': {exc}"))
    record = entry.model_scan if entry else None
    problem = _confirm_problem(resolved, record)
    if problem:
        return fail(problem)
    assert record is not None
    if id is not None and id != result_id(record):
        return fail(_other_stored_result(resolved, record, id))
    if record.confirmed_at:
        return _confirm_report(resolved, record, changed=False)
    item = f"{resolved.name} (from {clone}): confirm the stored {record.verdict} result"
    if not require_yes("confirm", "no paid scan; it stores the owner's confirmation", [item]):
        return _confirm_report(resolved, record, changed=False, confirmation_item=item)
    return _confirm_store(resolved, clone, record)


def _shelve_repeat_flags(
    *, shelf: str, hint: str | None, about: str | None, eu: bool
) -> tuple[str, ...]:
    """The flags of this run that the printed confirm command repeats."""
    flags = [f"--shelf={shelf}"]
    if hint is not None:
        flags.append(f"--hint={hint}")
    if about is not None:
        flags.append(f"--about={about}")
    if eu:
        flags.append("--eu")
    return tuple(flags)


class _ShelveValues(TypedDict):
    skill: str
    shelf: str
    from_repo: str | None
    hint: str | None
    about: str | None
    force: bool
    confirm: bool
    confirm_id: str | None
    eu: bool


def cmd_shelve(**values: Unpack[_ShelveValues]) -> int:
    req = ShelveRequest(
        name=values["skill"],
        topic=values["shelf"],
        from_repo=values["from_repo"],
        hint=values["hint"],
        about=values["about"],
        force=values["force"],
        confirm=values["confirm"] or values["confirm_id"] is not None,
        confirm_id=values["confirm_id"],
        eu=values["eu"],
        repeat_flags=_shelve_repeat_flags(
            shelf=values["shelf"],
            hint=values["hint"],
            about=values["about"],
            eu=values["eu"],
        ),
    )
    dry_run = run_context().dry_run
    result = shelve_skill(req, dry_run=dry_run)
    if isinstance(result, CliError):
        return fail(result)
    emit_result(result.as_dict(dry_run), result.text(dry_run))
    return EXIT_OK


def cmd_unshelve(*, skill: str) -> int:
    dry_run = run_context().dry_run
    result = unshelve_skill(skill, dry_run=dry_run)
    if isinstance(result, CliError):
        return fail(result)
    emit_result(result.as_dict(dry_run), result.text(dry_run))
    return EXIT_OK


def cmd_update(*, repo: str | None, force: bool, eu: bool) -> int:
    """`update [repo]`: fetch, compare, and re-scan only what changed (R31 to R31c)."""
    targets = update_targets(repo)
    if isinstance(targets, CliError):
        return fail(targets)
    opts = TargetOptions(force=force, eu=eu, command="update")
    dry_run = run_context().dry_run
    clones = update_libraries(targets, opts, dry_run=dry_run)
    lines = [line for clone in clones for line in _clone_lines(clone)]
    if any(i.status == SKILL_KEPT for c in clones for i in c.skills):
        lines.append("After the owner confirms a flagged result, `skillm update` goes on.")
    data: dict[str, object] = {
        "dry_run": dry_run,
        "clones": [c.as_dict() for c in clones],
        "changed": not dry_run and any(c.changed for c in clones),
    }
    if dry_run:
        data.update(update_preview(clones, opts))
    emit_result(data, "\n".join(lines) or "No git clones in the library")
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
            lines.append(f"{r.skill}: taken off the shelf {SHELF_PREFIX}{r.unshelved_from}")
    return "\n".join(lines)


def cmd_apply(*, file: str, go: bool, eu: bool, confirm: bool) -> int:
    """`apply <file> [--go]`: print the plan, and with `--go` make it (R27)."""
    items = build_apply_plan(Path(file))
    if isinstance(items, CliError):
        return fail(items)
    dry_run = run_context().dry_run
    data: dict[str, object] = {
        "go": go and not dry_run,
        "dry_run": dry_run,
        "plan": [i.as_dict() for i in items],
        "results": [],
        "failed": 0,
        "changed": False,
    }
    if dry_run:
        if go:
            return _emit_apply_preview(items, data, TargetOptions(eu=eu, confirm=confirm))
        data.update(preview_fields([]))
        return _emit_apply_plan(items, data)
    if not go:
        return _emit_apply_plan(items, data)
    results = run_apply(items, ApplyOptions(eu=eu, confirm=confirm))
    if isinstance(results, CliError):
        return fail(results)
    data["results"] = [r.as_dict() for r in results]
    data["failed"] = sum(1 for r in results if r.failure)
    data["changed"] = any(r.changed for r in results)
    emit_result(data, _result_text(results) or "Nothing to change")
    failure = _failure_error("apply", results)
    return fail(failure) if failure else EXIT_OK


def _emit_apply_preview(
    items: list[ApplyItem], data: dict[str, object], opts: TargetOptions
) -> int:
    preview, failure = apply_preview(items, opts)
    if preview is not None:
        data.update(preview)
        data["plan"] = [item.as_dict() for item in items]
        _emit_apply_plan(items, data)
    return fail(failure) if failure else EXIT_OK


def _emit_apply_plan(items: list[ApplyItem], data: dict[str, object]) -> int:
    text = _plan_text(items) or "Nothing to change"
    if items:
        text += "\nNothing was changed; run again with --go to make these changes"
    emit_result(data, text)
    return EXIT_OK


def cmd_path(*, skill: str, from_repo: str | None) -> int:
    found = lookup_path(skill, from_repo)
    if isinstance(found, CliError):
        return fail(found)
    resolved, folder = found
    data = {"name": resolved.name, "path": str(folder), "origin": resolved.origin}
    emit_result(data, scanner_text(str(folder)))  # one line, whatever the folder (R20)
    return EXIT_OK


def cmd_list(*, query: str | None, installed: bool) -> int:
    if installed:
        doc = installed_document(query)
        emit_result(doc, _installed_text(doc))
    else:
        doc = skills_document(query)
        emit_result(doc, _skills_text(doc, query))
    return EXIT_OK


def cmd_info(*, skill: str, from_repo: str | None) -> int:
    doc = skill_info(skill, from_repo)
    if isinstance(doc, CliError):
        return fail(doc)
    emit_result(doc, _info_text(doc))
    return EXIT_OK


def cmd_doctor() -> int:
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


def cmd_dashboard(*, no_cache: bool, eu: bool) -> int:
    """`dashboard --json` prints the rows and the header (R23a); without it the page
    is served until Done or Ctrl+C (R23)."""
    if run_context().json_output:
        progress = Progress(stderr_progress_sink())
        document = dashboard_document(use_cache=not no_cache, progress=progress)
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
    from skillm.dashboard.server import serve_dashboard

    return serve_dashboard(eu=eu, use_cache=not no_cache)
