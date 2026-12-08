import importlib
import json
import os
import re
import stat
import subprocess
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import Self

from skillm.backend.discovery import idle_tokens
from skillm.backend.discovery import library_chain_problem
from skillm.backend.frontmatter import Skill
from skillm.backend.fsutil import _atomic_write
from skillm.backend.paths import CHARS_PER_TOKEN
from skillm.backend.paths import Paths
from skillm.backend.paths import get_paths
from skillm.backend.tools import find_tool
from skillm.backend.usage.progress import Progress
from skillm.core.output import log

# --- Usage ---

# Assumed formats. No real transcript or session was read when these readers were
# written: every field path and pattern they rely on is a constant in this table, to
# be checked against a real sample (spec Risks: vendors change formats unannounced).
CLAUDE_TRANSCRIPT_GLOB = "projects/**/*.jsonl"  # under the Claude config folder
CODEX_SESSION_GLOBS = ("sessions/**/*.jsonl", "sessions/**/*.jsonl.zst")  # Codex home
EVENT_TIME_KEY = "timestamp"  # ISO 8601 on a line, both harnesses
CC_LINE_TYPE_KEY = "type"  # "user" or "assistant"
# The parent session's id, also on subagent transcripts (<session>/subagents/*.jsonl).
CC_SESSION_ID_KEY = "sessionId"
CC_MESSAGE_KEY = "message"  # a dict holding the content
CC_CONTENT_KEY = "content"  # a string, or a list of blocks
CC_BLOCK_TYPE_KEY = "type"  # "tool_use" or "text"
CC_TOOL_NAME_KEY = "name"
CC_TOOL_INPUT_KEY = "input"
CC_SKILL_TOOL = "Skill"  # tool call: input.skill, and input.args for a shelf
CC_SKILL_ARG_KEY = "skill"
CC_SKILL_ARGS_KEY = "args"
CC_READ_TOOL = "Read"  # tool call: input.file_path
CC_READ_PATH_KEY = "file_path"
# A slash command is recorded in a user line as <command-name>/alpha</command-name>.
CC_COMMAND_TAG_RE = re.compile(r"<command-name>/?([^<\s]+)</command-name>")
CC_PLAIN_COMMAND_RE = re.compile(r"^/([A-Za-z0-9][\w.:-]*)(?:\s|$)")
CX_PAYLOAD_KEY = "payload"  # absent in the older format: the line is the payload
CX_PAYLOAD_TYPE_KEY = "type"
# Tool call payload types and the key that holds their arguments.
CX_CALL_ARGS_KEYS = {
    "function_call": "arguments",
    "custom_tool_call": "input",
    "local_shell_call": "action",
}
CX_MESSAGE_TYPE = "message"  # payload.role == "user", payload.content[].text
CX_ROLE_KEY = "role"
CX_USER_ROLE = "user"
CX_CONTENT_KEY = "content"
CX_TEXT_KEY = "text"
CX_USER_EVENT_TYPE = "user_message"  # payload.message, the event form of the same text
CX_USER_EVENT_KEY = "message"
# Messages the harness injects before the owner types; they hold no owner mention.
CX_INJECTED_PREFIXES = ("# AGENTS.md instructions", "<environment_context>")

SHELF_PREFIX = "shelf-"  # name of a topic shelf (R37)
CATALOG_SWEEP_LIMIT = 10  # more distinct skills read in one Codex session (R25a)
NEW_DAYS = 7  # R24 state `new`
ACTIVE_DAYS = 90  # R24 state `active`
SKILL_MD_PATH_RE = re.compile(r"([A-Za-z0-9_][\w.-]*)[/\\]SKILL\.md$")
SKILL_MD_MENTION_RE = re.compile(r"([A-Za-z0-9_][\w.-]*)/SKILL\.md")
SKILLM_PATH_RE = re.compile(r"skillm\s+path\s+([A-Za-z0-9_][\w.-]*)")
DOLLAR_MENTION_RE = re.compile(r"(?<![\w$])\$([A-Za-z0-9][\w.-]*)")


@dataclass(frozen=True)
class SkillUse:
    """One session that used one skill; `skill` is the name as the log wrote it."""

    skill: str
    harness: str  # "claude" or "codex"
    session: str
    when: datetime  # the newest evidence in the session, else the file's mtime


