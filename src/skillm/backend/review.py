import errno
import json
import os
import stat
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from datetime import timezone
from pathlib import Path

from skillm.backend.discovery import find_skill
from skillm.backend.frontmatter import Skill
from skillm.backend.fsutil import _no_duplicate_keys
from skillm.backend.links import _is_link
from skillm.backend.paths import IGNORED_DIRS
from skillm.backend.paths import Paths
from skillm.backend.paths import get_paths
from skillm.backend.paths import home_short
from skillm.backend.paths import read_action_log
from skillm.backend.shelf_state import ShelfState
from skillm.backend.shelf_state import _single_line
from skillm.backend.shelf_state import load_shelf_state
from skillm.backend.usage.progress import Progress
from skillm.backend.usage.readers import SHELF_PREFIX
from skillm.backend.usage.readers import SkillUsage
from skillm.backend.usage.readers import UsageData
from skillm.backend.usage.readers import UsageStats
from skillm.backend.usage.readers import _aware
from skillm.backend.usage.readers import _parse_time
from skillm.backend.usage.readers import usage_collect
from skillm.backend.usage.readers import usage_counts
from skillm.backend.usage.readers import usage_state
from skillm.backend.usage.readers import usage_tokens
from skillm.core.errors import CliError

# --- Review data ---
# The rows and the header of the dashboard's Review tab (R23a, R24, R25b, R26) and the
# leftovers rule (R22a), as functions that take no argparse namespace: `dashboard
# --json` calls them now, the page server (slice 11) and `doctor` (slice 8) later.
# Every value from a skill, a log or another tool's record stays a plain string; the
# page escapes it (R24d), nothing here builds markup. Nothing here writes.

RECORD_MAX_BYTES = (
    1024 * 1024
)  # an installer record or the notes file over this is skipped
EVIDENCE_MAX_CHARS = 200
INSTALLER_SKILLM = "skillm"
INSTALLER_WRANGLER = "wrangler"
INSTALLER_SKILLS_CLI = "skills-cli"
INSTALLER_UNKNOWN = "unknown"
# Actions in the action log that count as `skillm` having put a skill in place (R26).
LOGGED_INSTALL_ACTIONS = frozenset({"install", "shelve"})
NOTES_VERSION = 1  # notes.json: {"version": 1, "notes": {"<skill name>": "<text>"}}
TIER_INSTALLED = "installed"
TIER_SHELVED = "shelved"
TIER_LIBRARY = "library"
TIER_LEFTOVER = (
    "leftover"  # a row found only in a harness folder skillm no longer writes
)
SUGGESTIONS = {
    "active": TIER_INSTALLED,
    "dormant": TIER_SHELVED,
    "unused": TIER_LIBRARY,
}


def _skip_jsonc_comment(text: str, i: int) -> int:
    """The index after a `//` or `/* */` comment that starts at `i`, else `i`."""
    if text.startswith("//", i):
        end = text.find("\n", i)
        return len(text) if end == -1 else end
    if text.startswith("/*", i):
        end = text.find("*/", i + 2)
        return len(text) if end == -1 else end + 2
    return i


def _drop_trailing_comma(out: list[str]) -> None:
    """Remove a comma that is the last thing in `out` before closing whitespace."""
    j = len(out) - 1
    while j >= 0 and out[j].isspace():
        j -= 1
    if j >= 0 and out[j] == ",":
        del out[j]


def strip_jsonc(text: str) -> str:
    """JSON text with `//` and `/* */` comments and trailing commas removed."""
    out: list[str] = []
    i = 0
    in_string = False
    while i < len(text):
        ch = text[i]
        if in_string:
            width = 2 if ch == "\\" else 1
            out.append(text[i : i + width])
            in_string = ch != '"'
            i += width
            continue
        skipped = _skip_jsonc_comment(text, i)
        if skipped != i:
            out.append(" ")
            i = skipped
            continue
        if ch in "}]":
            _drop_trailing_comma(out)
        in_string = ch == '"'
        out.append(ch)
        i += 1
    return "".join(out)


