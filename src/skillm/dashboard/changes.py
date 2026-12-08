import json
import os
import re
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path

from skillm.backend.apply import ACT_LEFTOVER
from skillm.backend.apply import _rescue_copy
from skillm.backend.discovery import _skill_priority
from skillm.backend.discovery import find_all_by_name
from skillm.backend.discovery import find_skill
from skillm.backend.discovery import library_repo_name
from skillm.backend.discovery import skill_repo_name
from skillm.backend.frontmatter import Skill
from skillm.backend.frontmatter import safe_folder_name
from skillm.backend.fsutil import CopyError
from skillm.backend.fsutil import _atomic_write
from skillm.backend.fsutil import _same_folder
from skillm.backend.fsutil import lock_key
from skillm.backend.library import _install_one
from skillm.backend.library import keep_own_skill
from skillm.backend.links import LINK_FAILED
from skillm.backend.links import LINK_NOT_A_LINK
from skillm.backend.links import TargetOptions
from skillm.backend.links import _link_text
from skillm.backend.links import _log_change
from skillm.backend.links import resolve_scope
from skillm.backend.links import uninstall_from_folders
from skillm.backend.lock import LockFileError
from skillm.backend.lock import load_lock
from skillm.backend.paths import get_paths
from skillm.backend.paths import home_short
from skillm.backend.review import NOTES_VERSION
from skillm.backend.review import TIER_INSTALLED
from skillm.backend.review import TIER_LEFTOVER
from skillm.backend.review import TIER_LIBRARY
from skillm.backend.review import TIER_SHELVED
from skillm.backend.review import _Place
from skillm.backend.review import _install_places
from skillm.backend.review import _leftover_places
from skillm.backend.review import _place_priority
from skillm.backend.review import _shelf_places
from skillm.backend.review import find_leftovers
from skillm.backend.review import read_notes
from skillm.backend.scan.gate import _finding_lines
from skillm.backend.scan.gate import _note_lines
from skillm.backend.scan.gate import result_id
from skillm.backend.scan.release import release_vetted_copies
from skillm.backend.scan.rule import _read_skill_md_below
from skillm.backend.shelf_state import SHELF_DESCRIPTION_LIMIT
from skillm.backend.shelf_state import SHELF_FORM_CLAUDE
from skillm.backend.shelf_state import SHELF_FORM_SHARED
from skillm.backend.shelf_state import ShelfState
from skillm.backend.shelf_state import ShelveRequest
from skillm.backend.shelf_state import _TOPIC_RE
from skillm.backend.shelf_state import live_entries
from skillm.backend.shelf_state import load_shelf_state
from skillm.backend.shelf_state import shelf_description
from skillm.backend.shelves import _expected_target
from skillm.backend.shelves import shelve_skill
from skillm.backend.shelves import unshelve_skill
from skillm.backend.trash import trash_available
from skillm.backend.trash import trash_path
from skillm.backend.update import _tree_digest
from skillm.backend.usage.readers import SHELF_PREFIX
from skillm.core.errors import CliError
from skillm.core.errors import KIND_CONFLICT
from skillm.core.errors import KIND_OPERATION_FAILED
from skillm.core.errors import KIND_SCAN_BLOCKED
from skillm.core.errors import KIND_SCAN_FLAGGED
from skillm.core.errors import RunContext
from skillm.core.errors import run_context
from skillm.core.errors import set_run_context
from skillm.core.output import log
from skillm.core.output import scanner_text

# --- Dashboard ---
# The page server (R23, R23b) and every change the Review tab can make (R24 to R24h,
# R45). The logic is here and in the install, shelf and scan-gate functions it calls;
# the page (further down) only shows what these return and posts the owner's clicks, so
# the tests cover the behavior without a browser. A click counts as the owner's yes
# (R46): it runs the same gate as `install --yes`, and a refusal comes back as data.

DASHBOARD_TOKEN_HEADER = "X-Skillm-Token"
DASHBOARD_JSON_CSP = "default-src 'none'; frame-ancestors 'none'"
DASHBOARD_BODY_MAX = 64 * 1024  # a request body over this is refused
DASHBOARD_NOTE_MAX = 2000
DASHBOARD_HINT_MAX = 300