@dataclass
class UsageStats:
    """What the readers saw, for the page header (R25b)."""

    claude_read: int = 0
    # Distinct Claude Code sessions in the transcripts read: a session's subagent
    # transcripts share its id, so this is smaller than `claude_read` (R25b).
    claude_session_ids: set[str] = field(default_factory=set)
    codex_read: int = 0
    codex_compressed: int = 0  # of codex_read
    skipped: int = 0  # files that could not be read, no use of theirs is counted
    bad_lines: int = 0  # malformed lines, skipped inside files that were read
    catalog_sweeps: int = 0  # Codex sessions dropped by the sweep rule (R25a)

    def header(self) -> str:
        return (
            f"Read {self.claude_read} Claude Code transcripts "
            f"({len(self.claude_session_ids)} sessions) and {self.codex_read} "
            f"Codex sessions ({self.codex_compressed} compressed); skipped "
            f"{self.skipped} as unreadable. Antigravity usage is not counted."
        )


@dataclass
class UsageData:
    uses: list[SkillUse] = field(default_factory=list)
    stats: UsageStats = field(default_factory=UsageStats)


@dataclass
class SkillUsage:
    claude: int = 0
    codex: int = 0
    last_used: datetime | None = None

    @property
    def uses(self) -> int:
        return self.claude + self.codex


def _aware(when: datetime) -> datetime:
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return _aware(datetime.fromisoformat(value))
    except ValueError:
        return None


def _note(found: dict[str, datetime], name: str, when: datetime) -> None:
    if name not in found or when > found[name]:
        found[name] = when


def _object_shaped(raw: str) -> bool:
    """Whether a line at least looks like one JSON object (a fast look, then a strip)."""
    if raw[0] == "{" and raw.endswith(("}\n", "}")):
        return True
    raw = raw.strip()
    return raw.startswith("{") and raw.endswith("}")


def _json_objects(
    lines: Iterable[str],
    stats: UsageStats,
    wanted: Callable[[str], object] | None = None,
    always: Callable[[], bool] | None = None,
) -> Iterator[dict]:
    """Parse lines one at a time; a malformed line is counted and skipped.

    With `wanted`, a line it rejects is not parsed (unless `always()` says the reader
    still needs every line): it cannot hold a skill use. It counts as malformed only
    when it is not shaped like an object, so a truncated line is still counted.
    """
    for raw in lines:
        if not raw or raw.isspace():
            continue
        if wanted is not None and not wanted(raw) and not (always and always()):
            if not _object_shaped(raw):
                stats.bad_lines += 1
            continue
        raw = raw.strip()
        try:
            obj = json.loads(raw)
        except (ValueError, RecursionError):
            stats.bad_lines += 1
            continue
        if isinstance(obj, dict):
            yield obj
        else:
            stats.bad_lines += 1


def _line_time(obj: dict, fallback: datetime) -> datetime:
    return _parse_time(obj.get(EVENT_TIME_KEY)) or fallback


# Files, the per-file cache and progress


HARNESS_CLAUDE = "claude"
HARNESS_CODEX = "codex"
# False reads every line of a log (the tests compare it with the cheap line filter).
USAGE_LINE_FILTER = True
# A plain `/skill` command: a user text that starts with a slash and a name. The
# regex finds it in the raw line, whitespace before it being literal or escaped.
CC_PLAIN_COMMAND_LINE_RE = re.compile(
    r'"(?:content|text)"\s*:\s*"(?:\s|\\[nrtfb]|\\u[0-9a-fA-F]{4})*/[A-Za-z0-9]'
)
CX_DOLLAR_LINE_RE = re.compile(r"\$[A-Za-z0-9]")  # a `$skill` mention, in a user line
USAGE_CACHE_VERSION = 1  # bump when what the readers extract changes (R45)
USAGE_CACHE_MAX_BYTES = 256 * 1024 * 1024  # a larger cache file is ignored


@dataclass(frozen=True)
class _SessionFile:
    """One transcript or session file as the listing saw it."""

    path: Path
    size: int
    mtime_ns: int

    @property
    def modified(self) -> datetime:
        """The time a line without a timestamp gets: the file's modification time."""
        return datetime.fromtimestamp(self.mtime_ns / 1e9, tz=timezone.utc)

    @property
    def key(self) -> str:
        return os.path.abspath(self.path)