def read_untrusted_json(
    path: Path, *, jsonc: bool = False, no_duplicate_keys: bool = False
) -> tuple[object, str | None]:
    """(data, problem) of a JSON or JSONC file another tool wrote.

    A missing file is `(None, None)`. A file that is not a regular file, is over
    RECORD_MAX_BYTES, cannot be read or is not JSON is `(None, <why>)`, so a caller
    reports it and goes on. With `no_duplicate_keys` an object that repeats a key is
    not valid either, so no entry is read as another one.
    """
    where = home_short(path)
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None, None
    except OSError as err:
        return None, f"{where} cannot be read ({err.strerror})"
    if not stat.S_ISREG(info.st_mode):
        return None, f"{where} is not a regular file"
    if info.st_size > RECORD_MAX_BYTES:
        return None, f"{where} is over {RECORD_MAX_BYTES} bytes, skipped"
    try:
        with open(path, "rb") as handle:
            raw = handle.read(RECORD_MAX_BYTES + 1)
    except OSError as err:
        return None, f"{where} cannot be read ({err.strerror})"
    if len(raw) > RECORD_MAX_BYTES:
        return None, f"{where} is over {RECORD_MAX_BYTES} bytes, skipped"
    text = raw.decode("utf-8", errors="replace").lstrip("\ufeff")
    hook = _no_duplicate_keys if no_duplicate_keys else None
    try:
        return json.loads(
            strip_jsonc(text) if jsonc else text, object_pairs_hook=hook
        ), None
    except (ValueError, RecursionError):
        return None, f"{where} is not valid JSON"


# Installer and install date (R26)


@dataclass(frozen=True)
class Installer:
    name: str
    evidence: str | None = None  # why we say so, for installers other than skillm


@dataclass
class LogIndex:
    """What the action log says about each skill name (R26, R26a, D86)."""

    first_install: dict[str, datetime] = field(default_factory=dict)
    put_by_skillm: set[str] = field(default_factory=set)


def index_action_log() -> tuple[LogIndex, list[str]]:
    """The first `install` time per skill and the names `skillm` put in place."""
    index = LogIndex()
    try:
        records = read_action_log()
    except OSError as err:
        return index, [f"the action log cannot be read ({err.strerror})"]
    for record in records:
        name, action = record.get("skill"), record.get("action")
        if not isinstance(name, str) or not isinstance(action, str):
            continue
        if action not in LOGGED_INSTALL_ACTIONS:
            continue
        index.put_by_skillm.add(name)
        when = _parse_time(record.get("time"))
        known = index.first_install.get(name)
        if action == "install" and when and (known is None or when < known):
            index.first_install[name] = when
    return index, []


def _record_entries(data: object) -> dict[str, dict]:
    """The skills an installer record names, with each one's entry object.

    `~/.agents/.skill-lock.json` keys `skills` by skill name (checked 2026-12-05); the
    wrangler record has no `skills` member and so names none (R26). A list of names or
    of objects holding `name` is also read, in case a tool writes one.
    """
    skills = data.get("skills") if isinstance(data, dict) else None
    found: dict[str, dict] = {}
    if isinstance(skills, dict):
        for name, entry in skills.items():
            found[str(name)] = entry if isinstance(entry, dict) else {}
    elif isinstance(skills, list):
        for item in skills:
            if isinstance(item, str):
                found[item] = {}
            elif isinstance(item, dict) and isinstance(item.get("name"), str):
                found[item["name"]] = item
    return found


def _evidence(path: Path, entry: dict) -> str:
    """One short line: the record's file and the entry's source and date, if any."""
    parts = [home_short(path)]
    for key in ("source", "sourceUrl", "installedAt"):
        value = entry.get(key)
        if isinstance(value, str) and value:
            parts.append(f"{key} {_single_line(value)[:EVIDENCE_MAX_CHARS]}")
    return ", ".join(parts)


def load_other_installers(paths: Paths) -> tuple[dict[str, Installer], list[str]]:
    """The skills other installers' records name, in the order of R26: the wrangler
    record, then the `skills` tool's lock file; the first record that names a skill
    wins. Each record is read as untrusted JSON with a size cap."""
    sources = (
        (
            INSTALLER_WRANGLER,
            paths.home / ".config" / ".wrangler" / "agents-skills-install.jsonc",
            True,
        ),
        (INSTALLER_SKILLS_CLI, paths.agents / ".skill-lock.json", False),
    )
    found: dict[str, Installer] = {}
    problems: list[str] = []
    for installer, path, jsonc in sources:
        data, problem = read_untrusted_json(path, jsonc=jsonc)
        if problem:
            problems.append(problem)
        for name, entry in _record_entries(data).items():
            found.setdefault(name, Installer(installer, _evidence(path, entry)))
    return found, problems


# Leftovers (R22a)


@dataclass(frozen=True)
class Leftover:
    """A skill in a harness folder `skillm` no longer writes."""

    name: str  # the entry's name in the harness folder
    harness: str
    folder: Path  # the harness folder
    entry: Path  # the link or folder in it
    resolved: Path
    is_link: bool
    skill: Skill

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "harness": self.harness,
            "folder": str(self.folder),
            "entry": str(self.entry),
            "resolves_to": str(self.resolved),
            "real_folder": not self.is_link,
            "description": self.skill.description,
        }


