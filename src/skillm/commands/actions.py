from collections.abc import Sequence
from pathlib import Path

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
from skillm.backend.links import resolve_scope
from skillm.backend.links import resolve_skill
from skillm.backend.lock import LockFileError
from skillm.backend.lock import load_lock
from skillm.backend.lookup import lookup_path
from skillm.backend.paths import append_action_log
from skillm.backend.paths import get_paths
from skillm.backend.reports import _info_text
from skillm.backend.reports import _installed_text
from skillm.backend.reports import _skills_text
from skillm.backend.reports import installed_document
from skillm.backend.reports import skill_info
from skillm.backend.reports import skills_document
from skillm.backend.review import dashboard_document
from skillm.backend.scan.gate import require_library_yes
from skillm.backend.scan.gate import result_id
from skillm.backend.scan.release import _confirm_problem
from skillm.backend.scan.release import _confirm_report
from skillm.backend.scan.release import _confirm_store
from skillm.backend.scan.release import _other_stored_result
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
from skillm.core.errors import CliError
from skillm.core.errors import EXIT_OK
from skillm.core.errors import KIND_INVALID_INPUT
from skillm.core.errors import KIND_ISSUES_FOUND
from skillm.core.errors import KIND_OPERATION_FAILED
from skillm.core.errors import KIND_PRECONDITION_FAILED
from skillm.core.errors import run_context
from skillm.core.output import emit_result
from skillm.core.output import fail
from skillm.core.output import log
from skillm.core.output import require_yes
from skillm.core.output import scanner_text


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
                result.notes += release_vetted_copies(result.skill)
    done = "Would remove" if dry_run else "Removed"
    return _report("uninstall", scope, results, done, (LINK_REMOVED, LINK_WOULD_REMOVE))


# --- Commands: Library ---


def cmd_add(*, source: str, force: bool) -> int:
    source_type, url = classify_source(source)
    if source_type == "url":
        return _add_url(url, force)
    if source_type in ("git", "github"):
        return _add_git(url, force)
    return _add_local(source, force)


def cmd_remove(*, name: str) -> int:
    """Remove a source link or a library clone, refusing while it is in use (R50)."""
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
    if not require_yes(
        "confirm", "no paid scan; it stores the owner's confirmation", [item]
    ):
        return _confirm_report(resolved, record, changed=False)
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


def cmd_shelve(
    *,
    skill: str,
    shelf: str,
    from_repo: str | None,
    hint: str | None,
    about: str | None,
    force: bool,
    confirm: bool,
    confirm_id: str | None,
    eu: bool,
) -> int:
    req = ShelveRequest(
        name=skill,
        topic=shelf,
        from_repo=from_repo,
        hint=hint,
        about=about,
        force=force,
        confirm=confirm or confirm_id is not None,
        confirm_id=confirm_id,
        eu=eu,
        repeat_flags=_shelve_repeat_flags(shelf=shelf, hint=hint, about=about, eu=eu),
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


def cmd_apply(*, file: str, go: bool, eu: bool, confirm: bool) -> int:
    """`apply <file> [--go]`: print the plan, and with `--go` make it (R27)."""
    items = build_apply_plan(Path(file))
    if isinstance(items, CliError):
        return fail(items)
    go = go and not run_context().dry_run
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
    results = run_apply(items, ApplyOptions(eu=eu, confirm=confirm))
    if isinstance(results, CliError):
        return fail(results)
    data["results"] = [r.as_dict() for r in results]
    data["failed"] = sum(1 for r in results if r.failure)
    emit_result(data, _result_text(results) or "Nothing to change")
    failure = _failure_error("apply", results)
    return fail(failure) if failure else EXIT_OK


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