@dataclass
class _FileRead:
    """What the reader took from one file: all the cache keeps of it (R45)."""

    session: str  # the session id of a transcript; a session's file name
    uses: list[tuple[str, datetime]]  # skill name as logged, newest evidence
    bad_lines: int = 0
    sweep: bool = False  # a Codex session dropped by the catalog sweep rule (R25a)


def _session_files(root: Path, patterns: Sequence[str]) -> list[_SessionFile]:
    """The regular files under `root` that match `patterns`, sorted by path."""
    found = sorted({p for pattern in patterns for p in root.glob(pattern)})
    files: list[_SessionFile] = []
    for path in found:
        try:
            info = os.stat(path)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            files.append(_SessionFile(path, info.st_size, info.st_mtime_ns))
    return files


class UsageCache:
    """Per session file, what the readers took from it, in `usage-cache.json` (R45).

    An entry holds for a file whose path, size and modification time are as stored; a
    changed file is read again. The file is optional: one that is missing, corrupt, too
    large or of another version is ignored and written anew, never an error, and only
    files seen in the last run keep an entry.
    """

    def __init__(self, path: Path | None, old: dict[str, dict[str, Any]]) -> None:
        self.path = path
        self._old = old
        self._kept: dict[str, dict[str, Any]] = {}
        self._stored = False

    @classmethod
    def load(cls, path: Path | None) -> Self:
        """The cache stored at `path`; empty for None (a cold read) or an unusable file."""
        if path is None:
            return cls(None, {})
        try:
            info = os.stat(path)
            if not stat.S_ISREG(info.st_mode) or info.st_size > USAGE_CACHE_MAX_BYTES:
                return cls(path, {})
            with open(path, "rb") as handle:
                data = json.loads(handle.read())
        except (OSError, ValueError, RecursionError):
            return cls(path, {})
        files = data.get("files") if isinstance(data, dict) else None
        if not isinstance(files, dict) or data.get("version") != USAGE_CACHE_VERSION:
            return cls(path, {})
        return cls(path, {k: v for k, v in files.items() if isinstance(v, dict)})

    def read(
        self,
        harness: str,
        file: _SessionFile,
        reader: Callable[[Path, datetime], _FileRead | None],
    ) -> _FileRead | None:
        """The file's data from the cache, else from `reader`, which is then stored."""
        key = file.key
        cached = _cached_read(self._old.get(key), harness, file)
        if cached is not None:
            self._kept[key] = self._old[key]
            return cached
        fresh = reader(file.path, file.modified)
        if fresh is not None and self.path is not None:
            self._kept[key] = _cache_entry(harness, file, fresh)
            self._stored = True
        return fresh

    def save(self) -> None:
        """Write the cache when it changed, owner-only and atomically; a skillm
        folder that is a link, or a write that fails, leaves the cache unwritten."""
        if self.path is None or not (
            self._stored or self._kept.keys() != self._old.keys()
        ):
            return
        document = {"version": USAGE_CACHE_VERSION, "files": self._kept}
        try:
            if library_chain_problem():
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(self.path, json.dumps(document, separators=(",", ":")), 0o600)
        except OSError as err:
            log.debug(f"The usage cache was not written: {err}")


def _cache_entry(harness: str, file: _SessionFile, read: _FileRead) -> dict[str, Any]:
    return {
        "harness": harness,
        "size": file.size,
        "mtime_ns": file.mtime_ns,
        "session": read.session,
        "uses": [[name, when.isoformat()] for name, when in read.uses],
        "bad_lines": read.bad_lines,
        "sweep": read.sweep,
    }


def _cached_read(
    entry: dict[str, Any] | None, harness: str, file: _SessionFile
) -> _FileRead | None:
    """The stored read of `file`, or None when there is none, it is for another file
    state, or it is not shaped as this version writes it."""
    if entry is None or (entry.get("harness"), entry.get("size")) != (
        harness,
        file.size,
    ):
        return None
    if entry.get("mtime_ns") != file.mtime_ns:
        return None
    session, bad, sweep = (
        entry.get("session"),
        entry.get("bad_lines"),
        entry.get("sweep"),
    )
    pairs = entry.get("uses")
    if not isinstance(session, str) or not isinstance(pairs, list):
        return None
    if not isinstance(bad, int) or bad < 0 or not isinstance(sweep, bool):
        return None
    uses = _cached_uses(pairs)
    return None if uses is None else _FileRead(session, uses, bad, sweep)


