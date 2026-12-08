import json
import os
import re
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any

from skillm.backend.fsutil import CopyError
from skillm.backend.fsutil import LOCK_MAX_BYTES
from skillm.backend.fsutil import LOCK_VERSION
from skillm.backend.fsutil import SCAN_OUTPUT_MAX_BYTES
from skillm.backend.fsutil import _CHUNK
from skillm.backend.fsutil import _O_BINARY
from skillm.backend.fsutil import _O_NOFOLLOW
from skillm.backend.fsutil import _O_NONBLOCK
from skillm.backend.fsutil import _file_lock
from skillm.backend.fsutil import _fsync_dir
from skillm.backend.fsutil import _lock_sidecar
from skillm.backend.fsutil import _no_duplicate_keys
from skillm.backend.fsutil import lock_key
from skillm.backend.paths import get_paths


@dataclass(frozen=True)
class VettedCopy:
    path: Path
    sha256: str  # hash_folder() of the finished copy, for the lock file
    left_out: list[str]  # links of the scanned copy that the vetted copy does not hold


# Lock file (R32, R32e, R10h)


class LockFileError(Exception):
    """The lock file cannot be read; skillm never resets it on its own."""


VERDICTS = ("pass", "warn", "block", "incomplete")
# `incomplete_reason` values of a gap or a model refusal, which are stored (R10i).
STORABLE_INCOMPLETE_REASONS = frozenset(
    {
        "oversize",
        "symlink_outside",
        "nested_git",
        "unreadable",
        "missing_skill_md",
        "refusal",
    }
)
_HEX64 = re.compile(r"[0-9a-f]{64}")


def cap_scan_output(text: str) -> str:
    """Scanner output as stored: at most SCAN_OUTPUT_MAX_BYTES including a marker, so
    one noisy scan cannot push the lock file past the size `load_lock` accepts. A
    capped text is within the limit, so capping it again changes nothing."""
    raw = text.encode("utf-8", "surrogatepass")
    if len(raw) <= SCAN_OUTPUT_MAX_BYTES:
        return text
    marker = f"\n[truncated by skillm: {len(raw)} bytes in all]"
    room = SCAN_OUTPUT_MAX_BYTES - len(marker.encode())
    return raw[:room].decode("utf-8", "ignore") + marker


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _is_iso_time(text: Any) -> bool:
    if not isinstance(text, str) or not text:
        return False
    try:
        datetime.fromisoformat(text)
    except ValueError:
        return False
    return True


@dataclass
class RuleScanRecord:
    """The rule-based scanner's result for one scanned copy (R32e)."""

    skill_sha256: str
    passed: bool
    version: str
    output: str
    time: str
    commit: str | None = None
    fingerprint: str = ""  # scan_fingerprint() of the scanned copy it ran on

    def __post_init__(self) -> None:
        self.output = cap_scan_output(self.output)


@dataclass
class ModelScanRecord:
    """One stored `skilljudge scan` result and the owner's confirmation of it (R32c)."""

    skill_sha256: str
    verdict: str
    prompt_hash: str
    skilljudge_version: str
    arms: dict[str, dict[str, Any]]
    time: str
    commit: str | None = None
    confirmed_at: str | None = None
    fingerprint: str = ""  # scan_fingerprint() of the scanned copy it ran on

    @property
    def findings(self) -> list[Any]:
        return [f for arm in self.arms.values() for f in arm["findings"]]

    @property
    def notes(self) -> list[Any]:
        return [n for arm in self.arms.values() for n in arm["notes"]]

    @property
    def incomplete_reasons(self) -> list[str]:
        return [r for arm in self.arms.values() if (r := arm["incomplete_reason"])]


@dataclass
class VettedRecord:
    """The vetted copy's hash; its folder is derived from the lock key, never stored."""

    sha256: str
    time: str
    commit: str | None = None
    # `skilljudge hash` of the scanned copy the vetted copy came from; `update` (R31)
    # compares a new scanned copy with it, since the stored model scan can be newer.
    skill_sha256: str | None = None


@dataclass
class LockEntry:
    """Everything stored for one library skill; each part is None until it exists."""

    repo_url: str | None = None
    rule_scan: RuleScanRecord | None = None
    model_scan: ModelScanRecord | None = None
    vetted: VettedRecord | None = None


