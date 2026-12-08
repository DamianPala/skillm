import json
import os
import re
import stat
import threading
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from skillm.backend.fsutil import CopyError
from skillm.backend.fsutil import _Dir
from skillm.backend.fsutil import _no_duplicate_keys
from skillm.backend.lock import STORABLE_INCOMPLETE_REASONS
from skillm.backend.lock import _HEX64
from skillm.backend.lock import _normalize_arms
from skillm.backend.lock import cap_scan_output
from skillm.backend.paths import home_short
from skillm.backend.tools import ToolRunError
from skillm.backend.tools import find_tool
from skillm.backend.tools import run_tool
from skillm.core.errors import CliError
from skillm.core.output import scanner_text


# skilljudge hash (R32b)


class SkillHashError(Exception):
    """`skilljudge hash` could not give a hash."""


@dataclass(frozen=True)
class SkillHash:
    skill_sha256: str
    prompt_hash: str
    version: str


def skill_hash(folder: Path, timeout: float = 120.0) -> SkillHash:
    """Run `skilljudge hash <folder>` from PATH (no model call, no `--source-root`).

    Both hashes must be 64 lowercase hex digits and the version a short printable
    string, else the output is refused.
    """
    exe = find_tool("skilljudge")
    if exe is None:
        raise SkillHashError(
            "skilljudge is not on PATH (version 0.3.0 or later has `hash`)"
        )
    try:
        done = run_tool([exe, "hash", str(folder)], timeout, "skilljudge hash")
    except ToolRunError as exc:
        raise SkillHashError(f"skilljudge hash failed to run: {exc}") from exc
    if done.returncode == 4:
        detail = scanner_text(done.stderr.strip()[:300])
        raise SkillHashError(
            f"skilljudge hash rejected {folder} (exit 4: bad input): {detail}"
        )
    if done.returncode != 0:
        raise SkillHashError(f"skilljudge hash exited {done.returncode} for {folder}")
    try:
        data = json.loads(done.stdout, object_pairs_hook=_no_duplicate_keys)
        sha, prompt, version = (
            data[k] for k in ("skill_sha256", "prompt_hash", "version")
        )
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise SkillHashError(
            f"skilljudge hash printed no usable JSON hash line: {exc}"
        ) from exc
    hashes_ok = all(isinstance(h, str) and _HEX64.fullmatch(h) for h in (sha, prompt))
    version_ok = (
        isinstance(version, str) and 0 < len(version) <= 64 and version.isprintable()
    )
    if not (hashes_ok and version_ok):
        raise SkillHashError(
            "skilljudge hash printed an invalid hash line: skill_sha256 and "
            "prompt_hash must be 64 lowercase hex digits and version short printable text"
        )
    return SkillHash(sha, prompt, version)


# --- Scan gate (R10 to R10k, R32c, R32e, R35, R46, R9a) ---

RULE_SCANNER_PACKAGE = "cisco-ai-skill-scanner"
# One exact release (D100): 2.3.2 was the newest one the owner's intake rule accepts
# when this slice was built; 2.3.3 was two days old.
RULE_SCANNER_VERSION = "2.3.2"
RULE_SCANNER_COMMAND = "skill-scanner"
EU_BASE_URL = "https://eu.openrouter.ai"
GLOBAL_BASE_URL = "https://openrouter.ai"  # skilljudge's default; shown, never sent
RULE_SCAN_TIMEOUT = 900.0  # seconds; the first run may fetch the pinned package
# The two lines of the scanner's `--format summary` report on stdout (R32e), each at
# the start of a line once colour codes are gone. Only these lines count, the last of
# each: a finding's text that quotes them cannot decide the result.
RULE_SCAN_TOTAL = re.compile(r"^Total Findings:[ \t]*(\d{1,9})[ \t]*\r?$", re.MULTILINE)
RULE_SCAN_MAX = re.compile(
    r"^Max Severity:[ \t]*([A-Za-z]{2,10})[ \t]*\r?$", re.MULTILINE
)
_ANSI_CODES = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
# Severity levels from the lowest; `--fail-on-severity medium` fails on MEDIUM and up.
RULE_SCAN_LEVELS = ("NONE", "SAFE", "INFO", "LOW", "MEDIUM", "HIGH", "CRITICAL")
RULE_SCAN_FAIL_FROM = RULE_SCAN_LEVELS.index("MEDIUM")
MODEL_SCAN_TIMEOUT = 900.0
MODEL_OUTPUT_MAX_BYTES = 1024 * 1024
MODEL_ARMS_MAX = 16
# skilljudge's exit codes and the verdict each one means (R10c).
MODEL_EXIT_VERDICTS = {0: "pass", 1: "warn", 2: "block", 3: "incomplete"}
_FINDING_CHARS = 400
_FINDINGS_SHOWN = 20
_ERROR_OUTPUT_CHARS = 4000