def _resolve_entry(entry: Path) -> Path | None:
    """Where a folder entry points, or None when its links loop on themselves: Python
    3.12 raises on such a link and 3.14 does not, so the scans skip it either way."""
    try:
        resolved = entry.resolve()
        os.stat(resolved)
    except RuntimeError:
        return None
    except OSError as err:
        return None if err.errno == errno.ELOOP else resolved
    return resolved


def _leftover_roots() -> list[tuple[str, Path]]:
    """(harness, folder) pairs `skillm` no longer writes: only the Codex home's
    `skills` (R5a); other harness folders are written on request with `--agent`."""
    return [("codex", get_paths().codex_home / "skills")]


def _is_install_folder(folder: Path) -> bool:
    paths = get_paths()
    real = folder.resolve()
    return any(real == f.resolve() for f in (paths.claude_skills, paths.shared_skills))


def find_leftovers() -> list[Leftover]:
    """Skills in harness folders `skillm` no longer writes (R22a), by harness and name.

    Hidden entries (Codex's `.system`) are not skills of the owner's; a harness folder
    that is the same folder as an install folder holds no leftover; an entry that is
    no folder with a readable `SKILL.md` is skipped.
    """
    found: list[Leftover] = []
    for harness, folder in _leftover_roots():
        if not folder.is_dir() or _is_install_folder(folder):
            continue
        try:
            entries = sorted(folder.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith(".") or entry.name in IGNORED_DIRS:
                continue
            resolved = _resolve_entry(entry)
            if resolved is None:
                continue
            skill = find_skill(resolved) if resolved.is_dir() else None
            if skill is not None:
                link = _is_link(entry)
                found.append(
                    Leftover(entry.name, harness, folder, entry, resolved, link, skill)
                )
    return found


# Review rows (R24)


@dataclass(frozen=True)
class _Place:
    """Where one skill name was found: an install folder, the shelf, a leftover folder."""

    kind: str  # a TIER_ value
    name: str
    entry: Path  # the link or folder
    root: Path  # the folder that holds it
    resolved: Path
    is_link: bool
    skill: Skill | None  # None: a broken link, or a folder with no readable SKILL.md
    topic: str | None = None  # the shelf's topic


@dataclass
class ReviewRow:
    """One row of the Review tab (R24); `as_dict` is its JSON form."""

    name: str
    tier: str
    shelf: str | None
    origin: str
    description: str | None
    folder: str
    real_folder: bool
    broken: bool
    shared_with: list[str]
    conflict: str | None
    suggestion: str | None
    claude_sessions: int
    codex_sessions: int
    last_used: datetime | None
    state: str
    tokens: int | None
    idle_tokens: int | None
    installer: str
    installer_evidence: str | None
    installed_at: datetime | None
    install_folders: list[str]
    leftover_folders: list[str]
    note: str | None

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "tier": self.tier,
            "shelf": self.shelf,
            "leftover": self.tier == TIER_LEFTOVER,
            "origin": self.origin,
            "description": self.description,
            "folder": self.folder,
            "real_folder": self.real_folder,
            "broken": self.broken,
            "shared_with": self.shared_with,
            "conflict": self.conflict,
            "suggestion": self.suggestion,
            "uses": {
                "claude": self.claude_sessions,
                "codex": self.codex_sessions,
                "total": self.claude_sessions + self.codex_sessions,
            },
            "last_used": _iso(self.last_used),
            "state": self.state,
            "tokens": self.tokens,
            "idle_tokens": self.idle_tokens,
            "installer": {"name": self.installer, "evidence": self.installer_evidence},
            "installed_at": _iso(self.installed_at),
            "install_folders": self.install_folders,
            "leftover_folders": self.leftover_folders,
            "note": self.note,
        }


def _iso(when: datetime | None) -> str | None:
    return _aware(when).isoformat(timespec="seconds") if when else None


def _origin_of(path: Path) -> str:
    """`third-party` for a skill in the library or a vetted copy, else `own`."""
    paths = get_paths()
    real = path.resolve()
    for root in (paths.library, paths.vetted):
        if real.is_relative_to(root.resolve()):
            return "third-party"
    return "own"


def _skip_entry(name: str, shelf_names: set[str]) -> bool:
    return name.startswith(".") or name in IGNORED_DIRS or name in shelf_names