def _cached_uses(pairs: list[Any]) -> list[tuple[str, datetime]] | None:
    """Stored [name, time] pairs as a cold read gives them (a text name, a time with a
    zone), or None when one is not."""
    uses: list[tuple[str, datetime]] = []
    for pair in pairs:
        name, when = pair if isinstance(pair, list) and len(pair) == 2 else (None, None)
        if not isinstance(name, str) or not isinstance(when, str):
            return None
        try:
            moment = datetime.fromisoformat(when)
        except ValueError:
            return None
        if moment.tzinfo is None:
            return None
        uses.append((name, moment))
    return uses


# Claude Code transcripts


def _claude_blocks(obj: dict) -> list[dict]:
    message = obj.get(CC_MESSAGE_KEY)
    content = message.get(CC_CONTENT_KEY) if isinstance(message, dict) else None
    if isinstance(content, str):
        return [{CC_BLOCK_TYPE_KEY: "text", CX_TEXT_KEY: content}]
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    return []


def _claude_skill_names(tool_input: dict) -> list[str]:
    skill = tool_input.get(CC_SKILL_ARG_KEY)
    if not isinstance(skill, str) or not skill:
        return []
    if not skill.startswith(SHELF_PREFIX):
        return [skill]
    args = tool_input.get(CC_SKILL_ARGS_KEY)
    words = args.split() if isinstance(args, str) else []
    return words[:1]


def _claude_tool_names(block: dict) -> list[str]:
    tool_input = block.get(CC_TOOL_INPUT_KEY)
    if not isinstance(tool_input, dict):
        return []
    tool = block.get(CC_TOOL_NAME_KEY)
    if tool == CC_SKILL_TOOL:
        return _claude_skill_names(tool_input)
    if tool == CC_READ_TOOL:
        path = tool_input.get(CC_READ_PATH_KEY)
        match = SKILL_MD_PATH_RE.search(path.strip()) if isinstance(path, str) else None
        return [match.group(1)] if match else []
    return []


def _claude_command_names(text: str) -> list[str]:
    tagged = CC_COMMAND_TAG_RE.findall(text)
    if tagged:
        return tagged
    plain = CC_PLAIN_COMMAND_RE.match(text.strip())
    return [plain.group(1)] if plain else []


def _claude_line_names(obj: dict) -> list[str]:
    names: list[str] = []
    for block in _claude_blocks(obj):
        kind = block.get(CC_BLOCK_TYPE_KEY)
        if kind == "tool_use":
            names += _claude_tool_names(block)
        elif kind == "text" and obj.get(CC_LINE_TYPE_KEY) == "user":
            text = block.get(CX_TEXT_KEY)
            if isinstance(text, str):
                names += _claude_command_names(text)
    return names


def _claude_session_id(obj: dict) -> str:
    value = obj.get(CC_SESSION_ID_KEY)
    return value if isinstance(value, str) else ""


def _claude_wanted(raw: str) -> bool:
    """Whether a transcript line can hold a skill use (the markers of the parsers):
    a Skill tool call, a path ending in SKILL.md, or, in a user line, a command."""
    if '"Skill"' in raw or "SKILL.md" in raw:
        return True
    return '"user"' in raw and (
        "command-name" in raw or bool(CC_PLAIN_COMMAND_LINE_RE.search(raw))
    )


def _read_claude_transcript(path: Path, modified: datetime) -> _FileRead | None:
    """The uses in one transcript, one per skill, or None when it is unreadable.

    The session is the lines' `sessionId`, so a subagent's transcript folds into its
    parent session; the file name stands in when no line carries one. Every line is
    parsed until a session id is found, the rest only when `_claude_wanted` says so.
    """
    found: dict[str, datetime] = {}
    session = ""
    stats = UsageStats()
    wanted = _claude_wanted if USAGE_LINE_FILTER else None
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for obj in _json_objects(handle, stats, wanted, lambda: not session):
                session = session or _claude_session_id(obj)
                when = _line_time(obj, modified)
                for name in _claude_line_names(obj):
                    _note(found, name, when)
    except OSError:
        return None
    return _FileRead(session or path.stem, list(found.items()), stats.bad_lines)


