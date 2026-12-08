import os
import threading
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timezone
from pathlib import Path

from skillm.backend.discovery import _skill_priority
from skillm.backend.discovery import find_all_by_name
from skillm.backend.frontmatter import Skill
from skillm.backend.listings import ListingRead
from skillm.backend.listings import listing_document
from skillm.backend.listings import read_listings
from skillm.backend.paths import get_paths
from skillm.backend.reports import _lock_entry
from skillm.backend.reports import _report_context
from skillm.backend.reports import _tier_of
from skillm.backend.review import SUGGESTIONS
from skillm.backend.review import TIER_INSTALLED
from skillm.backend.review import TIER_LIBRARY
from skillm.backend.review import TIER_SHELVED
from skillm.backend.review import _Place
from skillm.backend.review import build_review_rows
from skillm.backend.review import dashboard_document
from skillm.backend.scan.gate import ChangeSteps
from skillm.backend.scan.gate import _CHANGE_STEPS
from skillm.backend.scan.rule import EU_BASE_URL
from skillm.backend.scan.rule import GLOBAL_BASE_URL
from skillm.backend.shelf_state import ShelfState
from skillm.backend.shelf_state import _single_line
from skillm.backend.shelf_state import load_shelf_state
from skillm.backend.shelves import _expected_target
from skillm.backend.trash import trash_available
from skillm.backend.usage.progress import Progress
from skillm.backend.usage.readers import UsageData
from skillm.backend.usage.readers import usage_collect
from skillm.dashboard.changes import ChangeRequest
from skillm.dashboard.changes import ChangeResult
from skillm.dashboard.changes import ST_BUSY
from skillm.dashboard.changes import ST_DONE
from skillm.dashboard.changes import ST_FAILED
from skillm.dashboard.changes import ST_REFUSED
from skillm.dashboard.changes import ST_UNCHANGED
from skillm.dashboard.changes import _REAL_FOLDER_NO_UNDO
from skillm.dashboard.changes import _click_is_yes
from skillm.dashboard.changes import _error_result
from skillm.dashboard.changes import _main_place
from skillm.dashboard.changes import _pick_target
from skillm.dashboard.changes import _places_for
from skillm.dashboard.changes import _previous_choice
from skillm.dashboard.changes import _refused
from skillm.dashboard.changes import _row_is_stale
from skillm.dashboard.changes import _to_installed
from skillm.dashboard.changes import _to_library
from skillm.dashboard.changes import _to_shelved
from skillm.dashboard.changes import _trash_gate
from skillm.dashboard.changes import remove_leftover
from skillm.dashboard.changes import rescue_real_folders
from skillm.dashboard.changes import save_note
from skillm.dashboard.changes import shelf_topics
from skillm.dashboard.skills_tab import ReinstallRequest
from skillm.dashboard.skills_tab import _page_row
from skillm.dashboard.skills_tab import _shadowed_gate
from skillm.dashboard.skills_tab import _skill_choice
from skillm.dashboard.skills_tab import _skill_is_current
from skillm.dashboard.skills_tab import _skill_of_row
from skillm.dashboard.skills_tab import _skill_row_now
from skillm.dashboard.skills_tab import health_document
from skillm.dashboard.skills_tab import reinstall_vetted_copy
from skillm.dashboard.skills_tab import skills_page_data
from skillm.dashboard.skills_tab import uninstall_broken_link


def _library_row(prev: Mapping[str, object], folder: str) -> dict[str, object]:
    """The row of a skill the owner moved to the library: it is in no install folder
    or shelf any more, so no data of the Review tab holds it; the page keeps showing it
    (R24f), built from the row it had."""
    row = dict(prev)
    suggestion = SUGGESTIONS.get(str(prev["state"]))
    row.update(
        tier=TIER_LIBRARY,
        shelf=None,
        leftover=False,
        real_folder=False,
        broken=False,
        folder=folder,
        shared_with=[],
        conflict=None,
        suggestion=None if suggestion in (None, TIER_LIBRARY) else suggestion,
        tokens=None,
        idle_tokens=prev.get("idle_tokens") or prev.get("tokens"),
        install_folders=[],
        leftover_folders=prev.get("leftover_folders") or [],
    )
    return row


PROGRESS_REVIEW = "review"  # the tabs whose build reports progress (R45)
PROGRESS_SKILLS = "skills"
PROGRESS_HEALTH = "health"
PROGRESS_CHANGE = "change"  # the step of the running change (R24e)
PROGRESS_TASKS = (PROGRESS_REVIEW, PROGRESS_SKILLS, PROGRESS_HEALTH, PROGRESS_CHANGE)


