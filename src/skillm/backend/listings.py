import itertools
import json
import os
import re
import shutil
import sqlite3
import tempfile
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from dataclasses import replace
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from skillm.backend.paths import CHARS_PER_TOKEN
from skillm.backend.paths import get_paths
from skillm.backend.review import TIER_INSTALLED
from skillm.backend.review import read_untrusted_json
from skillm.backend.usage.readers import CC_SESSION_ID_KEY
from skillm.backend.usage.readers import CODEX_SESSION_GLOBS
from skillm.backend.usage.readers import CX_CONTENT_KEY
from skillm.backend.usage.readers import CX_PAYLOAD_KEY
from skillm.backend.usage.readers import CX_TEXT_KEY
from skillm.backend.usage.readers import EVENT_TIME_KEY
from skillm.backend.usage.readers import SHELF_PREFIX
from skillm.backend.usage.readers import _SessionFile
from skillm.backend.usage.readers import _codex_lines
from skillm.backend.usage.readers import _parse_time
from skillm.backend.usage.readers import _session_files

# --- Skill listings (R24c, R28) ---
# What each harness loads of the owner's skills, read from the listing text it logged
# in its newest session: Claude Code's skill_listing attachment, Codex's "Available
# skills" catalog, Antigravity's "Available skills:" list in its conversation database.
# Only the newest file that holds a listing is read, never the whole history, and
# nothing else is taken from these files.

LISTING_CHARS_PER_PERCENT = 30_000  # R24c: characters of listing per 1 % of the share
LISTING_DEFAULT_FRACTION = 0.01  # R24c: the share when the setting is unset
LISTING_SETTING = "skillListingBudgetFraction"
LISTING_NEAR_BUDGET = 0.9  # from this share of the budget the line warns (R24c)
LISTING_WALK_LIMIT = 40  # session files tried, newest first, before giving up
CC_LISTING_TYPE = "skill_listing"
CX_LISTING_HEADING = "### Available skills"
CX_LISTING_LINES = 30  # the catalog sits in the first lines of a session
AG_LISTING_MARKER = "Available skills:"
LISTING_HARNESSES = (
    ("claude", "Claude Code"),
    ("codex", "Codex"),
    ("antigravity", "Antigravity"),
)
_CC_ENTRY_RE = re.compile(r"^- (?P<name>\S+?):(?: |$)", re.MULTILINE)
_AG_ENTRY_RE = re.compile(r"^- (?P<name>\S+) \(", re.MULTILINE)


@dataclass(frozen=True)
class ListingEntry:
    """One skill's entry in a logged listing: its name and its size in characters."""

    name: str
    chars: int


@dataclass(frozen=True)
class LoggedListing:
    """A harness's listing as the newest session that holds one logged it."""

    entries: list[ListingEntry]
    other_chars: int  # text that is no entry: the heading, an introduction
    session: str
    when: datetime | None


@dataclass(frozen=True)
class ListingRead:
    """What reading one harness gave: its listing, or why there is none."""

    listing: LoggedListing | None
    message: str | None = None  # no session yet, no listing found, files skipped


def _split_entries(
    text: str, entry_re: re.Pattern[str]
) -> tuple[list[ListingEntry], int]:
    """The entries of `text` and the characters before the first one."""
    starts = list(entry_re.finditer(text))
    if not starts:
        return [], len(text)
    ends = [m.start() for m in starts[1:]] + [len(text)]
    entries = [
        ListingEntry(m.group("name"), end - m.start()) for m, end in zip(starts, ends)
    ]
    return entries, starts[0].start()


