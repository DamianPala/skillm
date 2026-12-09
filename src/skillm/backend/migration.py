import os
from pathlib import Path

from skillm.backend.discovery import managed_folder_problems
from skillm.backend.fsutil import _below
from skillm.backend.paths import Paths, get_paths, home_short
from skillm.backend.shelves import regenerate_shelves
from skillm.backend.trash import link_free_problem
from skillm.core.errors import KIND_PRECONDITION_FAILED, CliError
from skillm.core.output import log

# --- Migration (R48) ---


def _is_present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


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
    moved old folder and whose new target exists, a link counting as existing (F2).
    Read-only: a link is judged by its own target text and nothing is followed."""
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


def _migration_refusal(messages: list[str], *, structured: bool) -> int:
    if structured:
        raise CliError(KIND_PRECONDITION_FAILED, messages[0], context={"problems": messages})
    for message in messages:
        log.error(message)
    return 1


def migrate_old_layout(*, dry_run: bool = False, structured: bool = False) -> int:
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
    if conflicts:
        return _migration_refusal(
            [
                f"Layout migration refused, nothing changed: {p}. Resolve by hand."
                for p in conflicts
            ],
            structured=structured,
        )
    finished = [m for m in moves if m not in pending]
    folders, link_problems = _split_link_folders(paths)
    plan = _repoint_plan(finished, folders)
    unsafe = _unsafe_migration_paths(paths, pending, link_problems)
    if (pending or plan) and unsafe:
        return _migration_refusal(
            [f"Layout migration refused, nothing changed: {p}." for p in unsafe],
            structured=structured,
        )
    if dry_run:
        return 0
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
        log.info(f"Repointed {len(plan)} link(s) from the old folders into the new ones")
    return code


def _refuse_unsafe_managed_folders() -> bool:
    """Log and return True when the skillm folder, the library or a clone is a link."""
    problems = managed_folder_problems()
    for problem in problems:
        log.error(f"Refusing to write: {problem}. Resolve it by hand.")
    return bool(problems)
