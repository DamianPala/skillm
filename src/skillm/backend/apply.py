import os
import shutil
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from skillm.backend.discovery import (
    _group_by_name,
    _scan_all_raw,
    find_skill,
    managed_folder_problems,
)
from skillm.backend.frontmatter import Skill, safe_folder_name
from skillm.backend.fsutil import _is_git_name, _remove_tree, _same_folder
from skillm.backend.library import _failure_error, _install_one, _is_inside, keep_own_skill
from skillm.backend.links import (
    SkillResult,
    TargetOptions,
    _is_link,
    _log_change,
    resolve_scope,
    uninstall_from_folders,
)
from skillm.backend.paths import append_action_log, get_paths, home_short
from skillm.backend.review import (
    TIER_INSTALLED,
    TIER_LIBRARY,
    TIER_SHELVED,
    Leftover,
    find_leftovers,
    read_untrusted_json,
)
from skillm.backend.scan.gate import require_library_yes, scan_preview
from skillm.backend.scan.release import release_vetted_outcome, release_vetted_targets
from skillm.backend.shelf_state import _TOPIC_RE, ShelfState, ShelveRequest, load_shelf_state
from skillm.backend.shelves import (
    _expected_target,
    _interrupted,
    check_topic_name,
    shelve_skill,
    unshelve_skill,
)
from skillm.backend.trash import (
    is_link_path,
    link_free_problem,
    link_target_text,
    trash_problem,
)
from skillm.backend.update import _tree_digest
from skillm.backend.usage.readers import SHELF_PREFIX
from skillm.core.errors import (
    KIND_CONFLICT,
    KIND_INVALID_INPUT,
    KIND_NOT_FOUND,
    KIND_OPERATION_FAILED,
    KIND_PRECONDITION_FAILED,
    CliError,
)
from skillm.core.output import preview_fields

# --- Apply (R27 to R27d) ---
# `build_apply_plan` and `run_apply` take plain values, so the page's undo and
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
    kept_paths: list[str] = field(default_factory=list)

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
    if name.startswith(SHELF_PREFIX) and name[len(SHELF_PREFIX) :] in (world.shelf.topics()):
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
        f"the decisions file {home_short(path)} has {count} apply refuses; nothing was changed",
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
                    PlannedChange(ACT_INSTALL, str(folder), f"install into {home_short(folder)}")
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
            entry is None or entry.topic != topic or not _same_folder(entry.folder, target)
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
        item.kept_paths = [str(k.link) for k in kept]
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