def _claude_listing_lines(path: Path) -> tuple[list[str], str, datetime | None]:
    """The newest initial listing of a transcript and the additions after it, with the
    session id and the time of the initial one."""
    parts: list[str] = []
    session, when = path.stem, None
    with open(path, encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            if CC_LISTING_TYPE not in raw:
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            attachment = obj.get("attachment") if isinstance(obj, dict) else None
            if not isinstance(attachment, dict):
                continue
            content = attachment.get("content")
            if attachment.get("type") != CC_LISTING_TYPE or not isinstance(
                content, str
            ):
                continue
            if attachment.get("isInitial") is True or not parts:
                parts, when = [], _parse_time(obj.get(EVENT_TIME_KEY))
                session = str(obj.get(CC_SESSION_ID_KEY) or path.stem)
            parts.append(content)
    return parts, session, when


# One parsed transcript per path, valid while its size and modification time stay: a
# live session's transcript can be large, and the page reads it on every load and
# refresh (R24c). Kept in memory for the server's life, never on disk.
_CLAUDE_LISTING_CACHE: dict[str, tuple[int, int, LoggedListing | None]] = {}


def read_claude_listing(path: Path) -> LoggedListing | None:
    """R24c: Claude Code's skill listing in one transcript, None when it holds none."""
    info = os.stat(path)
    key = str(path)
    cached = _CLAUDE_LISTING_CACHE.get(key)
    if cached is not None and cached[:2] == (info.st_size, info.st_mtime_ns):
        return cached[2]
    parts, session, when = _claude_listing_lines(path)
    listing = None
    if parts:
        entries: list[ListingEntry] = []
        other = 0
        for content in parts:
            found, before = _split_entries(content, _CC_ENTRY_RE)
            entries += found
            other += before
        listing = LoggedListing(entries, other, session, when)
    _CLAUDE_LISTING_CACHE[key] = (info.st_size, info.st_mtime_ns, listing)
    return listing


def _codex_catalog(obj: object) -> str | None:
    """The catalog of one session line: from its heading to the next `### `.

    Codex's skill instructions quote the heading in running text before the real
    catalog, so only a heading followed at once by an entry line counts."""
    payload = obj.get(CX_PAYLOAD_KEY, obj) if isinstance(obj, dict) else None
    content = payload.get(CX_CONTENT_KEY) if isinstance(payload, dict) else None
    for item in content if isinstance(content, list) else []:
        text = item.get(CX_TEXT_KEY) if isinstance(item, dict) else None
        if not isinstance(text, str):
            continue
        start = text.find(CX_LISTING_HEADING + "\n- ")
        if start >= 0:
            rest = text[start:]
            end = rest.find("\n### ", len(CX_LISTING_HEADING))
            return rest if end < 0 else rest[: end + 1]
    return None


def read_codex_listing(path: Path) -> LoggedListing | None:
    """R24c: Codex's catalog of available skills in the first lines of one session."""
    with closing(_codex_lines(path)) as lines:
        for raw in itertools.islice(lines, CX_LISTING_LINES):
            if CX_LISTING_HEADING not in raw:
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            catalog = _codex_catalog(obj)
            if catalog is None:
                continue
            entries, other = _split_entries(catalog, _CC_ENTRY_RE)
            when = (
                _parse_time(obj.get(EVENT_TIME_KEY)) if isinstance(obj, dict) else None
            )
            session = path.name.removesuffix(".zst").removesuffix(".jsonl")
            return LoggedListing(entries, other, session, when)
    return None


def _antigravity_list(data: bytes) -> str:
    """The list that follows `Available skills:` in one row: the lines that start with
    `- `, each cut at the first control character (the row is binary around its text)."""
    text = data.decode("utf-8", errors="replace")
    start = text.find(AG_LISTING_MARKER)
    if start < 0:
        return ""
    lines: list[str] = []
    for line in text[start + len(AG_LISTING_MARKER) :].split("\n"):
        cut = re.search(r"[\x00-\x08\x0b-\x1f]", line)
        line = line[: cut.start()] if cut else line
        if line.startswith("- "):
            lines.append(line + "\n")
        elif lines or line.strip():
            break
        if cut:
            break
    return "".join(lines)


def _antigravity_newest_row(path: Path) -> tuple[Any, ...] | None:
    """The newest `gen_metadata` row that holds the marker, read from a private copy.

    The app keeps the database open in WAL mode, and a newest row can live only in the
    `-wal` file, which a read of the original in `immutable` mode ignores. So the
    database and its `-wal` file are copied (plain reads: no lock, nothing written to
    the original, R28) into a folder only this process can enter, the copy is opened
    read-only, and the folder is deleted after."""
    marker = AG_LISTING_MARKER.encode()
    sql = "SELECT data FROM gen_metadata WHERE instr(data, ?) > 0"
    with tempfile.TemporaryDirectory(prefix="skillm-antigravity-") as work:
        copy = Path(work) / path.name
        wal = path.with_name(path.name + "-wal")
        try:  # the log first: a checkpoint between the two copies then only repeats it
            shutil.copyfile(wal, copy.with_name(copy.name + "-wal"))
        except FileNotFoundError:
            pass  # no log, or the app folded it into the database and removed it
        shutil.copyfile(path, copy)
        connection = sqlite3.connect(f"file:{quote(str(copy))}?mode=ro", uri=True)
        try:
            try:
                row = connection.execute(
                    sql + " ORDER BY rowid DESC LIMIT 1", (marker,)
                )
            except sqlite3.OperationalError:
                row = connection.execute(sql + " LIMIT 1", (marker,))
            return row.fetchone()
        finally:
            connection.close()


# One result per conversation database: its listing, or None when it holds none. Valid
# while the size and modification time of the database and of its `-wal` file (absent
# or present) stay, so a walk back over files without a listing copies none of them
# again. Kept in memory for the server's life, never on disk (R24c).
_AntigravityStamp = tuple[tuple[int, int], tuple[int, int] | None]
_ANTIGRAVITY_LISTING_CACHE: dict[
    str, tuple[_AntigravityStamp, LoggedListing | None]
] = {}


def _file_stamp(path: Path) -> tuple[int, int] | None:
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None
    return info.st_size, info.st_mtime_ns


def _read_antigravity_copy(path: Path) -> LoggedListing | None:
    found = _antigravity_newest_row(path)
    if not found or not isinstance(found[0], bytes | str):
        return None
    data = found[0] if isinstance(found[0], bytes) else found[0].encode()
    entries, _ = _split_entries(_antigravity_list(data), _AG_ENTRY_RE)
    if not entries:
        return None
    modified = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    return LoggedListing(entries, len(AG_LISTING_MARKER) + 1, path.stem, modified)


def read_antigravity_listing(path: Path) -> LoggedListing | None:
    """R24c, R28: the list of available skills in one conversation database, from a
    private copy of it (see `_antigravity_newest_row`); only the newest row that holds
    it is read, and a database whose files did not change is not copied again."""
    db_stamp = _file_stamp(path)
    if db_stamp is None:
        raise FileNotFoundError(f"{path} is gone")
    stamp = (db_stamp, _file_stamp(path.with_name(path.name + "-wal")))
    cached = _ANTIGRAVITY_LISTING_CACHE.get(str(path))
    if cached is not None and cached[0] == stamp:
        return cached[1]
    listing = _read_antigravity_copy(path)
    _ANTIGRAVITY_LISTING_CACHE[str(path)] = (stamp, listing)
    return listing


def _listing_files(harness: str) -> list[_SessionFile]:
    paths = get_paths()
    if harness == "claude":
        files = _session_files(paths.claude_config, ("projects/*/*.jsonl",))
    elif harness == "codex":
        files = _session_files(paths.codex_home, CODEX_SESSION_GLOBS)
    else:
        files = _session_files(paths.antigravity_conversations, ("*.db",))
    return sorted(files, key=lambda f: f.mtime_ns, reverse=True)


_LISTING_READERS: dict[str, Callable[[Path], LoggedListing | None]] = {
    "claude": read_claude_listing,
    "codex": read_codex_listing,
    "antigravity": read_antigravity_listing,
}


def read_harness_listing(harness: str) -> ListingRead:
    """The listing of the newest session file that holds one, walking back by
    modification time; a file that cannot be read is skipped and said so."""
    files = _listing_files(harness)
    if not files:
        return ListingRead(None, "no session yet; open it once, then refresh")
    skipped = 0
    tried = files[:LISTING_WALK_LIMIT]
    for file in tried:
        try:
            found = _LISTING_READERS[harness](file.path)
        except (OSError, EOFError, ValueError, sqlite3.Error):
            skipped += 1
            continue
        if found is None:
            continue
        if found.when is None:
            found = replace(found, when=file.modified)
        note = f"{skipped} unreadable file(s) skipped" if skipped else None
        return ListingRead(found, note)
    why = f"no skill listing in its newest {len(tried)} session file(s)"
    if skipped:
        why += f"; {skipped} could not be read"
    return ListingRead(None, why)


def read_listings() -> dict[str, ListingRead]:
    """Every harness's listing, read now (R24c)."""
    return {key: read_harness_listing(key) for key, _ in LISTING_HARNESSES}


def _budget_fraction() -> tuple[float, str | None]:
    """The share of the context the listing may use, from Claude Code's user settings
    (R24c, R28: only this key is read), and a note when the setting is unusable."""
    data, problem = read_untrusted_json(get_paths().claude_config / "settings.json")
    if problem:
        return LISTING_DEFAULT_FRACTION, f"{problem}; the default budget of 1 % is used"
    value = data.get(LISTING_SETTING) if isinstance(data, dict) else None
    if value is None:
        return LISTING_DEFAULT_FRACTION, None
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0 < value <= 1
    ):
        return LISTING_DEFAULT_FRACTION, (
            f"{LISTING_SETTING} is not a share between 0 and 1; the default budget "
            "of 1 % is used"
        )
    return float(value), None