def _install_places(shelf_names: set[str]) -> list[_Place]:
    """Every skill entry in the global install folders (R24); a generated topic shelf
    is no skill row, and a broken link is a row with no skill."""
    paths = get_paths()
    found: list[_Place] = []
    roots = dict.fromkeys((paths.claude_skills, paths.shared_skills))
    for root in roots:
        try:
            entries = sorted(root.iterdir()) if root.is_dir() else []
        except OSError:
            continue
        for entry in entries:
            link = _is_link(entry)
            if _skip_entry(entry.name, shelf_names) or (
                entry.name.startswith(SHELF_PREFIX) and not link
            ):
                continue
            resolved = _resolve_entry(entry)
            if resolved is None:
                continue
            if resolved.is_dir():
                skill = find_skill(resolved)
                if skill is None:
                    continue
            elif link:
                skill = None
            else:
                continue
            found.append(
                _Place(TIER_INSTALLED, entry.name, entry, root, resolved, link, skill)
            )
    return found


def _shelf_places(state: ShelfState) -> list[_Place]:
    paths = get_paths()
    found: list[_Place] = []
    for name, shelved in sorted(state.entries.items()):
        folder = Path(shelved.folder)
        skill = find_skill(folder.resolve()) if folder.is_dir() else None
        entry = paths.shelf_links / name
        found.append(
            _Place(
                TIER_SHELVED,
                name,
                entry,
                paths.shelf_links,
                folder.resolve(),
                _is_link(entry),
                skill,
                shelved.topic,
            )
        )
    return found


def _leftover_places() -> list[_Place]:
    return [
        _Place(
            TIER_LEFTOVER,
            left.name,
            left.entry,
            left.folder,
            left.resolved,
            left.is_link,
            left.skill,
        )
        for left in find_leftovers()
    ]


def _skill_size(place: _Place) -> int:
    try:
        return (place.resolved / "SKILL.md").stat().st_size
    except OSError:
        return 0


def _place_priority(place: _Place) -> tuple[int, int, int]:
    """The shared-name rule (R3) for the folders one row's name resolves to: a place
    with a skill first, an own skill before a third-party one, then the larger
    `SKILL.md`."""
    rank = 0 if place.skill else 1
    third = 1 if _origin_of(place.resolved) == "third-party" else 0
    return (rank, third, -_skill_size(place))


def _place_time(place: _Place) -> datetime | None:
    """The date of a link or folder (the install-date fallback, D86)."""
    for path in (place.entry, place.resolved):
        try:
            return datetime.fromtimestamp(os.lstat(path).st_mtime, tz=timezone.utc)
        except OSError:
            continue
    return None


def read_notes() -> tuple[dict[str, str], str | None]:
    """The owner's notes by skill name from `notes.json` in the skillm folder; reading
    only (slice 11 writes the file). Entries that are not text are dropped."""
    data, problem = read_untrusted_json(get_paths().notes)
    if problem:
        return {}, problem
    if data is None:
        return {}, None
    notes = data.get("notes") if isinstance(data, dict) else None
    version = data.get("version", NOTES_VERSION) if isinstance(data, dict) else None
    if not isinstance(notes, dict) or version != NOTES_VERSION:
        return (
            {},
            f"{home_short(get_paths().notes)} has no notes of version {NOTES_VERSION}",
        )
    return {str(k): v for k, v in notes.items() if isinstance(v, str)}, None


@dataclass
class _RowContext:
    counts: dict[str, SkillUsage]
    log: LogIndex
    others: dict[str, Installer]
    notes: dict[str, str]
    now: datetime


def _installer_of(name: str, ctx: _RowContext) -> Installer:
    """R26 order: the `skillm` action log, then the other installers' records."""
    if name in ctx.log.put_by_skillm:
        return Installer(INSTALLER_SKILLM)
    return ctx.others.get(name, Installer(INSTALLER_UNKNOWN))


def _tier_tokens(place: _Place) -> tuple[int | None, int | None]:
    if place.skill is None:
        return 0, None
    tier = TIER_LIBRARY if place.kind == TIER_LEFTOVER else place.kind
    return usage_tokens(place.skill, tier)


