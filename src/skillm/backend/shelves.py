import os
from dataclasses import dataclass, field
from pathlib import Path

from skillm.backend.discovery import _clone_of, find_all_by_name, find_skill, library_repo_name
from skillm.backend.frontmatter import Skill
from skillm.backend.fsutil import CopyError, _below, _real, _resolve_path, _same_folder
from skillm.backend.links import (
    _LINK_FAILURE_KINDS,
    LINK_NOT_A_LINK,
    LINK_WOULD_INSTALL,
    LINK_WOULD_REMOVE,
    LINK_WOULD_REPLACE,
    LinkResult,
    SkillResult,
    _is_link,
    _link_lines,
    _log_change,
    install_into_folders,
    resolve_scope,
    resolve_skill,
    uninstall_from_folders,
)
from skillm.backend.paths import get_paths, home_short
from skillm.backend.scan.gate import prepare_outcome, require_library_yes, scan_preview
from skillm.backend.scan.release import release_vetted_copies, release_vetted_targets
from skillm.backend.shelf_state import (
    _SHELF_ACTIVE_CHARS,
    _SHELF_SKILL_NAME_RE,
    _TOPIC_RE,
    SHELF_DESCRIPTION_LIMIT,
    ShelfEntry,
    ShelfFile,
    ShelfState,
    ShelveRequest,
    _shelf_install_folders,
    _single_line,
    check_shelf_sizes,
    live_entries,
    load_shelf_state,
    render_shelf,
    save_shelf_state,
    write_shelves,
)
from skillm.backend.usage.readers import SHELF_PREFIX
from skillm.backend.vetted import vetted_path
from skillm.core.errors import (
    KIND_CONFLICT,
    KIND_INVALID_INPUT,
    KIND_NOT_FOUND,
    KIND_OPERATION_FAILED,
    CliError,
)
from skillm.core.output import _CONTROL_CHARS, log, preview_fields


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
    vetted_changed: bool = False
    confirmation_item: str | None = None
    release_targets: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return (
            self.vetted_changed
            or self.action != "already_shelved"
            or bool(self.shelf_link and self.shelf_link.changed)
            or any(link.changed for link in self.uninstalled)
            or any(shelf.status == "removed" for shelf in self.shelves)
        )

    def as_dict(self, dry_run: bool) -> dict[str, object]:
        data: dict[str, object] = {
            "dry_run": dry_run,
            "skill": self.skill,
            "action": self.action,
            "topic": self.topic,
            "folder": self.folder,
            "uninstalled": [link.as_dict() for link in self.uninstalled],
            "shelves": [f.as_dict() for f in self.shelves],
            "changed": not dry_run and self.changed,
        }
        if self.previous_topic:
            data["previous_topic"] = self.previous_topic
        if self.notes:
            data["notes"] = list(self.notes)
        if self.shelf_link:
            data["shelf_link"] = self.shelf_link.as_dict()
        if dry_run:
            data.update(self._preview_fields())
        return data

    def _preview_fields(self) -> dict[str, object]:
        links = [*self.uninstalled, *([self.shelf_link] if self.shelf_link else [])]
        targets = [
            str(link.path)
            for link in links
            if link.status in (LINK_WOULD_INSTALL, LINK_WOULD_REMOVE, LINK_WOULD_REPLACE)
        ]
        if self.action != "already_shelved":
            targets.insert(0, f"{self.skill} ({SHELF_PREFIX}{self.topic})")
        if self.previous_topic:
            targets.append(f"{self.skill} ({SHELF_PREFIX}{self.previous_topic})")
        targets += self.release_targets
        return preview_fields(targets, [self.confirmation_item] if self.confirmation_item else [])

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
    elif any(os.path.lexists(f / shelf) for f in (paths.claude_skills, paths.shared_skills)):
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


def _with_entry(state: ShelfState, name: str, folder: str, req: ShelveRequest) -> ShelfState:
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


def _folder_clash(existing: ShelfEntry | None, name: str, target: Path) -> CliError | None:
    """R11b: one name never has two folders; an entry in a library clone and the
    vetted copy of the same skill from that clone count as one."""
    if existing is None or _same_folder(existing.folder, target):
        return None
    clone = _clone_of(_real(existing.folder))
    if clone is not None and _same_folder(str(get_paths().vetted / clone / name), target):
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
    preview = _with_entry(state, skill.name, str(_resolve_path(skill.path)), req)
    problem = check_topic_name(req.topic, state) or check_shelf_sizes(preview, [req.topic])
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
    return _resolve_path(skill.path)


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


def _prepare_shelve_target(
    req: ShelveRequest, skill: Skill, dry_run: bool
) -> tuple[Path, list[str], bool, str | None] | CliError:
    opts = req.target_options()
    target = _expected_target(skill)
    notes: list[str] = []
    confirmation_item = None
    if skill.source == "library":
        if dry_run:
            preview = scan_preview(skill, opts, check=True)
            if preview.error:
                return preview.error
            notes.append(preview.dry_run_note())
            confirmation_item = preview.item
        else:
            require_library_yes("shelve", [skill], opts)
    if dry_run:
        return target, notes, False, confirmation_item
    outcome = prepare_outcome(skill, opts)
    if outcome.error or outcome.target is None:
        return outcome.error or CliError(
            KIND_OPERATION_FAILED, f"'{skill.name}' could not be prepared"
        )
    return outcome.target, list(outcome.notes), outcome.changed, None


def shelve_skill(req: ShelveRequest, *, dry_run: bool = False) -> ShelfChange | CliError:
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
    prepared = _prepare_shelve_target(req, skill, dry_run)
    if isinstance(prepared, CliError):
        return prepared
    target, notes, vetted_changed, confirmation_item = prepared
    plan = _plan_shelve(req, state, skill.name, target)  # the folder it made
    if isinstance(plan, CliError):
        return plan
    change, new_state, installed = plan
    change.notes = notes
    change.vetted_changed = vetted_changed
    change.confirmation_item = confirmation_item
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
    new_state.leads = {t: v for t, v in new_state.leads.items() if t in new_state.topics()}
    change = ShelfChange(name, entry.topic, entry.folder, "unshelved")
    paths = get_paths()
    if dry_run:
        change.uninstalled = uninstall_from_folders(
            name, [paths.shelf_links], dry_run=True, action="unshelve"
        )
        if release:
            removing = [
                link.path for link in change.uninstalled if link.status == LINK_WOULD_REMOVE
            ]
            change.release_targets = release_vetted_targets(name, removing)
        return change
    # The state goes last, so a run that stopped before it is repeated whole.
    try:
        change.shelves = write_shelves(new_state, {entry.topic})
        change.uninstalled = uninstall_from_folders(name, [paths.shelf_links], action="unshelve")
        problem = _shelve_failure(change)
        if problem:
            return problem
        save_shelf_state(new_state)
    except OSError as err:
        return _interrupted("unshelve", name, err)
    if release:  # R9a: the lock entry keeps the scan results
        change.notes += release_vetted_copies(name)
    return change


def take_off_shelf(name: str, target: Path, dry_run: bool) -> ShelfChange | CliError | None:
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
            log.error(f"Layout migration could not regenerate the shelves: {state.message}")
        return not moved_now
    moved = _moved_entries(state, moves)
    if not state.entries or (not moved_now and moved == state and not shelves_out_of_date(state)):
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
