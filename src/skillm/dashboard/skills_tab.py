import hashlib
import os
import re
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from skillm.backend.copies import make_scanned_copy
from skillm.backend.discovery import _skill_priority
from skillm.backend.discovery import find_all_by_name
from skillm.backend.discovery import library_repo_name
from skillm.backend.discovery import scan_all_marked
from skillm.backend.discovery import skill_repo_name
from skillm.backend.doctor import DoctorItem
from skillm.backend.doctor import SEVERITY_NOTE
from skillm.backend.doctor import SEVERITY_PROBLEM
from skillm.backend.doctor import doctor_document
from skillm.backend.doctor import doctor_items
from skillm.backend.doctor import fix_text
from skillm.backend.frontmatter import SOURCE_PROJECT
from skillm.backend.frontmatter import Skill
from skillm.backend.frontmatter import safe_folder_name
from skillm.backend.fsutil import CopyError
from skillm.backend.fsutil import _same_folder
from skillm.backend.fsutil import lock_key
from skillm.backend.links import LINK_FAILED
from skillm.backend.links import TargetOptions
from skillm.backend.links import _is_link
from skillm.backend.links import _log_change
from skillm.backend.links import uninstall_from_folders
from skillm.backend.lock import LockFileError
from skillm.backend.lock import VettedRecord
from skillm.backend.lock import load_lock
from skillm.backend.lookup import _scope_folders
from skillm.backend.paths import get_paths
from skillm.backend.paths import home_short
from skillm.backend.reports import _report_context
from skillm.backend.reports import _skill_row
from skillm.backend.reports import skills_document
from skillm.backend.review import TIER_INSTALLED
from skillm.backend.review import TIER_LIBRARY
from skillm.backend.review import TIER_SHELVED
from skillm.backend.review import _Place
from skillm.backend.scan.gate import scan_gate
from skillm.backend.scan.release import release_vetted_copies
from skillm.backend.scan.rule import EU_BASE_URL
from skillm.backend.scan.rule import GLOBAL_BASE_URL
from skillm.backend.scan.rule import MODEL_EXIT_VERDICTS
from skillm.backend.scan.rule import _FINDINGS_SHOWN
from skillm.backend.scan.rule import _FINDING_CHARS
from skillm.backend.scan.rule import _clip
from skillm.backend.shelf_state import ShelfState
from skillm.backend.shelf_state import _single_line
from skillm.backend.shelves import _expected_target
from skillm.backend.shelves import unshelve_skill
from skillm.backend.trash import trash_available
from skillm.backend.usage.progress import Progress
from skillm.backend.vetted import check_vetted_copy
from skillm.backend.vetted import vetted_path
from skillm.core.errors import CliError
from skillm.core.errors import KIND_NOT_FOUND
from skillm.core.errors import KIND_OPERATION_FAILED
from skillm.core.output import scanner_text
from skillm.dashboard.changes import ChangeRequest
from skillm.dashboard.changes import ChangeResult
from skillm.dashboard.changes import DASHBOARD_DESCRIPTION_MAX
from skillm.dashboard.changes import ST_CONFIRM_REPLACE
from skillm.dashboard.changes import ST_DONE
from skillm.dashboard.changes import ST_FAILED
from skillm.dashboard.changes import TIERS
from skillm.dashboard.changes import _RESULT_ID_RE
from skillm.dashboard.changes import _error_result
from skillm.dashboard.changes import _optional_text
from skillm.dashboard.changes import _refused
from skillm.dashboard.changes import shelf_topics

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