@dataclass
class Lock:
    skills: dict[str, LockEntry] = field(default_factory=dict)


def _bad(where: str, why: str) -> LockFileError:
    return LockFileError(f"the lock file is corrupt: {where}: {why}")


def _get(
    data: dict[str, Any],
    key: str,
    kinds: tuple[type, ...],
    where: str,
    empty_ok: bool = False,
) -> Any:
    value = data.get(key)
    if not isinstance(value, kinds) or (kinds == (str,) and not value and not empty_ok):
        names = "/".join(k.__name__ for k in kinds)
        raise _bad(f"{where}.{key}", f"expected {names}, found {value!r}")
    return value


def _strict(data: Any, allowed: set[str], where: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise _bad(where, "expected an object")
    extra = set(data) - allowed
    if extra:
        raise _bad(where, f"unknown field(s) {sorted(extra)}")
    return data


def _arms_from_json(value: Any, where: str) -> dict[str, dict[str, Any]]:
    if not isinstance(value, dict):
        raise _bad(where, "expected an object")
    arms: dict[str, dict[str, Any]] = {}
    for name, arm in value.items():
        spot = f"{where}.{name}"
        _strict(arm, {"findings", "notes", "incomplete_reason"}, spot)
        reason = arm.get("incomplete_reason")
        if reason is not None and not isinstance(reason, str):
            raise _bad(f"{spot}.incomplete_reason", "expected string or null")
        arms[name] = {
            "findings": _get(arm, "findings", (list,), spot),
            "notes": _get(arm, "notes", (list,), spot),
            "incomplete_reason": reason,
        }
    return arms


def _opt_str(data: dict[str, Any], key: str, where: str) -> str | None:
    value = data.get(key)
    if value is not None and not isinstance(value, str):
        raise _bad(f"{where}.{key}", "expected string or null")
    return value


def _rule_from_json(data: Any, where: str) -> RuleScanRecord:
    data = _strict(data, set(RuleScanRecord.__dataclass_fields__), where)
    return RuleScanRecord(
        _get(data, "skill_sha256", (str,), where),
        _get(data, "passed", (bool,), where),
        _get(data, "version", (str,), where),
        _get(data, "output", (str,), where, empty_ok=True),
        _get(data, "time", (str,), where),
        _opt_str(data, "commit", where),
        _get(data, "fingerprint", (str,), where),
    )


def model_record_problem(record: ModelScanRecord) -> str | None:
    """Why a model-scan record is invalid, or None; one check for load, save, confirm."""
    if record.verdict not in VERDICTS:
        return f"unknown verdict {record.verdict!r}"
    if record.verdict == "incomplete" and not incomplete_is_storable(record.arms):
        return "an incomplete result needs a gap or refusal reason (R10i)"
    if record.confirmed_at is not None:
        if record.verdict not in ("warn", "incomplete"):
            return f"a {record.verdict} result cannot be confirmed"
        if not _is_iso_time(record.confirmed_at):
            return f"confirmed_at {record.confirmed_at!r} is not an ISO timestamp"
    return None


def _model_from_json(data: Any, where: str) -> ModelScanRecord:
    data = _strict(data, set(ModelScanRecord.__dataclass_fields__), where)
    record = ModelScanRecord(
        _get(data, "skill_sha256", (str,), where),
        _get(data, "verdict", (str,), where),
        _get(data, "prompt_hash", (str,), where),
        _get(data, "skilljudge_version", (str,), where),
        _arms_from_json(data.get("arms"), f"{where}.arms"),
        _get(data, "time", (str,), where),
        _opt_str(data, "commit", where),
        _opt_str(data, "confirmed_at", where),
        _get(data, "fingerprint", (str,), where),
    )
    problem = model_record_problem(record)
    if problem:
        raise _bad(where, problem)
    return record


def _vetted_from_json(data: Any, where: str) -> VettedRecord:
    data = _strict(data, set(VettedRecord.__dataclass_fields__), where)
    return VettedRecord(
        _get(data, "sha256", (str,), where),
        _get(data, "time", (str,), where),
        _opt_str(data, "commit", where),
        _opt_str(data, "skill_sha256", where),
    )


def _entry_from_json(data: Any, where: str) -> LockEntry:
    names = {"repo_url", "rule_scan", "model_scan", "vetted"}
    data = _strict(data, names, where)
    parsers = {
        "rule_scan": _rule_from_json,
        "model_scan": _model_from_json,
        "vetted": _vetted_from_json,
    }
    parts = {
        key: (parse(data[key], f"{where}.{key}") if data.get(key) is not None else None)
        for key, parse in parsers.items()
    }
    return LockEntry(_opt_str(data, "repo_url", where), **parts)


def lock_from_json(data: Any) -> Lock:
    """Parse and validate the lock file's JSON; every defect names its place."""
    data = _strict(data, {"version", "skills"}, "top level")
    if data.get("version") != LOCK_VERSION:
        raise _bad("version", f"expected {LOCK_VERSION}, found {data.get('version')!r}")
    skills = _get(data, "skills", (dict,), "top level")
    lock = Lock()
    for key, raw in skills.items():
        clone, _, skill = key.partition("/")
        try:
            lock_key(clone, skill)
        except CopyError:
            raise _bad(f"skills.{key}", "the key must be <clone>/<skill>") from None
        lock.skills[key] = _entry_from_json(raw, f"skills.{key}")
    folded: dict[str, str] = {}
    for key in lock.skills:
        other = folded.setdefault(key.casefold(), key)
        if other != key:
            raise _bad(f"skills.{key}", f"names the same vetted folder as {other!r}")
    return lock


def _read_lock_bytes(path: Path) -> bytes | None:
    """The lock file's bytes; None when absent. A link, a special file, a file of
    another user or an oversize file is refused."""
    flags = os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_BINARY
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise LockFileError(
            f"cannot open the lock file {path} (a link is refused): {exc}"
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise LockFileError(f"the lock file {path} is not a regular file")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise LockFileError(f"the lock file {path} belongs to another user")
        if st.st_size > LOCK_MAX_BYTES:
            raise LockFileError(f"the lock file {path} is larger than {LOCK_MAX_BYTES}")
        chunks = []
        while chunk := os.read(fd, _CHUNK):
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def load_lock(path: Path | None = None) -> Lock:
    """Read the lock file; a missing file is an empty lock, a corrupt one an error."""
    path = path or get_paths().lock_file
    raw = _read_lock_bytes(path)
    if raw is None:
        return Lock()
    try:
        return lock_from_json(json.loads(raw, object_pairs_hook=_no_duplicate_keys))
    except (ValueError, LockFileError) as exc:
        raise LockFileError(
            f"{path}: {exc}. skillm does not reset it: repair the file, or move it "
            f"aside (its scan results are then paid for again) and run the command again"
        ) from exc


def save_lock(lock: Lock, path: Path | None = None) -> None:
    """Write the lock file atomically: a temporary file beside it, then a rename.

    The same validation as `load_lock` runs first, so an invalid record never reaches
    the file; the folder is synced after the rename.
    """
    path = path or get_paths().lock_file
    payload = {
        "version": LOCK_VERSION,
        "skills": {key: asdict(entry) for key, entry in sorted(lock.skills.items())},
    }
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    try:
        lock_from_json(json.loads(text))
    except LockFileError as exc:
        raise LockFileError(f"refusing to save an invalid lock: {exc}") from exc
    size = len(text.encode("utf-8"))
    if size > LOCK_MAX_BYTES:
        raise LockFileError(
            f"refusing to save the lock: {size} bytes is more than the {LOCK_MAX_BYTES} "
            "that skillm reads back; the old file is kept"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".lock-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass
        raise
    _fsync_dir(path.parent)


@contextmanager
def locked_lock(path: Path | None = None) -> Iterator[Lock]:
    """Load the lock file under the writer lock, yield it, save it on a clean exit
    when it changed (an unchanged lock, or a missing file left empty, is not written).

    The lock is held on a sidecar file, since `save_lock` replaces the lock file itself;
    it orders skillm processes and threads (the CLI and the dashboard), is reentrant in
    a thread, and is the same lock `make_vetted_copy` and `drop_vetted_copy` take, so a
    caller can publish a vetted copy and record it in one locked step. It is a no-op
    across processes off POSIX. Keep the block short: never run a scan while holding it.
    """
    path = path or get_paths().lock_file
    with _file_lock(_lock_sidecar(path)):
        lock = load_lock(path)
        before = asdict(lock)
        yield lock
        if asdict(lock) != before:
            save_lock(lock, path)


def _normalize_arms(arms: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The fields skillm keeps from each arm of a `skilljudge scan` result (R10h)."""
    kept: dict[str, dict[str, Any]] = {}
    for name, arm in arms.items():
        kept[name] = {
            "findings": list(arm.get("findings") or []),
            "notes": list(arm.get("notes") or []),
            "incomplete_reason": arm.get("incomplete_reason"),
        }
    return kept


def incomplete_is_storable(arms: dict[str, dict[str, Any]]) -> bool:
    """R10i: an `incomplete` is stored only with at least one reason, all of them a gap
    or a refusal; a failed call (`transport`, ...) or no reason at all is not."""
    reasons = [r for arm in arms.values() if (r := arm.get("incomplete_reason"))]
    return bool(reasons) and all(r in STORABLE_INCOMPLETE_REASONS for r in reasons)


def record_model_scan(
    entry: LockEntry,
    *,
    skill_sha256: str,
    verdict: str,
    prompt_hash: str,
    skilljudge_version: str,
    arms: dict[str, Any],
    fingerprint: str,
    commit: str | None = None,
) -> ModelScanRecord:
    """Store a new model-scan result on `entry`; an earlier confirmation is dropped (R32c).

    `fingerprint` is the scanned copy's `scan_fingerprint`. An invalid result, such as
    an `incomplete` from a failed call (R10i), raises ValueError and stores nothing.
    """
    record = ModelScanRecord(
        skill_sha256,
        verdict,
        prompt_hash,
        skilljudge_version,
        _normalize_arms(arms),
        _now(),
        commit,
        None,
        fingerprint,
    )
    problem = model_record_problem(record)
    if problem or not fingerprint:
        raise ValueError(problem or "a model-scan result needs the copy's fingerprint")
    entry.model_scan = record
    return record


def confirm_model_scan(entry: LockEntry, when: str | None = None) -> None:
    """Store the owner's confirmation of the last stored `warn` or `incomplete` (R10j)."""
    record = entry.model_scan
    if record is None or record.verdict not in ("warn", "incomplete"):
        raise ValueError("only a stored warn or incomplete result can be confirmed")
    stamp = when or _now()
    if not _is_iso_time(stamp):
        raise ValueError(f"{stamp!r} is not an ISO timestamp")
    candidate = ModelScanRecord(**{**asdict(record), "confirmed_at": stamp})
    problem = model_record_problem(candidate)
    if problem:
        raise ValueError(problem)
    record.confirmed_at = stamp


def record_vetted(
    entry: LockEntry,
    copy: VettedCopy,
    commit: str | None = None,
    skill_sha256: str | None = None,
) -> None:
    entry.vetted = VettedRecord(copy.sha256, _now(), commit, skill_sha256)


def clear_vetted(entry: LockEntry) -> None:
    """R9a: the vetted copy is gone; the scan results and confirmation stay."""
    entry.vetted = None


# Reuse predicates (R32c as revised, R32e): pure, no I/O


def rule_scan_reusable(
    record: RuleScanRecord | None,
    skill_sha256: str,
    scanner_version: str,
    fingerprint: str,
) -> bool:
    """A stored rule-scan result, passing or not, while the files, skillm's fingerprint
    and the scanner version all match."""
    return (
        record is not None
        and bool(fingerprint)
        and record.skill_sha256 == skill_sha256
        and record.fingerprint == fingerprint
        and record.version == scanner_version
    )


def model_scan_reusable(
    record: ModelScanRecord | None,
    skill_sha256: str,
    prompt_hash: str,
    skilljudge_version: str,
    fingerprint: str,
) -> bool:
    """A `pass` while the files match (both hashes); any other verdict only while the
    prompt and version do too."""
    if record is None or not fingerprint or record.fingerprint != fingerprint:
        return False
    if record.skill_sha256 != skill_sha256:
        return False
    if record.verdict == "pass":
        return True
    return (
        record.prompt_hash == prompt_hash
        and record.skilljudge_version == skilljudge_version
    )


def model_scan_cleared(record: ModelScanRecord | None) -> bool:
    """True when the stored result lets the skill in: a `pass`, or a confirmed flag (R10j)."""
    if record is None or model_record_problem(record):
        return False
    if record.verdict == "pass":
        return True
    return record.verdict in ("warn", "incomplete") and record.confirmed_at is not None