def _rescue_copy(name: str, entry: Path) -> tuple[Path | None, CliError | None, bool]:
    """Copy a real folder to `rescued/<name>`, links kept as links; a copy that is
    already there and equal is kept (an interrupted run). R27b."""
    paths = get_paths()
    problem = link_free_problem(paths.rescued, paths.home)
    if problem:
        return (
            None,
            CliError(KIND_PRECONDITION_FAILED, f"the rescued folder is unusable: {problem}"),
            False,
        )
    dest = paths.rescued / name
    if os.path.lexists(dest):
        if _tree_digest(dest) == _tree_digest(entry):
            return dest, None, False
        return (
            None,
            CliError(
                KIND_CONFLICT,
                f"'{name}': {home_short(dest)} already holds a different copy, so "
                f"{home_short(entry)} was left in place",
                hint="Move the old copy away, then run apply again",
            ),
            False,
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
        return (
            None,
            CliError(KIND_OPERATION_FAILED, f"'{name}': cannot copy {home_short(entry)}: {err}"),
            False,
        )
    return dest, None, True


def _trash_entry(name: str, entry: Path, *, action: str, notes: list[str]) -> CliError | None:
    """Remove a link or send a real folder to the trash, logging it (R26a)."""
    is_link = is_link_path(entry)
    if is_link:
        try:
            append_action_log(action, name, entry.parent, link_target_text(entry))
        except OSError as err:
            reason = err.strerror or str(err)
            return CliError(
                KIND_OPERATION_FAILED,
                f"'{name}': cannot write the action log before removing "
                f"{home_short(entry)}: {reason}",
            )
    if problem := trash_problem(entry):
        return CliError(KIND_OPERATION_FAILED, f"'{name}': {problem}")
    notes.append(
        f"removed link {home_short(entry)}" if is_link else f"sent {home_short(entry)} to the trash"
    )
    if not is_link:
        problem = _log_change(action, name, entry.parent, entry)
        if problem:
            notes.append(problem)
    return None


def _rescue_and_trash(
    item: ApplyItem, entry: Path, result: SkillResult, *, need_skill: bool
) -> CliError | None:
    name = item.decision.name
    if item.copy_only:
        dest, err, copied = _rescue_copy(name, entry)
        result.mutated |= copied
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
            result.mutated = True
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
        return _install_one(name, item.skill or CliError(KIND_NOT_FOUND, name), opts, scope, False)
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
    result.links = ([change.shelf_link] if change.shelf_link else []) + change.uninstalled
    result.notes += change.notes
    result.mutated |= change.changed
    return result


def _remove_leftovers(item: ApplyItem, result: SkillResult) -> CliError | None:
    """Remove leftover links; rescue a copy-only folder before sending it to trash."""
    name = item.decision.name
    for left in item.leftovers:
        if not left.is_link and item.copy_only:
            dest, err, copied = _rescue_copy(name, left.entry)
            result.mutated |= copied
            if err or dest is None:
                return err
            result.notes.append(f"kept a copy of {home_short(left.entry)} in {home_short(dest)}")
        err = _trash_entry(name, left.entry, action="leftover_remove", notes=result.notes)
        if err:
            return err
        result.mutated = True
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
    notes, changed = release_vetted_outcome(name)
    result.notes += notes
    result.mutated |= changed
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
        return SkillResult(item.decision.name, error=_interrupted("apply", item.decision.name, err))


def _library_scans(items: list[ApplyItem]) -> list[Skill]:
    """The library skills the plan installs or shelves: each goes through the gate."""
    return [
        i.skill
        for i in items
        if i.skill is not None and i.skill.source == "library" and i.needs(ACT_INSTALL, ACT_SHELVE)
    ]


def apply_preview(
    items: list[ApplyItem], opts: TargetOptions
) -> tuple[dict[str, object] | None, CliError | None]:
    scans = {s.name: scan_preview(s, opts, check=True) for s in _library_scans(items)}
    results: list[SkillResult] = []
    ready: list[ApplyItem] = []
    gate_items: list[str] = []
    for item in items:
        name = item.decision.name
        scan = scans.get(name)
        error = scan.error if scan else None
        results.append(SkillResult(name, error=error))
        if error:
            item.notes.append(f"--go will refuse this: {error.message}")
            continue
        ready.append(item)
        if scan:
            gate_items.append(scan.item)
    failure = _failure_error("apply", results)
    fields = preview_fields(_apply_targets(ready), gate_items)
    if failure and not fields["targets"]:
        return None, failure
    fields["requires_confirmation"] = bool(scans)
    fields["failed"] = sum(1 for r in results if r.error)
    return fields, failure


def _apply_targets(items: list[ApplyItem]) -> list[str]:
    targets = [f"{i.decision.name}: {c.text}" for i in items for c in i.changes]
    targets += [path for item in items for path in item.kept_paths]
    targets += [path for item in items for path in _apply_release_targets(item)]
    return targets


def _apply_release_targets(item: ApplyItem) -> list[str]:
    if item.decision.tier != TIER_LIBRARY:
        return []
    name = item.decision.name
    removing = [Path(c.folder) / name for c in item.changes if c.action == ACT_UNINSTALL]
    if item.needs(ACT_UNSHELVE):
        removing.append(get_paths().shelf_links / name)
    return release_vetted_targets(name, removing)


def run_apply(items: list[ApplyItem], options: ApplyOptions) -> list[SkillResult] | CliError:
    """Make the planned changes, one decision after another; a decision that fails
    does not stop the others (R27). Before any change: the managed folders and the
    owner's yes for the library skills it scans (R46)."""
    problems = managed_folder_problems()
    if problems:
        return CliError(KIND_PRECONDITION_FAILED, f"{problems[0]}; nothing was changed")
    library = _library_scans(items)
    if library:
        gate = TargetOptions(eu=options.eu, confirm=options.confirm, command="install")
        require_library_yes("apply", library, gate)
    return [_run_item(item, options) for item in items]