def iter_claude_uses(
    files: Iterable[_SessionFile], stats: UsageStats, cache: UsageCache, tick: Callable
) -> Iterator[SkillUse]:
    """Skill uses from the transcripts under `projects/` (R25), streamed per file."""
    for file in files:
        read = cache.read(HARNESS_CLAUDE, file, _read_claude_transcript)
        tick()
        if read is None:
            stats.skipped += 1
            continue
        stats.claude_read += 1
        stats.bad_lines += read.bad_lines
        stats.claude_session_ids.add(read.session)
        yield from (SkillUse(n, HARNESS_CLAUDE, read.session, w) for n, w in read.uses)


# Codex sessions


def _zstd_module():  # noqa: ANN202 - the module only exists on Python 3.14+
    try:
        return importlib.import_module("compression.zstd")
    except ImportError:
        return None


def _zstd_module_lines(zstd, path: Path) -> Iterator[str]:  # noqa: ANN001
    with zstd.open(path, "rt", encoding="utf-8", errors="replace") as handle:
        try:
            yield from handle
        except zstd.ZstdError as exc:
            raise OSError(f"zstd: {exc}") from exc


def _zstdcat_lines(exe: str, path: Path) -> Iterator[str]:
    proc = subprocess.Popen(
        [exe, "-q", "--", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.stdout is None:
        raise OSError("zstdcat gave no output pipe")
    try:
        yield from proc.stdout
    finally:
        proc.stdout.close()
        returncode = proc.wait()
    if returncode != 0:
        raise OSError(f"zstdcat exited {returncode} on {path.name}")


def _codex_lines(path: Path) -> Generator[str, None, None]:
    """Lines of a session, plain or zstd; raises OSError when it cannot be read."""
    if path.suffix != ".zst":
        with open(path, encoding="utf-8", errors="replace") as handle:
            yield from handle
        return
    zstd = _zstd_module()
    if zstd is not None:
        yield from _zstd_module_lines(zstd, path)
        return
    exe = find_tool("zstdcat")
    if exe is None:
        raise OSError("no zstd support: Python 3.14 or the zstdcat tool is needed")
    yield from _zstdcat_lines(exe, path)


def _codex_call_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict | list):
        return json.dumps(value)
    return ""


def _codex_user_texts(payload: dict) -> list[str]:
    texts: list[object] = []
    ptype = payload.get(CX_PAYLOAD_TYPE_KEY)
    if ptype == CX_USER_EVENT_TYPE:
        texts.append(payload.get(CX_USER_EVENT_KEY))
    elif ptype == CX_MESSAGE_TYPE and payload.get(CX_ROLE_KEY) == CX_USER_ROLE:
        content = payload.get(CX_CONTENT_KEY)
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            texts += [b.get(CX_TEXT_KEY) for b in content if isinstance(b, dict)]
    return [
        t
        for t in texts
        if isinstance(t, str) and not t.lstrip().startswith(CX_INJECTED_PREFIXES)
    ]


def _codex_line_evidence(obj: dict) -> tuple[list[str], list[str]]:
    """The skills a line reads (tool calls) and the ones the owner mentions."""
    payload = obj.get(CX_PAYLOAD_KEY, obj)
    if not isinstance(payload, dict):
        return [], []
    ptype = payload.get(CX_PAYLOAD_TYPE_KEY)
    args_key = CX_CALL_ARGS_KEYS.get(ptype) if isinstance(ptype, str) else None
    if args_key:
        text = _codex_call_text(payload.get(args_key))
        return SKILL_MD_MENTION_RE.findall(text) + SKILLM_PATH_RE.findall(text), []
    mentions: list[str] = []
    for text in _codex_user_texts(payload):
        mentions += [m.rstrip(".-") for m in DOLLAR_MENTION_RE.findall(text)]
    return [], mentions


def _codex_wanted(raw: str) -> bool:
    """Whether a session line can hold a skill use (the markers of the parsers)."""
    return (
        "SKILL.md" in raw
        or "skillm" in raw
        or ("user" in raw and bool(CX_DOLLAR_LINE_RE.search(raw)))
    )


def _read_codex_session(path: Path, modified: datetime) -> _FileRead | None:
    """The uses in one session, one per skill, or None when it is unreadable."""
    reads: dict[str, datetime] = {}
    mentions: dict[str, datetime] = {}
    stats = UsageStats()
    wanted = _codex_wanted if USAGE_LINE_FILTER else None
    try:
        for obj in _json_objects(_codex_lines(path), stats, wanted):
            when = _line_time(obj, modified)
            line_reads, line_mentions = _codex_line_evidence(obj)
            for name in line_reads:
                _note(reads, name, when)
            for name in line_mentions:
                _note(mentions, name, when)
    except (OSError, EOFError):
        return None
    sweep = len(reads) > CATALOG_SWEEP_LIMIT
    if sweep:
        reads = {}
    for name, when in mentions.items():
        _note(reads, name, when)
    session = path.name.removesuffix(".zst").removesuffix(".jsonl")
    return _FileRead(session, list(reads.items()), stats.bad_lines, sweep)


def iter_codex_uses(
    files: Iterable[_SessionFile], stats: UsageStats, cache: UsageCache, tick: Callable
) -> Iterator[SkillUse]:
    """Skill uses from the sessions under `sessions/` (R25, R25a), per file."""
    for file in files:
        read = cache.read(HARNESS_CODEX, file, _read_codex_session)
        tick()
        if read is None:
            stats.skipped += 1
            continue
        stats.codex_read += 1
        stats.codex_compressed += file.path.suffix == ".zst"
        stats.bad_lines += read.bad_lines
        stats.catalog_sweeps += read.sweep
        yield from (SkillUse(n, HARNESS_CODEX, read.session, w) for n, w in read.uses)


# Counts, state and tokens


def usage_collect(
    paths: Paths | None = None,
    use_cache: bool = True,
    progress: Progress | None = None,
) -> UsageData:
    """Read every transcript and session once; the uses stay as the logs name them.

    A file unchanged since the last read (path, size, modification time) comes from
    the cache in the skillm folder, not from the file (R45); `use_cache=False` reads
    every file and leaves the cache alone. `progress` is told how many files are done.
    """
    paths = paths or get_paths()
    progress = progress or Progress()
    progress.update("Listing session files")
    claude = _session_files(paths.claude_config, (CLAUDE_TRANSCRIPT_GLOB,))
    codex = _session_files(paths.codex_home, CODEX_SESSION_GLOBS)
    cache = UsageCache.load(paths.usage_cache if use_cache else None)
    total, done = len(claude) + len(codex), [0]

    def tick() -> None:
        done[0] += 1
        progress.update("Reading sessions", done[0], total)

    progress.update("Reading sessions", 0, total)
    data = UsageData()
    data.uses += iter_claude_uses(claude, data.stats, cache, tick)
    data.uses += iter_codex_uses(codex, data.stats, cache, tick)
    cache.save()
    return data


def usage_counts(
    uses: Iterable[SkillUse],
    names: Iterable[str],
    aliases: Mapping[str, str] | None = None,
) -> dict[str, SkillUsage]:
    """Per skill name: sessions per harness and the newest use; zeros when unused.

    `aliases` maps a name as a log wrote it (a folder name) to the skill's name.
    """
    result = {name: SkillUsage() for name in names}
    seen: set[tuple[str, str, str]] = set()
    for use in uses:
        name = (aliases or {}).get(use.skill, use.skill)
        key = (use.harness, use.session, name)
        if name not in result or key in seen:
            continue
        seen.add(key)
        usage = result[name]
        if use.harness == "claude":
            usage.claude += 1
        else:
            usage.codex += 1
        if usage.last_used is None or use.when > usage.last_used:
            usage.last_used = use.when
    return result


def usage_state(
    last_used: datetime | None, installed_at: datetime | None, now: datetime
) -> str:
    """The R24 state: new, active, dormant or unused (D17, D69)."""
    day = 86400
    if (
        installed_at
        and (_aware(now) - _aware(installed_at)).total_seconds() < NEW_DAYS * day
    ):
        return "new"
    if last_used is None:
        return "unused"
    age = (_aware(now) - _aware(last_used)).total_seconds()
    return "active" if age < ACTIVE_DAYS * day else "dormant"


def usage_tokens(skill: Skill, tier: str) -> tuple[int | None, int | None]:
    """(tokens at the current tier, idle cost shown beside it), both estimates (R24).

    Installed: the idle cost, nothing beside it. Shelved: its name in the shelf's
    entries (R13, R24), with its idle cost beside it. Library: no cost, the idle
    cost beside it.
    """
    idle = idle_tokens(skill)
    if tier == "installed":
        return idle, None
    if tier == "shelved":
        return len(skill.name) // CHARS_PER_TOKEN, idle
    return None, idle
