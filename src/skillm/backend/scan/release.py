import os
import stat
from collections.abc import Sequence
from pathlib import Path

from skillm.backend.frontmatter import Skill
from skillm.backend.fsutil import CopyError
from skillm.backend.links import (
    _install_folders_to_check,
    _log_change,
    extra_agent_names,
    find_project_root,
)
from skillm.backend.lock import (
    LockFileError,
    ModelScanRecord,
    _now,
    clear_vetted,
    confirm_model_scan,
    load_lock,
    locked_lock,
)
from skillm.backend.paths import AGENT_CONFIGS, _agent_global_dir, get_paths, home_short
from skillm.backend.scan.gate import _finding_lines, result_id
from skillm.backend.vetted import check_key_free, drop_vetted_copy, vetted_path
from skillm.core.errors import (
    EXIT_OK,
    KIND_CONFLICT,
    KIND_OPERATION_FAILED,
    KIND_PRECONDITION_FAILED,
    CliError,
    run_context,
)
from skillm.core.output import emit_result, fail, log, preview_fields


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


def _confirm_report(
    skill: Skill, record: ModelScanRecord, *, changed: bool, confirmation_item: str | None = None
) -> int:
    dry_run = run_context().dry_run
    if record.confirmed_at:
        text = f"{skill.name}: the {record.verdict} result is confirmed ({record.confirmed_at})"
    else:
        text = f"{skill.name}: would confirm the stored {record.verdict} result"
    data: dict[str, object] = {
        "skill": skill.name,
        "verdict": record.verdict,
        "confirmed_at": record.confirmed_at,
        "changed": changed,
        "dry_run": dry_run,
    }
    if dry_run:
        data.update(preview_fields([], [confirmation_item] if confirmation_item else []))
    emit_result(data, text)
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


def _links_into(folder: Path, vetted: Path, removing: frozenset[str] = frozenset()) -> bool:
    """True when an entry of `folder` is a link that leads to the vetted copy. A
    folder that does not exist holds none; one that cannot be read raises OSError, so
    the caller keeps the copy."""
    wanted = os.path.realpath(vetted)
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if os.path.abspath(entry.path) in removing:
                    continue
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


def _unchecked_or_linked(
    vetted: Path, removing: frozenset[str] = frozenset()
) -> tuple[bool, str | None]:
    """(a link to the vetted copy was found, why the check could not be completed).
    The copy may be dropped only when both are false and None (R9a)."""
    folders, problems = _vetted_link_folders()
    if problems:
        return False, problems[0].strip()
    for folder in folders:
        try:
            if _links_into(folder, vetted, removing):
                return True, None
        except OSError as exc:
            return False, f"{home_short(folder)} cannot be read: {exc.strerror or exc}"
    return False, None


def _release_one(key: str) -> tuple[list[str], bool]:
    clone, _, skill = key.partition("/")
    vetted = vetted_path(clone, skill)
    linked, unchecked = _unchecked_or_linked(vetted)
    if linked:
        return [], False
    if unchecked:
        return [f"warning: the vetted copy of {skill} ({clone}) stays: {unchecked}"], False
    try:
        with locked_lock() as lock:
            entry = lock.skills.get(key)
            if entry is None or entry.vetted is None:
                return [], False
            clear_vetted(entry)  # first: a crash then leaves an orphan, not a bad entry
            drop_vetted_copy(clone, skill)
    except (CopyError, LockFileError, OSError) as exc:
        return [f"warning: cannot drop the vetted copy of {skill} ({clone}): {exc}"], False
    notes = [f"dropped the vetted copy of {skill} ({clone}): nothing links to it"]
    problem = _log_change("vetted_drop", skill, vetted.parent, vetted)
    return notes + ([problem] if problem else []), True


def release_vetted_copies(name: str) -> list[str]:
    return release_vetted_outcome(name)[0]


def _vetted_keys(name: str) -> list[str]:
    return [
        key
        for key, entry in load_lock().skills.items()
        if entry.vetted is not None and key.partition("/")[2] == name
    ]


def release_vetted_targets(name: str, removing: Sequence[Path]) -> list[str]:
    """Which copies would no longer have any links after the planned removals."""
    try:
        keys = _vetted_keys(name)
    except LockFileError:
        return []
    gone = frozenset(os.path.abspath(path) for path in removing)
    targets: list[str] = []
    for key in keys:
        clone, _, skill = key.partition("/")
        vetted = vetted_path(clone, skill)
        if _unchecked_or_linked(vetted, gone) == (False, None):
            targets.append(str(vetted))
    return targets


def release_vetted_outcome(name: str) -> tuple[list[str], bool]:
    """R9a: drop the vetted copy of every library skill called `name` that no global
    install folder, project install folder or shelf links to, and clear its vetted
    record; the scan results stay. Returns the lines to show the owner. `uninstall`
    and `unshelve` call it after they removed their links."""
    try:
        keys = _vetted_keys(name)
    except LockFileError as exc:
        return [f"warning: no vetted copy was dropped, the lock file is unusable: {exc}"], False
    notes: list[str] = []
    changed = False
    for key in keys:
        lines, dropped = _release_one(key)
        notes.extend(lines)
        changed |= dropped
    return notes, changed
