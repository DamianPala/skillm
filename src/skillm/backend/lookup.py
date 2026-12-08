import os
import shlex
from dataclasses import replace
from pathlib import Path

from skillm.backend.discovery import _scan_all_raw
from skillm.backend.discovery import _skill_priority
from skillm.backend.discovery import find_all_by_name
from skillm.backend.discovery import find_skill
from skillm.backend.discovery import library_repo_name
from skillm.backend.discovery import skill_repo_name
from skillm.backend.frontmatter import SOURCE_PROJECT
from skillm.backend.frontmatter import Skill
from skillm.backend.frontmatter import safe_folder_name
from skillm.backend.fsutil import CopyError
from skillm.backend.fsutil import _is_git_name
from skillm.backend.fsutil import _real
from skillm.backend.fsutil import _same_folder
from skillm.backend.fsutil import lock_key
from skillm.backend.links import find_project_root
from skillm.backend.lock import LockFileError
from skillm.backend.lock import ModelScanRecord
from skillm.backend.lock import load_lock
from skillm.backend.lock import model_scan_cleared
from skillm.backend.paths import IGNORED_DIRS
from skillm.backend.paths import get_paths
from skillm.backend.scan.gate import _finding_lines
from skillm.backend.scan.gate import result_id
from skillm.backend.shelf_state import ShelfState
from skillm.backend.shelf_state import load_shelf_state
from skillm.backend.vetted import check_vetted_copy
from skillm.backend.vetted import vetted_path
from skillm.core.errors import CliError
from skillm.core.errors import KIND_NOT_FOUND
from skillm.core.errors import KIND_NOT_INSTALLED
from skillm.core.errors import KIND_OPERATION_FAILED
from skillm.core.errors import KIND_SCAN_BLOCKED
from skillm.core.errors import KIND_SCAN_FLAGGED
from skillm.core.errors import KIND_VETTED_CHANGED
from skillm.core.errors import KIND_VETTED_MISSING
from skillm.core.output import scanner_text

# --- Reports: path, list, info, doctor ---
# The read-only commands of R19 to R22a, R43a, R43b and R44. Each one has a function
# that takes plain values and returns a document or a CliError, so the dashboard's
# Skills and Health tabs call it without argparse; `cmd_*` only prints. Everything a
# skill, a clone or a scanner wrote is shown through `scanner_text` in the text forms.

_PICKED_NOTE = "the shared-name rule (R3) picks one"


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


def _plain_name(name: str) -> bool:
    """A name a suggested command can take as it is: `remove` and `uninstall` refuse
    git-like and unsafe names, and a leading `-` would read as an option."""
    return (
        safe_folder_name(name) and not _is_git_name(name) and not name.startswith("-")
    )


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
