import json
import os
import stat
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from skillm.backend.discovery import _clone_of
from skillm.backend.discovery import _group_by_name
from skillm.backend.discovery import _scan_all_raw
from skillm.backend.discovery import find_skill
from skillm.backend.discovery import managed_folder_problems
from skillm.backend.discovery import scan_tree
from skillm.backend.discovery import skill_repo_name
from skillm.backend.frontmatter import Skill
from skillm.backend.fsutil import CopyError
from skillm.backend.fsutil import _Dir
from skillm.backend.fsutil import _real
from skillm.backend.links import _is_link
from skillm.backend.lock import LockEntry
from skillm.backend.lookup import _PICKED_NOTE
from skillm.backend.lookup import _clone_link_fix
from skillm.backend.lookup import _folder_entries
from skillm.backend.lookup import _plain_name
from skillm.backend.lookup import _scope_folders
from skillm.backend.lookup import _shelved_fix
from skillm.backend.paths import get_paths
from skillm.backend.paths import home_short
from skillm.backend.reports import _ReportContext
from skillm.backend.reports import _report_context
from skillm.backend.reports import _short
from skillm.backend.review import find_leftovers
from skillm.backend.scan.gate import render_command
from skillm.backend.scan.rule import _clip
from skillm.backend.shelf_state import SHELF_DESCRIPTION_LIMIT
from skillm.backend.shelf_state import SHELF_FORM_CLAUDE
from skillm.backend.shelf_state import SHELF_FORM_SHARED
from skillm.backend.shelf_state import ShelfState
from skillm.backend.shelf_state import live_entries
from skillm.backend.shelf_state import shelf_description
from skillm.backend.usage.readers import SHELF_PREFIX
from skillm.backend.vetted import _open_vetted_root
from skillm.backend.vetted import check_vetted_copy
from skillm.backend.vetted import vetted_path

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