class _UsageFlight:
    """One read of the session logs that requests share while it runs."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.usage: UsageData | None = None
        self.error: Exception | None = None


class DashboardApp:
    """The page's state and every action it can make; no HTTP in here (R23, R45).

    `load` reads everything fresh (R45) and remembers the usage and the rows, so a
    change can refresh one row without reading the session logs again. Changes run one
    at a time: a second one is refused while one runs (R23).
    """

    def __init__(
        self,
        eu: bool = False,
        use_cache: bool = True,
        progress_sink: Callable[[str | None], None] | None = None,
    ) -> None:
        self.eu = eu  # the page's model scans go to OpenRouter's EU endpoint (R10e)
        self.use_cache = use_cache  # False: every session file is read again (R45)
        # What each tab's build is doing, polled by the page (R45).
        self.progress = {task: Progress(progress_sink) for task in PROGRESS_TASKS}
        self._flight_lock = threading.Lock()
        self._flight: _UsageFlight | None = None
        self.change_lock = threading.Lock()
        self.stopping = False
        self._stop_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self.usage = UsageData()
        self.rows: dict[str, dict[str, object]] = {}
        self.last_shelf: dict[str, str] = {}
        self.listing_reads: dict[str, ListingRead] = {}

    def load(self) -> dict[str, object]:
        """What the page shows, read from the disk now (R45)."""
        now = datetime.now(timezone.utc)
        problems: list[str] = []
        try:
            usage = self._shared_usage()
        except OSError as err:
            usage = UsageData()
            problems.append(f"the session logs cannot be listed ({err.strerror})")
        document = dashboard_document(now, usage)
        rows = document["rows"]
        assert isinstance(rows, list)
        with self._cache_lock:
            for row in rows:
                _page_row(row)
                row["last_shelf"] = self.last_shelf.get(row["name"]) or row["shelf"]
            self.usage = usage
            self.rows = {row["name"]: row for row in rows}
        document["warnings"] = problems + list(document["warnings"])  # type: ignore[call-overload]
        document["topics"] = shelf_topics()
        reads = read_listings()
        with self._cache_lock:
            self.listing_reads = reads
        document["listing"] = listing_document(rows, reads)
        document["trash_available"] = trash_available()
        document["scan_endpoint"] = EU_BASE_URL if self.eu else GLOBAL_BASE_URL
        return document

    def _shared_usage(self) -> UsageData:
        """The session logs read now. Requests that come while a read is running wait
        for it instead of starting their own: a reload or a second tab during a long
        read would otherwise multiply the work (R45)."""
        with self._flight_lock:
            flight = self._flight
            leader = flight is None
            if flight is None:
                flight = self._flight = _UsageFlight()
        if not leader:
            flight.done.wait()
        else:
            progress = self.progress[PROGRESS_REVIEW]
            try:
                flight.usage = usage_collect(
                    use_cache=self.use_cache, progress=progress
                )
            except Exception as err:  # noqa: BLE001 - every waiter gets the same error
                flight.error = err
            finally:
                progress.finish()
                with self._flight_lock:
                    self._flight = None
                flight.done.set()
        if flight.usage is None:
            raise flight.error or OSError("the session logs could not be read")
        return flight.usage

    def progress_of(self, task: str) -> dict[str, object] | None:
        """What the build of one tab is doing now, or None for an unknown tab."""
        progress = self.progress.get(task)
        return progress.document() if progress else None

    def summary(self) -> dict[str, object]:
        """The listing lines and the shelves, recomputed after a change (R24c, R24h);
        the logged listings are the ones last read, only the split is made again."""
        with self._cache_lock:
            rows = list(self.rows.values())
            reads = dict(self.listing_reads)
        return {"listing": listing_document(rows, reads), "topics": shelf_topics()}

    def begin_stop(self, timeout: float | None = None) -> bool:
        """Done and Ctrl+C: wait for the change or write that is running, then refuse
        more (R23). True once stopped, also when it was before; False when `timeout`
        seconds passed with one still running."""
        with self._stop_lock:
            if self.stopping:
                return True
            if not self.change_lock.acquire(timeout=-1 if timeout is None else timeout):
                return False
            self.stopping = True
            return True

    def _exclusive(self, action: Callable[[], ChangeResult]) -> ChangeResult:
        if self.stopping or not self.change_lock.acquire(blocking=False):
            why = (
                "the page is stopping" if self.stopping else "another change is running"
            )
            return ChangeResult(ST_BUSY, f"{why}; nothing was changed")
        steps = ChangeSteps(self.progress[PROGRESS_CHANGE])
        marker = _CHANGE_STEPS.set(steps)
        try:
            with _click_is_yes():
                result = action()
        finally:
            _CHANGE_STEPS.reset(marker)
            steps.progress.finish()
            self.change_lock.release()
        result.steps = steps.texts
        if steps.reused and result.status == ST_DONE:
            result.message += "; stored scan reused, nothing sent"
        return result

    def _write(self, action: Callable[[], ChangeResult]) -> ChangeResult:
        """A note: a short write under the same lock as the tier changes, so Done waits
        for it and two tabs never share a temporary file. It waits for a running change
        instead of being refused; a stopping page refuses."""
        while not self.change_lock.acquire(timeout=0.1):
            if self.stopping:
                break
        else:
            try:
                return action()
            finally:
                self.change_lock.release()
        return ChangeResult(ST_BUSY, "the page is stopping; nothing was changed")

    def change(self, req: ChangeRequest) -> ChangeResult:
        """One tier click (R24a), or the confirm control (R24e) when `req` names the
        result the owner confirmed."""
        return self._exclusive(lambda: self._run_change(req))

    def leftover(self, name: str, folder: str) -> ChangeResult:
        """The `remove leftover` control (R24g)."""
        return self._exclusive(lambda: remove_leftover(name, folder))

    def skills(self) -> dict[str, object]:
        """What the Skills tab shows, read from the disk now (R43, R45)."""
        return skills_page_data(self.eu, self.progress[PROGRESS_SKILLS])

    def health(self) -> dict[str, object]:
        """What the Health tab shows, read from the disk now (R44, R45)."""
        progress = self.progress[PROGRESS_HEALTH]
        progress.update("Checking skills, links and copies")
        try:
            document = health_document()
        finally:
            progress.finish()
        document["scan_endpoint"] = EU_BASE_URL if self.eu else GLOBAL_BASE_URL
        return document

    def reinstall(self, request: ReinstallRequest) -> ChangeResult:
        """The reinstall control of the Skills and Health tabs (R44a)."""
        return self._exclusive(lambda: reinstall_vetted_copy(request, self.eu))

    def uninstall_link(self, name: str, folder: str) -> ChangeResult:
        """The uninstall control of a broken link on the Health tab (R44)."""
        return self._exclusive(lambda: uninstall_broken_link(name, folder))

    def note(self, name: str, text: str) -> ChangeResult:
        return self._write(lambda: save_note(name, text))

    def refresh_listing(self) -> dict[str, object]:
        """Read the newest session of each harness again (R24c)."""
        reads = read_listings()
        with self._cache_lock:
            self.listing_reads = reads
            rows = list(self.rows.values())
        return listing_document(rows, reads)

    def _run_change(self, req: ChangeRequest) -> ChangeResult:
        if req.source is not None:
            return self._run_skill_change(req)
        places = _places_for(req.name)
        main = _main_place(places)
        stale = _row_is_stale(req, main)
        if stale:
            return _refused(f"{stale}; reload the page")
        loaded = load_shelf_state()
        state = loaded if isinstance(loaded, ShelfState) else ShelfState()
        if req.tier == req.shown_tier and _is_current_choice(req, main, state):
            return ChangeResult(ST_UNCHANGED, f"'{req.name}' is already {req.tier}")
        previous = _previous_choice(main, state)
        if req.tier == TIER_LIBRARY:
            result = _to_library(req, places, previous)
        else:
            result = _to_target(req, places, previous, self.eu)
        return self._finish(req, main, result)

    def _run_skill_change(self, req: ChangeRequest) -> ChangeResult:
        """A click on a Skills tab row (R43): the row is one skill, so the click acts
        on that skill, also when the shared-name rule picks another one; a shadowed
        skill asks first (R43c). The rest is the Review tab's rules (R24a, R24e)."""
        picked = _skill_of_row(req)
        if isinstance(picked, str):
            return _refused(f"{picked}; reload the page")
        ctx = _report_context()
        clone, _entry = _lock_entry(ctx, picked)
        tier, shelf, _folders = _tier_of(picked, clone, ctx)
        if tier != req.shown_tier:
            return _refused(
                f"'{req.name}' is now {tier}, but the row shows {req.shown_tier}; "
                "reload the page"
            )
        if req.tier == tier and _skill_is_current(req, shelf, ctx.state):
            return ChangeResult(ST_UNCHANGED, f"'{req.name}' is already {req.tier}")
        places = _places_for(req.name)
        asked = _shadowed_gate(req, picked, places)
        if asked:
            return asked
        previous = _skill_choice(tier, shelf, ctx.state, req.name)
        if req.tier == TIER_LIBRARY:
            result = _to_library(req, places, previous)
        else:
            result = _to_target(req, places, previous, self.eu, picked)
        if result.status != ST_DONE:
            return result
        result.row = _skill_row_now(picked)
        if result.undo is not None:
            result.undo.update(source=req.source, shown_folder=str(picked.path))
        return result

    def _finish(
        self, req: ChangeRequest, main: _Place | None, result: ChangeResult
    ) -> ChangeResult:
        """After a change that was made: the fresh row, the undo that goes with it."""
        if result.status != ST_DONE:
            return result
        if main is not None and main.kind == TIER_SHELVED and main.topic:
            self.last_shelf[req.name] = main.topic
        row = self._row_now(req.name)
        result.row = row
        if result.undo is not None:
            if row is None:
                result.undo = None
            else:
                result.undo["shown_folder"] = row["folder"]
        return result

    def _row_now(self, name: str) -> dict[str, object] | None:
        rows, _ = build_review_rows(self.usage, datetime.now(timezone.utc))
        fresh = next((r for r in rows if r.name == name), None)
        with self._cache_lock:
            if fresh is not None:
                row = fresh.as_dict()
                _page_row(row)
                row["last_shelf"] = self.last_shelf.get(name) or row["shelf"]
            else:
                prev = self.rows.get(name)
                if prev is None:
                    return None
                folder = str(prev["folder"])
                if prev["real_folder"]:  # its copy in the rescued folder now stands in
                    folder = _library_folder(name, folder)
                row = _library_row(prev, folder)
            self.rows[name] = row
            return row