DASHBOARD_DESCRIPTION_MAX = 4096  # characters of a description in a row
DASHBOARD_MAX_CONNECTIONS = 16  # open connections at once; more are closed at once
DASHBOARD_REQUEST_SECONDS = 10.0  # the whole time for a request's headers and body
DASHBOARD_FORCE_SECONDS = 30.0  # Ctrl+C presses force an exit only after this long
TIERS = (TIER_INSTALLED, TIER_SHELVED, TIER_LIBRARY)
_RESULT_ID_RE = re.compile(r"^[0-9a-f]{12}$")
_TEXT_ID_RE = re.compile(r"^(rule-)?[0-9a-f]{12}$")  # a result id, or a rule refusal

# What one click came to.
ST_DONE = "done"
ST_UNCHANGED = "unchanged"  # the click named the current tier
ST_REFUSED = "refused"  # nothing was changed; the reason is in `message`
ST_CONFIRM_TRASH = "confirm_trash"  # a real folder: ask first (R24a, R27b)
ST_FLAGGED = "flagged"  # an unconfirmed warn or incomplete: confirm or cancel (R24e)
ST_BLOCKED = "blocked"  # a scanner refused the skill (R24e)
ST_FAILED = "failed"
ST_BUSY = "busy"  # another change is running, or the page is stopping
ST_CONFIRM_REPLACE = "confirm_replace"  # a shadowed skill would take the name (R43c)


@dataclass(frozen=True)
class ChangeRequest:
    """One tier click: the row as the page shows it, and the tier asked for."""

    name: str
    shown_tier: str
    shown_folder: str
    tier: str
    topic: str | None = None
    hint: str | None = None
    trash_ok: bool = False  # the owner answered the trash prompt (R24a)
    result_id: str | None = None  # the stored result the owner confirmed (R24e)
    # A Skills tab row is one skill, not a name: its source folder says so, and
    # `shown_folder` is then the skill's own folder (R43). `replace_ok` is the owner's
    # yes to the question a shadowed skill asks first (R43c).
    source: str | None = None
    replace_ok: bool = False
    # What the owner said yes to: the state of the links the click replaces, as the
    # question showed it (`ChangeResult.replaces`); a changed state asks again.
    replaces: str | None = None


@dataclass
class ChangeResult:
    status: str
    message: str = ""
    notes: list[str] = field(default_factory=list)
    scan: dict[str, object] | None = None
    undo: dict[str, object] | None = None
    no_undo: str | None = None  # why there is no undo, shown instead (R24f)
    row: dict[str, object] | None = None
    removed: bool = False  # a leftover that is gone (R24g)
    replaces: str | None = None  # the links a `confirm_replace` question is about
    kept_links: list[str] = field(default_factory=list)  # R52: links added in sources
    steps: list[str] = field(default_factory=list)  # what the change reported (R24e)

    def as_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "message": self.message,
            "notes": self.notes,
            "scan": self.scan,
            "undo": self.undo,
            "no_undo": self.no_undo,
            "row": self.row,
            "removed": self.removed,
            "replaces": self.replaces,
            "kept_links": self.kept_links,
            "steps": self.steps,
        }


def _refused(message: str, status: str = ST_REFUSED) -> ChangeResult:
    return ChangeResult(status, message)


def _optional_text(body: Mapping[str, object], key: str, limit: int) -> str | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"'{key}' must be text of at most {limit} characters")
    return value


def parse_change_request(body: Mapping[str, object]) -> ChangeRequest | str:
    """A change request from a page's JSON body, or why it is not one."""
    name, tier = body.get("name"), body.get("tier")
    shown_tier, folder = body.get("shown_tier"), body.get("shown_folder")
    if not isinstance(name, str) or not safe_folder_name(name):
        return "'name' is not a skill name"
    if tier not in TIERS or shown_tier not in TIERS:
        return "'tier' and 'shown_tier' must be installed, shelved or library"
    if not isinstance(folder, str) or not folder or len(folder) > 4096:
        return "'shown_folder' must be the folder the row shows"
    try:
        topic = _optional_text(body, "topic", 64)
        hint = _optional_text(body, "hint", DASHBOARD_HINT_MAX)
        result_id_text = _optional_text(body, "result_id", 12)
        source = _optional_text(body, "source", 4096)
        replaces = _optional_text(body, "replaces", 64)
    except ValueError as err:
        return str(err)
    if source is not None and not source:
        return "'source' must be the source folder of the skill the row shows"
    if tier == TIER_SHELVED and (topic is None or not _TOPIC_RE.match(topic)):
        return "a click on shelved needs a topic: lowercase letters, digits, hyphens"
    if result_id_text is not None and not _RESULT_ID_RE.match(result_id_text):
        return "'result_id' is not a result id"
    return ChangeRequest(
        name,
        str(shown_tier),
        folder,
        str(tier),
        topic if tier == TIER_SHELVED else None,
        hint if tier == TIER_SHELVED else None,
        body.get("trash_ok") is True,
        result_id_text,
        source,
        body.get("replace_ok") is True,
        replaces,
    )