class ScanToolError(Exception):
    """A scanner gave no usable result: the skill fails, the owner retries, and nothing
    is stored (R10i)."""


@dataclass(frozen=True)
class GateOutcome:
    """What the scan gate made of one library skill: its vetted copy, or why not."""

    target: Path | None = None
    error: CliError | None = None
    notes: tuple[str, ...] = ()


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + " [cut]"


def _read_text_fd(fd: int, shown: Path) -> tuple[str | None, str]:
    """(text, problem) of an open file as text: a regular file only, at most
    DASHBOARD_TEXT_MAX bytes, `[cut]` marking a longer one (R24d, R29). Closes `fd`."""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None, f"{home_short(shown)} is not a regular file"
        with os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read(DASHBOARD_TEXT_MAX + 1)
    except OSError as err:
        return None, f"{home_short(shown)} cannot be read ({err.strerror})"
    finally:
        os.close(fd)
    text = raw[:DASHBOARD_TEXT_MAX].decode("utf-8", errors="replace")
    return text + ("\n[cut]" if len(raw) > DASHBOARD_TEXT_MAX else ""), ""


def _read_text_limited(path: Path) -> tuple[str | None, str]:
    """A `SKILL.md` of a private copy skillm made, read as text; the last component is
    never followed as a link."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as err:
        return None, f"{home_short(path)} cannot be read ({err.strerror})"
    return _read_text_fd(fd, path)


def _read_skill_md_below(folder: str) -> tuple[str | None, str]:
    """The `SKILL.md` of a skill folder given as a fully resolved path, read by walking
    down from the root with `O_NOFOLLOW` on every component (slice 5's `_Dir`), so a
    link swapped in after the path was approved is refused, not followed (R24d)."""
    shown = Path(folder) / "SKILL.md"
    try:
        with ExitStack() as stack:
            here = stack.enter_context(_Dir.open_root(Path(Path(folder).anchor)))
            for part in Path(folder).parts[1:]:
                here = stack.enter_context(here.sub(part))
            fd = here.open_read("SKILL.md")
    except (OSError, CopyError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) else str(exc)
        return None, f"{home_short(shown)} cannot be read ({reason})"
    return _read_text_fd(fd, shown)


# The text of a scanned SKILL.md that waits for the owner's decision (R24e): a bounded
# copy taken from the scanned snapshot, kept by the id of the result it belongs to, so
# what the owner reads is what the scanner read. Only the last few are kept.
SCANNED_TEXTS_KEPT = 16
_scanned_texts: dict[str, str] = {}
_scanned_texts_lock = threading.Lock()


def remember_scanned_text(key: str, copy_path: Path) -> None:
    """Keep a bounded copy of the scanned `SKILL.md` under `key` (a result id)."""
    text, problem = _read_text_limited(copy_path / "SKILL.md")
    shown = text if text is not None else f"SKILL.md cannot be shown: {problem}"
    with _scanned_texts_lock:
        _scanned_texts.pop(key, None)
        _scanned_texts[key] = shown
        while len(_scanned_texts) > SCANNED_TEXTS_KEPT:
            del _scanned_texts[next(iter(_scanned_texts))]


def scanned_text(key: str) -> str | None:
    """The kept text of a pending result, or None when it is gone."""
    with _scanned_texts_lock:
        return _scanned_texts.get(key)


def _as_text(value: object) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


# The two scanners


def run_rule_scanner(folder: Path) -> tuple[bool, str]:
    """Run the pinned rule-based scanner on a scanned copy (R10): (passed, output).

    A scanner that cannot run, times out, is killed, prints past its byte caps or ends
    without its summary is a failed call (nothing stored, R32e); with the summary, the
    exit code is its verdict.
    """
    exe = find_tool("uvx")
    if exe is None:
        raise ScanToolError(
            "uvx is not on PATH, so the rule-based scanner cannot run (install uv)"
        )
    command = [
        exe,
        "--from",
        f"{RULE_SCANNER_PACKAGE}=={RULE_SCANNER_VERSION}",
        RULE_SCANNER_COMMAND,
        "scan",
        str(folder),
        "--fail-on-severity",
        "medium",
        "--format",
        "summary",
    ]
    try:
        done = run_tool(command, RULE_SCAN_TIMEOUT, "the rule-based scanner")
    except ToolRunError as exc:
        raise ScanToolError(str(exc)) from exc
    if done.returncode < 0:
        raise ScanToolError(
            f"the rule-based scanner was killed (signal {-done.returncode})"
        )
    output = (done.stdout + done.stderr).strip()
    problem = rule_report_problem(done.stdout, done.returncode)
    if problem:
        raise ScanToolError(
            f"the rule-based scanner {problem} "
            f"({scanner_text(_clip(output, 300)) or 'no output'})"
        )
    return done.returncode == 0, cap_scan_output(output)


def rule_report_problem(stdout: str, code: int) -> str | None:
    """Why the scanner's report cannot be trusted with exit code `code`, or None.

    R32e: a result is stored only when the report is whole and says what the exit code
    says for `--fail-on-severity medium`: exit 0 with no finding or none of MEDIUM or
    above, a non-zero exit with a finding of MEDIUM or above. No report, or one that
    disagrees, came from `uvx`, a crash or a hostile skill, not from a verdict."""
    text = _ANSI_CODES.sub("", stdout)
    totals, levels = RULE_SCAN_TOTAL.findall(text), RULE_SCAN_MAX.findall(text)
    if not totals or not levels:
        return f"exited {code} without its summary"
    total, level = int(totals[-1]), levels[-1].upper()
    if level not in RULE_SCAN_LEVELS:
        return f"reported the unknown severity {scanner_text(level)!r}"
    refuses = RULE_SCAN_LEVELS.index(level) >= RULE_SCAN_FAIL_FROM
    if refuses and total == 0:
        return "reported a severity but no finding"
    if code == 0 and refuses:
        return f"exited 0 but reported {level}"
    if code != 0 and not refuses:
        return f"exited {code} but reported {level} with {total} finding(s)"
    return None


_VERDICT_RANK = {"pass": 0, "warn": 1, "incomplete": 2, "block": 3}
MODEL_DEPTH_MAX = 12


def _deeper_than(value: Any, limit: int) -> bool:
    """True when JSON `value` nests more than `limit` levels (no recursion)."""
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if depth > limit:
            return True
        children = (
            item.values()
            if isinstance(item, dict)
            else item
            if isinstance(item, list)
            else ()
        )
        stack.extend((child, depth + 1) for child in children)
    return False


def _checked_arm(name: str, arm: Any) -> str:
    """One arm of a scan result must hold what skilljudge 0.3.0 writes for it: one of
    the four verdicts, lists `findings` and `notes`, a string or null reason (R10h).
    Returns the arm's verdict."""
    where = f"skilljudge scan arm {scanner_text(_clip(name, _LABEL_CHARS))!r}"
    if not isinstance(arm, dict):
        raise ScanToolError(f"{where} is not an object")
    verdict = arm.get("verdict")
    if not isinstance(verdict, str) or verdict not in _VERDICT_RANK:
        raise ScanToolError(f"{where} has no valid verdict")
    for key in ("findings", "notes"):
        if not isinstance(arm.get(key), list):
            raise ScanToolError(f"{where}: {key} is not a list")
    reason = arm.get("incomplete_reason")
    if reason is not None and not isinstance(reason, str):
        raise ScanToolError(f"{where}: bad incomplete_reason")
    # An incomplete arm needs a gap or a refusal as its reason, and only an incomplete
    # arm has one: so a failed call in one arm can never ride on another arm's reason
    # into a result the owner may confirm (R10i).
    if verdict == "incomplete":
        if reason not in STORABLE_INCOMPLETE_REASONS:
            shown = scanner_text(_clip(reason, 64)) if reason else "no reason given"
            raise ScanToolError(f"the model call failed ({shown})")
    elif reason is not None:
        raise ScanToolError(f"{where}: a reason on a {verdict} arm")
    return verdict


def _checked_arms(value: Any) -> tuple[dict[str, dict[str, Any]], str]:
    """The arms of a scan result, validated, and the worst of their verdicts (block >
    incomplete > warn > pass, as skilljudge combines them)."""
    if not isinstance(value, dict) or not value or len(value) > MODEL_ARMS_MAX:
        raise ScanToolError("skilljudge scan printed no usable `arms` object")
    verdicts = [_checked_arm(str(name), arm) for name, arm in value.items()]
    arms = _normalize_arms(value)
    if _deeper_than(arms, MODEL_DEPTH_MAX):
        raise ScanToolError("skilljudge scan printed findings nested too deeply")
    return arms, max(verdicts, key=_VERDICT_RANK.__getitem__)


def _model_json(stdout: str, code: int) -> dict[str, Any]:
    """The one JSON object of a scan whose exit code is 0 to 3 (R10i)."""
    if code not in MODEL_EXIT_VERDICTS:
        raise ScanToolError(
            f"skilljudge scan exited {code}"
            + (" (bad input, a missing key or no credit)" if code == 4 else "")
        )
    if len(stdout.encode("utf-8", "replace")) > MODEL_OUTPUT_MAX_BYTES:
        raise ScanToolError("skilljudge scan printed more than 1 MiB")
    try:
        data = json.loads(stdout, object_pairs_hook=_no_duplicate_keys)
    except (ValueError, RecursionError):
        raise ScanToolError("skilljudge scan did not print one JSON result") from None
    if not isinstance(data, dict):
        raise ScanToolError("skilljudge scan did not print one JSON object")
    return data


def parse_model_output(
    stdout: str, code: int, expected: SkillHash
) -> tuple[str, dict[str, dict[str, Any]]]:
    """Check one `skilljudge scan --json` result (R10h, R10i): (verdict, arms).

    Anything unusable raises ScanToolError, so nothing is stored: an exit code other
    than 0 to 3, output that is not one JSON object, a verdict that disagrees with the
    exit code or from the worst of its arms' verdicts, hashes other than the ones
    `skilljudge hash` gave for this copy, and an arm that is `incomplete` for any
    reason but a gap or a refusal.
    """
    data = _model_json(stdout, code)
    verdict = data.get("verdict")
    if verdict != MODEL_EXIT_VERDICTS[code]:
        shown = scanner_text(_clip(str(verdict), 40))
        raise ScanToolError(
            f"the verdict {shown!r} disagrees with skilljudge's exit code {code}"
        )
    if data.get("skill_sha256") != expected.skill_sha256:
        raise ScanToolError("skilljudge scanned other files than the copy skillm made")
    if data.get("prompt_hash") != expected.prompt_hash:
        raise ScanToolError("skilljudge changed its prompt between hash and scan")
    arms, worst_arm = _checked_arms(data.get("arms"))
    if verdict != worst_arm:
        raise ScanToolError(
            f"the verdict {verdict!r} is not the worst arm verdict ({worst_arm!r})"
        )
    return str(verdict), arms


def run_model_scan(
    folder: Path, eu: bool, expected: SkillHash
) -> tuple[str, dict[str, dict[str, Any]]]:
    """Run `skilljudge scan <folder> --json` from PATH with the caller's environment
    (R10b, R10e), so `OPENROUTER_API_KEY` reaches it and skillm never reads it."""
    exe = find_tool("skilljudge")
    if exe is None:
        raise ScanToolError("skilljudge is not on PATH")
    command = [exe, "scan", str(folder), "--json"]
    if eu:
        command += ["--base-url", EU_BASE_URL]
    try:
        done = run_tool(command, MODEL_SCAN_TIMEOUT, "skilljudge scan")
    except ToolRunError as exc:
        raise ScanToolError(str(exc)) from exc
    try:
        return parse_model_output(done.stdout, done.returncode, expected)
    except ScanToolError as exc:
        if done.returncode == 4 and done.stderr.strip():
            detail = scanner_text(done.stderr.strip()[:300])
            raise ScanToolError(f"{exc}: {detail}") from None
        raise


_LABEL_CHARS = 64  # of an arm's name

DASHBOARD_TEXT_MAX = 256 * 1024  # the most of a SKILL.md the page shows