def _managed_names(rows: Sequence[Mapping[str, Any]], harness: str) -> set[str]:
    """The skills `skillm` installed into the folder `harness` reads (R24c)."""
    paths = get_paths()
    folder = str(paths.claude_skills if harness == "claude" else paths.shared_skills)
    return {
        r["name"]
        for r in rows
        if r["tier"] == TIER_INSTALLED and folder in r["install_folders"]
    }


def _listing_line(
    harness: str, label: str, read: ListingRead, managed: set[str]
) -> dict[str, object]:
    line: dict[str, object] = {
        "harness": harness,
        "name": label,
        "message": read.message,
    }
    found = read.listing
    if found is None:
        return {**line, "state": "none"}
    groups = {"installed": [0, 0], "shelves": [0, 0], "other": [0, found.other_chars]}
    for entry in found.entries:
        if entry.name in managed:
            kind = "installed"
        elif entry.name.startswith(SHELF_PREFIX):
            kind = "shelves"
        else:
            kind = "other"
        groups[kind][0] += 1
        groups[kind][1] += entry.chars
    chars = sum(c for _, c in groups.values())
    line.update(
        state="ok",
        session=found.session,
        time=found.when.isoformat() if found.when else None,
        entries=len(found.entries),
        chars=chars,
        tokens=chars // CHARS_PER_TOKEN,
        **{
            key: {"entries": n, "tokens": c // CHARS_PER_TOKEN}
            for key, (n, c) in groups.items()
        },
    )
    return line


def listing_document(
    rows: Sequence[Mapping[str, Any]], reads: Mapping[str, ListingRead]
) -> dict[str, object]:
    """The listing lines of R24c, one per harness, in estimated tokens; Claude Code's
    also against its budget."""
    lines = [
        _listing_line(key, label, reads[key], _managed_names(rows, key))
        for key, label in LISTING_HARNESSES
        if key in reads
    ]
    fraction, note = _budget_fraction()
    budget_chars = int(LISTING_CHARS_PER_PERCENT * fraction * 100)
    for line in lines:
        if line["harness"] != "claude":
            continue
        line["budget_tokens"] = budget_chars // CHARS_PER_TOKEN
        line["budget_percent"] = round(fraction * 100, 3)
        chars = line.get("chars")
        used = chars if isinstance(chars, int) else 0
        line["over_budget"] = used > budget_chars
        line["near_budget"] = used >= LISTING_NEAR_BUDGET * budget_chars
    return {"lines": lines, "note": note}