@contextmanager
def _click_is_yes() -> Iterator[None]:
    """The owner's click is the `--yes` the gate asks for (R46, D58): the context says
    so for the length of one change, then goes back."""
    before = run_context()
    set_run_context(
        RunContext(json_output=before.json_output, yes=True, argv=before.argv)
    )
    try:
        yield
    finally:
        set_run_context(before)


# Where a name is now


def _places_for(name: str) -> list[_Place]:
    """Every place `name` is found as a Review row sees it: install folders, the
    shelf, leftover folders (R24)."""
    state = load_shelf_state()
    if isinstance(state, CliError):
        state = ShelfState()
    shelf_names = {f"{SHELF_PREFIX}{t}" for t in state.topics()}
    places = _install_places(shelf_names) + _shelf_places(state) + _leftover_places()
    return [p for p in places if p.name == name]


def _main_place(places: Sequence[_Place]) -> _Place | None:
    """The place the row of these places shows: installed, then shelved, then
    leftover, and the shared-name rule (R3) within the group (see `_row_for`)."""
    for kind in (TIER_INSTALLED, TIER_SHELVED, TIER_LEFTOVER):
        group = [p for p in places if p.kind == kind]
        if group:
            return min(group, key=_place_priority)
    return None


def _row_is_stale(req: ChangeRequest, main: _Place | None) -> str | None:
    """R24a: why the row no longer matches the disk, else None."""
    if main is None:
        if req.shown_tier == TIER_LIBRARY:
            return None
        return f"'{req.name}' is no longer in an install folder or on a shelf"
    if main.kind == TIER_LEFTOVER:
        return f"'{req.name}' is a leftover row: it has no tier control"
    if main.kind != req.shown_tier or not _same_folder(main.resolved, req.shown_folder):
        return (
            f"'{req.name}' is now {main.kind} from {home_short(main.resolved)}, but "
            f"the row shows {req.shown_tier} from {home_short(Path(req.shown_folder))}"
        )
    return None


def _pick_target(name: str, shown_folder: str) -> Skill | str:
    """The skill a click on a row installs or shelves: the one the shared-name rule
    (R3) picks, refused when its folder is not the one the row shows (R24a)."""
    found = find_all_by_name(name)
    if not found:
        return f"'{name}' is in no source, rescued folder or library any more"
    picked = min(found, key=_skill_priority)
    expected = _expected_target(picked)
    if not _same_folder(expected, shown_folder):
        return (
            f"'{name}' now resolves to {home_short(expected)}, but the row shows "
            f"{home_short(Path(shown_folder))}"
        )
    return picked


def _previous_choice(main: _Place | None, state: ShelfState) -> dict[str, object]:
    """The tier a change leaves, in the form an undo asks for (R24f)."""
    if main is not None and main.kind == TIER_SHELVED:
        entry = state.entries.get(main.name)
        return {
            "tier": TIER_SHELVED,
            "topic": main.topic,
            "hint": entry.hint if entry else None,
        }
    if main is not None and main.kind == TIER_INSTALLED:
        return {"tier": TIER_INSTALLED}
    return {"tier": TIER_LIBRARY}


# Errors from the gate and the install and shelf functions


def _scan_details(skill: Skill) -> dict[str, object] | None:
    """The stored model-scan result of a library skill, for the page (R24e)."""
    clone = library_repo_name(skill)
    if clone is None:
        return None
    try:
        entry = load_lock().skills.get(lock_key(clone, skill.name))
    except (CopyError, LockFileError):
        return None
    record = entry.model_scan if entry else None
    if record is None:
        return None
    return {
        "scanner": "model",
        "verdict": record.verdict,
        "result_id": result_id(record),
        "text_id": result_id(record),
        "findings": [scanner_text(x) for x in _finding_lines(record.arms)],
        "notes": [scanner_text(x) for x in _note_lines(record.arms)],
        "scanned_at": record.time,
        "confirmed_at": record.confirmed_at,
    }