def _row_for(name: str, group: list[_Place], ctx: _RowContext) -> ReviewRow:
    installed = [p for p in group if p.kind == TIER_INSTALLED]
    shelved = [p for p in group if p.kind == TIER_SHELVED]
    leftovers = [p for p in group if p.kind == TIER_LEFTOVER]
    current = installed or shelved or leftovers
    current.sort(key=_place_priority)
    main = current[0]
    tier = main.kind
    conflict = None
    if installed and shelved:
        conflict = f"installed and on the shelf '{shelved[0].topic}'"
    usage = ctx.counts[name]
    first = ctx.log.first_install.get(name)
    times = [t for t in (_place_time(p) for p in current) if t]
    installed_at = first or (min(times) if times else None)
    state = usage_state(usage.last_used, installed_at, ctx.now)
    suggestion = SUGGESTIONS.get(state)
    tokens, idle = _tier_tokens(main)
    installer = _installer_of(name, ctx)
    other_folders = sorted({str(p.resolved) for p in group} - {str(main.resolved)})
    return ReviewRow(
        name=name,
        tier=tier,
        shelf=shelved[0].topic if shelved else None,
        origin=_origin_of(main.resolved),
        description=main.skill.description if main.skill else None,
        folder=str(main.resolved),
        real_folder=not main.is_link,
        broken=main.skill is None,
        shared_with=other_folders,
        conflict=conflict,
        suggestion=None if tier == TIER_LEFTOVER or suggestion == tier else suggestion,
        claude_sessions=usage.claude,
        codex_sessions=usage.codex,
        last_used=usage.last_used,
        state=state,
        tokens=tokens,
        idle_tokens=idle,
        installer=installer.name,
        installer_evidence=installer.evidence,
        installed_at=installed_at,
        install_folders=[str(p.root) for p in installed],
        leftover_folders=[str(p.root) for p in leftovers],
        note=ctx.notes.get(name),
    )


def _usage_aliases(places: dict[str, list[_Place]]) -> dict[str, str]:
    """Aliases for the usage counts: a log may name a skill by its resolved folder's
    name (a read of `<folder>/SKILL.md`) when that differs from its row name. An alias
    that is a row name, or that two rows share, is dropped."""
    aliases: dict[str, str] = {}
    clashes: set[str] = set()
    for name, group in places.items():
        folder_name = min(group, key=_place_priority).resolved.name
        if folder_name == name or folder_name in places:
            continue
        if aliases.setdefault(folder_name, name) != name:
            clashes.add(folder_name)
    return {k: v for k, v in aliases.items() if k not in clashes}


def build_review_rows(
    usage: UsageData, now: datetime | None = None
) -> tuple[list[ReviewRow], list[str]]:
    """The Review tab's rows by skill name, and the problems met reading (R24).

    One row per name found in a global install folder, on a shelf, or in a leftover
    folder (R22a); a topic shelf is no row. A name in several places takes the tier
    installed, then shelved, then leftover, and the folder the shared-name rule (R3)
    picks; the other folders it resolves to are in `shared_with`.
    """
    warnings: list[str] = []
    state = load_shelf_state()
    if isinstance(state, CliError):
        warnings.append(state.message)
        state = ShelfState()
    shelf_names = {f"{SHELF_PREFIX}{t}" for t in state.topics()}
    places: dict[str, list[_Place]] = {}
    for place in (
        _install_places(shelf_names) + _shelf_places(state) + _leftover_places()
    ):
        places.setdefault(place.name, []).append(place)
    log, log_problems = index_action_log()
    others, other_problems = load_other_installers(get_paths())
    notes, notes_problem = read_notes()
    warnings += (
        log_problems + other_problems + ([notes_problem] if notes_problem else [])
    )
    counts = usage_counts(usage.uses, places, _usage_aliases(places))
    ctx = _RowContext(counts, log, others, notes, now or datetime.now(timezone.utc))
    return [_row_for(name, places[name], ctx) for name in sorted(places)], warnings


def usage_header(stats: UsageStats) -> dict[str, object]:
    """The page header's figures (R25b): what was read, in sessions, and what not."""
    return {
        "claude_transcripts": stats.claude_read,
        "claude_sessions": len(stats.claude_session_ids),
        "codex_sessions": stats.codex_read,
        "codex_compressed": stats.codex_compressed,
        "skipped_unreadable": stats.skipped,
        "bad_lines": stats.bad_lines,
        "catalog_sweeps": stats.catalog_sweeps,
        "antigravity_counted": False,
        "text": stats.header(),
    }


def dashboard_document(
    now: datetime | None = None,
    usage: UsageData | None = None,
    use_cache: bool = True,
    progress: Progress | None = None,
) -> dict[str, object]:
    """What `dashboard --json` prints (R23a): the header, the rows and the problems."""
    now = now or datetime.now(timezone.utc)
    problems: list[str] = []
    if usage is None:
        try:
            usage = usage_collect(use_cache=use_cache, progress=progress)
        except OSError as err:
            usage = UsageData()
            problems.append(f"the session logs cannot be listed ({err.strerror})")
    rows, warnings = build_review_rows(usage, now)
    return {
        "generated_at": _iso(now),
        "usage": usage_header(usage.stats),
        "rows": [row.as_dict() for row in rows],
        "warnings": problems + warnings,
    }