def _library_folder(name: str, fallback: str) -> str:
    """The folder a skill in the library resolves to now: what an install or a shelf
    click on its row checks against (R24a)."""
    found = find_all_by_name(name)
    if not found:
        return fallback
    return str(
        Path(os.path.realpath(_expected_target(min(found, key=_skill_priority))))
    )


def _is_current_choice(
    req: ChangeRequest, main: _Place | None, state: ShelfState
) -> bool:
    """A click on the tier the row has changes nothing (R24a); on `shelved` it is the
    same topic with no new hint."""
    if req.tier != TIER_SHELVED:
        return True
    entry = state.entries.get(req.name)
    same_hint = req.hint is None or (
        entry is not None and _single_line(req.hint) == (entry.hint or "")
    )
    return main is not None and main.topic == req.topic and same_hint


def _rescue_first(req: ChangeRequest, real: Sequence[_Place]) -> ChangeResult | None:
    """A real folder that is to be installed or shelved first goes to the trash with
    a copy kept (R24a, R27b): the question or refusal, the failure, or None."""
    early = _trash_gate(req, real)
    if early:
        return early
    problem = rescue_real_folders(req.name, real)
    return _error_result(problem, None) if problem else None


def _to_target(
    req: ChangeRequest,
    places: Sequence[_Place],
    previous: dict[str, object],
    eu: bool = False,
    chosen: Skill | None = None,
) -> ChangeResult:
    """A click on installed or shelved: a real folder first goes to the trash with a
    copy kept, then the skill is picked (a Skills tab row names its own, `chosen`) and
    the change made. A flagged result the owner confirmed travels into the gate by its
    id (R10k, R24e)."""
    real = [p for p in places if p.kind == TIER_INSTALLED and not p.is_link]
    folder = req.shown_folder
    if real:
        early = _rescue_first(req, real)
        if early:
            return early
        folder = str(get_paths().rescued / req.name)
    picked = chosen if chosen and not real else _pick_target(req.name, folder)
    if isinstance(picked, str):
        return ChangeResult(ST_FAILED if real else ST_REFUSED, picked)
    make = _to_installed if req.tier == TIER_INSTALLED else _to_shelved
    result = make(req, picked, previous, eu)
    if result.status == ST_DONE and (real or req.result_id):
        result.undo = None
        result.no_undo = (
            _REAL_FOLDER_NO_UNDO
            if real
            else "the confirmation stays stored; use the tier control to move it"
        )
    return result