def _error_result(err: CliError, skill: Skill | None) -> ChangeResult:
    """What a CliError from the gate or a command function means on the page."""
    message = scanner_text(err.message)
    context = err.context or {}
    if err.kind in (KIND_SCAN_FLAGGED, KIND_CONFLICT) and "result_id" in context:
        scan = _scan_details(skill) if skill else None
        return ChangeResult(ST_FLAGGED, message, scan=scan)
    if err.kind == KIND_SCAN_BLOCKED:
        scan = _scan_details(skill) if skill else None
        if context.get("scanner") == "rule" or scan is None:
            lines = [scanner_text(x) for x in (err.hint or "").splitlines()]
            scan = {
                "scanner": context.get("scanner", "rule"),
                "text_id": context.get("text_id"),
                "findings": lines,
            }
        return ChangeResult(ST_BLOCKED, message, scan=scan)
    return ChangeResult(ST_FAILED, message, notes=_hint_lines(err))


def _hint_lines(err: CliError) -> list[str]:
    return [scanner_text(x) for x in (err.hint or "").splitlines() if x.strip()]


# Real folders (R24a, R27b)


def _trash_gate(req: ChangeRequest, real: Sequence[_Place]) -> ChangeResult | None:
    """Before a real folder in an install folder leaves it: the refusal, or the
    question the page asks first, or None when the owner has answered yes."""
    found = find_all_by_name(req.name)
    if found:
        where = home_short(min(found, key=_skill_priority).path)
        return _refused(
            f"'{req.name}' also resolves to {where}, not to the real folder"
        )
    skill = find_skill(real[0].resolved)
    if skill is None or skill.name != req.name:
        return _refused(
            f"the SKILL.md in {home_short(real[0].entry)} names the skill "
            f"'{skill.name if skill else '?'}', not '{req.name}': move it by hand"
        )
    if not trash_available():
        return _refused(
            "no 'trash-put' command found, so nothing was changed (install trash-cli)"
        )
    dest = get_paths().rescued / req.name
    if os.path.lexists(dest) and _tree_digest(dest) != _tree_digest(real[0].resolved):
        return _refused(
            f"{home_short(dest)} already holds a different copy; nothing was changed"
        )
    if not req.trash_ok:
        folders = ", ".join(home_short(p.entry) for p in real)
        return ChangeResult(
            ST_CONFIRM_TRASH,
            f"{folders} is a real folder: it goes to the trash, and a copy stays in "
            f"{home_short(dest)}",
        )
    return None


def rescue_real_folders(name: str, real: Sequence[_Place]) -> CliError | None:
    """R27b: copy a real folder to `rescued/<name>` (slice 10's `_rescue_copy`), where
    it counts as the owner's own skill, then send every real folder of that name in
    the install folders to the trash, one `uninstall` line each (R26a). The copy is in
    place before the first goes."""
    dest, err = _rescue_copy(name, real[0].resolved)
    if err or dest is None:
        return err
    for place in real:
        if not trash_path(place.entry):
            return CliError(
                KIND_OPERATION_FAILED,
                f"{home_short(place.entry)} could not go to the trash; the copy is "
                f"in {home_short(dest)}",
            )
        problem = _log_change("uninstall", name, place.root, place.entry)
        if problem:
            log.warning(problem)
    return None


# The three directions of a click


_REAL_FOLDER_NO_UNDO = (
    "a real folder went to the trash: it comes back only from the trash or from the "
    "copy kept in the rescued folder"
)


def _leave_places(
    req: ChangeRequest, places: Sequence[_Place], notes: list[str]
) -> ChangeResult | None:
    """Take `req.name` off the shelf and out of the install folders; the failure, or
    None when it is out. Real folders are rescued last (R27b), links first."""
    installed = [p for p in places if p.kind == TIER_INSTALLED]
    links = [p for p in installed if p.is_link]
    real = [p for p in installed if not p.is_link]
    if any(p.kind == TIER_SHELVED for p in places):
        change = unshelve_skill(req.name, release=False)
        if isinstance(change, CliError):
            return _error_result(change, None)
        notes.append(f"taken off the shelf '{change.topic}'")
        shelved = [p for p in places if p.kind == TIER_SHELVED]
        notes += [
            scanner_text(f"removed the shelf entry for {home_short(p.resolved)}")
            for p in shelved
        ]
    failed = _unlink_places(req.name, links) if links else None
    if failed:
        return failed
    notes += [
        scanner_text(
            f"removed the link {home_short(p.entry)} to {home_short(p.resolved)}"
        )
        for p in links
    ]
    if not real:
        return None
    problem = rescue_real_folders(req.name, real)
    if problem:
        return _error_result(problem, None)
    notes.append(f"copy kept in {home_short(get_paths().rescued / req.name)}")
    return None


def _to_library(
    req: ChangeRequest, places: Sequence[_Place], previous: dict[str, object]
) -> ChangeResult:
    """R24a: off installed or off the shelf. Links go; a real folder goes to the
    trash with a copy kept; one `uninstall` line per install folder it left, as the
    command line writes (R26a)."""
    real = [p for p in places if p.kind == TIER_INSTALLED and not p.is_link]
    early = _trash_gate(req, real) if real else None
    if early:
        return early
    leaving = [p.entry for p in places if p.kind in (TIER_INSTALLED, TIER_SHELVED)]
    kept = keep_own_skill(req.name, leaving)  # R52
    if isinstance(kept, CliError):
        return _error_result(kept, None)
    notes: list[str] = []
    failed = _leave_places(req, places, notes)
    if failed:
        return failed
    notes += release_vetted_copies(req.name)
    message = f"'{req.name}' is in the library"
    if kept:
        names = ", ".join(home_short(k.link) for k in kept)
        message += f". Added {names} so skillm keeps it"
        notes += [f"{k.text()}; an undo leaves that link" for k in kept]
    result = ChangeResult(ST_DONE, message, notes=notes)
    result.kept_links = [str(k.link) for k in kept]
    if real:
        result.no_undo = _REAL_FOLDER_NO_UNDO
    else:
        result.undo = {"name": req.name, "shown_tier": TIER_LIBRARY, **previous}
    return result


def _unlink_places(name: str, links: Sequence[_Place]) -> ChangeResult | None:
    """Remove the links of `name` from their install folders, each removal logged as
    the command line logs it: one `uninstall` line per folder (R9, R26a)."""
    results = uninstall_from_folders(name, [p.root for p in links])
    failed = [r for r in results if r.status == LINK_FAILED]
    if failed:
        return ChangeResult(ST_FAILED, failed[0].message)
    return None


def _gate_options(req: ChangeRequest, eu: bool) -> TargetOptions:
    """What the scan gate gets from a click: the confirmed result's id when the owner
    pressed confirm (the `--confirm=ID` of R10k, stored only if this run reuses that
    very record), and the endpoint the dashboard was started with (R10e)."""
    named = req.result_id
    return TargetOptions(confirm=named is not None, confirm_id=named, eu=eu)


def _to_installed(
    req: ChangeRequest, picked: Skill, previous: dict[str, object], eu: bool = False
) -> ChangeResult:
    """R24a: install into the global install folders, as `install --yes` does; a
    library skill goes through the scan gate first (R24e)."""
    scope = resolve_scope(project=False)
    if isinstance(scope, CliError):
        return _error_result(scope, picked)
    done = _install_one(req.name, picked, _gate_options(req, eu), scope, False)
    if done.error:
        return _error_result(done.error, picked)
    failure = done.failure or next(
        (
            CliError(KIND_CONFLICT, x.message)
            for x in done.links
            if x.status == LINK_NOT_A_LINK
        ),
        None,
    )
    if failure:
        return ChangeResult(ST_FAILED, scanner_text(failure.message), notes=done.notes)
    notes = [scanner_text(n) for n in done.notes]
    if done.unshelved_from:
        notes.append(f"taken off the shelf '{done.unshelved_from}'")
    return ChangeResult(
        ST_DONE,
        f"'{req.name}' is installed",
        notes=notes,
        undo={"name": req.name, "shown_tier": TIER_INSTALLED, **previous},
    )


def _to_shelved(
    req: ChangeRequest, picked: Skill, previous: dict[str, object], eu: bool = False
) -> ChangeResult:
    """R24a: put the skill on the topic the owner picked, as `shelve --yes` does."""
    request = ShelveRequest(
        picked.name,
        req.topic or "",
        from_repo=skill_repo_name(picked),
        hint=req.hint,
        confirm=req.result_id is not None,
        confirm_id=req.result_id,
        eu=eu,
    )
    change = shelve_skill(request)
    if isinstance(change, CliError):
        return _error_result(change, picked)
    notes = [scanner_text(n) for n in change.notes]
    notes += [
        f"{home_short(f.path)}: {f.length} of {SHELF_DESCRIPTION_LIMIT} characters"
        for f in change.shelves
        if f.status == "written"
    ]
    return ChangeResult(
        ST_DONE,
        change.text(False).splitlines()[0],
        notes=notes,
        undo={"name": req.name, "shown_tier": TIER_SHELVED, **previous},
    )


# Notes, the listing figure, a SKILL.md, a leftover


def save_note(name: str, text: str) -> ChangeResult:
    """R24a: a note is saved at once in `notes.json` (format of `read_notes`); an empty
    text removes it. A notes file that cannot be read is never overwritten."""
    if not safe_folder_name(name):
        return _refused("'name' is not a skill name")
    if len(text) > DASHBOARD_NOTE_MAX:
        return _refused(f"a note is at most {DASHBOARD_NOTE_MAX} characters")
    notes, problem = read_notes()
    if problem:
        return ChangeResult(ST_FAILED, f"{problem}; the note was not saved")
    stripped = text.strip()
    if stripped:
        notes[name] = stripped
    else:
        notes.pop(name, None)
    path = get_paths().notes
    document = {"version": NOTES_VERSION, "notes": dict(sorted(notes.items()))}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(
            path, json.dumps(document, indent=2, ensure_ascii=False) + "\n", 0o600
        )
    except OSError as err:
        return ChangeResult(ST_FAILED, f"the note was not saved: {err.strerror or err}")
    return ChangeResult(ST_DONE, "note saved" if stripped else "note removed")


def shelf_topics() -> list[dict[str, object]]:
    """Each topic shelf with its description length out of the limit (R24h)."""
    state = load_shelf_state()
    if isinstance(state, CliError):
        return []
    found: list[dict[str, object]] = []
    for topic in state.topics():
        live = live_entries(state, topic)
        lead = state.lead(topic)
        lengths = {
            form: len(shelf_description(form, lead, live)) if live else 0
            for form in (SHELF_FORM_SHARED, SHELF_FORM_CLAUDE)
        }
        found.append(
            {
                "topic": topic,
                "skills": len(live),
                "names": sorted(e.name for e in live),
                "limit": SHELF_DESCRIPTION_LIMIT,
                "lengths": lengths,
            }
        )
    return found


def skill_text(name: str, folder: str) -> tuple[str | None, str]:
    """The `SKILL.md` of one of the skill's folders, as text (R24e): only a folder the
    name leads to now, never an arbitrary path, read by walking down from the root
    without following a link (slice 5's folder descriptors). A vetted copy that does
    not exist (a blocked or flagged skill is not vetted) shows the clone's file."""
    allowed: dict[str, str | None] = {
        os.path.realpath(p.resolved): None for p in _places_for(name)
    }
    for found in find_all_by_name(name):
        allowed[os.path.realpath(found.path)] = None
        allowed[os.path.realpath(_expected_target(found))] = os.path.realpath(
            found.path
        )
    real = os.path.realpath(folder)
    if real not in allowed:
        return None, "that folder is not one of the skill's folders"
    text, problem = _read_skill_md_below(real)
    fallback = allowed[real]
    if text is None and fallback is not None:
        return _read_skill_md_below(fallback)
    return text, problem


def remove_leftover(name: str, folder: str) -> ChangeResult:
    """R24g: send a leftover's link or folder to the trash and log it (R26a)."""
    if not trash_available():
        return _refused("no 'trash-put' command found, so nothing was changed")
    for left in find_leftovers():
        if left.name != name or not _same_folder(left.folder, folder):
            continue
        target = _link_text(left.entry) if left.is_link else str(left.resolved)
        if not trash_path(left.entry):
            return ChangeResult(
                ST_FAILED, f"{home_short(left.entry)} could not go to the trash"
            )
        problem = _log_change(ACT_LEFTOVER, name, left.folder, target)
        result = ChangeResult(
            ST_DONE,
            f"{home_short(left.entry)} went to the trash",
            notes=[problem] if problem else [],
            removed=True,
        )
        result.no_undo = "a removed leftover comes back only from the trash"
        return result
    return _refused(f"'{name}' is no longer a leftover in {home_short(Path(folder))}")
