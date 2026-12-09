import hashlib
import json
import re
import shlex
import sys
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from skillm.backend.copies import inspect_scanned_copy, make_scanned_copy
from skillm.backend.discovery import (
    _repo_url,
    find_all_by_name,
    library_repo_name,
    library_repo_origin,
    skill_repo_name,
)
from skillm.backend.frontmatter import Skill
from skillm.backend.fsutil import CopyError, _resolve_path, lock_key
from skillm.backend.links import TargetOptions, _log_change
from skillm.backend.lock import (
    LockEntry,
    LockFileError,
    ModelScanRecord,
    RuleScanRecord,
    VettedRecord,
    _now,
    confirm_model_scan,
    load_lock,
    locked_lock,
    model_scan_cleared,
    model_scan_reusable,
    record_model_scan,
    record_vetted,
    rule_scan_reusable,
)
from skillm.backend.paths import get_paths
from skillm.backend.scan.rule import (
    _ERROR_OUTPUT_CHARS,
    _FINDING_CHARS,
    _FINDINGS_SHOWN,
    _LABEL_CHARS,
    EU_BASE_URL,
    GLOBAL_BASE_URL,
    RULE_SCANNER_VERSION,
    GateOutcome,
    ScanToolError,
    SkillHash,
    SkillHashError,
    _as_text,
    _clip,
    _rule_scan_tool,
    _skilljudge_hash_tool,
    remember_scanned_text,
    run_model_scan,
    run_rule_scanner,
    skill_hash,
)
from skillm.backend.snapshot import ScannedCopy, scan_forced_incomplete
from skillm.backend.usage.progress import Progress
from skillm.backend.vetted import check_key_free, check_vetted_copy, make_vetted_copy, vetted_path
from skillm.core.errors import (
    ASK_OWNER_LINE,
    KIND_CONFIRMATION_REQUIRED,
    KIND_CONFLICT,
    KIND_OPERATION_FAILED,
    KIND_SCAN_BLOCKED,
    KIND_SCAN_FAILED,
    KIND_SCAN_FLAGGED,
    CliError,
    run_context,
)
from skillm.core.output import require_yes, scanner_text


def prepare_outcome(skill: Skill, opts: TargetOptions) -> "GateOutcome":
    """The folder an install folder links to, with the notes to show the owner: an own
    skill's resolved real folder (R7); for a library skill its vetted copy, made by
    the scan gate (R10 to R35), with the scan notes (R10h) and the links left out of
    the copy (R10f). A library skill needs `--yes` (R46): the gate refuses without it,
    and the caller asks first with `require_library_yes`."""
    if skill.source == "library":
        return scan_gate(skill, opts)
    return GateOutcome(target=_resolve_path(skill.path))


def prepare_target(skill: Skill, opts: TargetOptions) -> Path | CliError:
    """`prepare_outcome` without the notes, for a caller that wants the folder only."""
    outcome = prepare_outcome(skill, opts)
    return outcome.error or outcome.target  # type: ignore[return-value]


def apply_link_rule(
    verdict: str, arms: dict[str, dict[str, Any]], copy: ScannedCopy
) -> tuple[str, dict[str, dict[str, Any]]]:
    """R10f: a scanned copy that lost links is `incomplete` with `symlink_outside`
    whatever the judge said, since the judge never saw those links. An attack the
    judge found stays a `block`: the rule only ever adds a doubt."""
    reason = scan_forced_incomplete(copy)
    if reason is None or verdict == "block":
        return verdict, arms
    forced = dict(arms)
    name = "skillm"
    while name in forced:
        name += "_"
    forced[name] = {
        "findings": [f"link left out of the copy: {p} -> {t}" for p, t in copy.links],
        "notes": [],
        "incomplete_reason": reason,
    }
    return "incomplete", forced


# What the owner reads


def result_id(record: ModelScanRecord) -> str:
    """The short name of one stored result (R10k): the first 12 hex digits of the hash
    of its file hash, its prompt hash and the time it was stored, so a new scan of the
    same files is another result and needs its own confirmation. A printed confirm
    command carries it, so it can only confirm the result that was shown."""
    text = f"{record.skill_sha256}\n{record.prompt_hash}\n{record.time}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


_ENTRIES_SHOWN = 50  # of one arm's findings, and of its notes
_RENDER_MAX_CHARS = 64 * 1024  # of all the scanner text one refusal shows


def _data_line(label: str, value: object) -> str:
    """One line of scanner or model text, escaped and prefixed so it cannot pass for a
    line the program wrote."""
    return f"{label}: {scanner_text(_clip(_as_text(value), _FINDING_CHARS))}"


def _arm_label(kind: str, arm: str) -> str:
    return f"{kind} ({scanner_text(_clip(arm, _LABEL_CHARS))})"


def _bounded(lines: list[str]) -> list[str]:
    """`lines` cut at the render limit, with a line that says so."""
    total, kept = 0, []
    for line in lines:
        total += len(line) + 1
        if total > _RENDER_MAX_CHARS:
            return [*kept, "... output cut: too much scanner text"]
        kept.append(line)
    return kept


def _arm_lines(kind: str, arms: dict[str, dict[str, Any]], key: str) -> list[str]:
    """The entries of `key` of every arm as lines, no more than `_ENTRIES_SHOWN` of
    one arm's list, and nothing is rendered beyond that."""
    lines: list[str] = []
    for arm, data in arms.items():
        entries = data[key]
        label = _arm_label(kind, arm)
        lines += [_data_line(label, e) for e in entries[:_ENTRIES_SHOWN]]
        if len(entries) > _ENTRIES_SHOWN:
            lines.append(f"{label}: ... and {len(entries) - _ENTRIES_SHOWN} more")
    return lines


def _finding_lines(arms: dict[str, dict[str, Any]]) -> list[str]:
    lines = _arm_lines("finding", arms, "findings")
    for arm, data in arms.items():
        if data["incomplete_reason"]:
            label = _arm_label("incomplete reason", arm)
            lines.append(_data_line(label, data["incomplete_reason"]))
    if len(lines) > _FINDINGS_SHOWN:
        extra = len(lines) - _FINDINGS_SHOWN
        lines = [*lines[:_FINDINGS_SHOWN], f"... and {extra} more"]
    return _bounded(lines)


def _note_lines(arms: dict[str, dict[str, Any]]) -> list[str]:
    return _bounded(_arm_lines("note", arms, "notes"))


def repeat_argv(skill: Skill, opts: TargetOptions, record_id: str) -> list[str]:
    """The argument list that repeats the run with the shown result confirmed (R10j,
    R10k): options first, then `--from=<top folder>` when the name is shared (R3a),
    then `--` and the name, so a name such as `--help` still selects the skill.
    `update` has no confirm flag: its list is `confirm`, after which `update` goes
    on (R31)."""
    if opts.command == "update":
        argv = ["skillm", "confirm", "--yes"]
        if len(find_all_by_name(skill.name)) > 1:
            argv.append(f"--from={skill_repo_name(skill)}")
        return [*argv, "--", skill.name, record_id]
    argv = ["skillm", opts.command, *opts.repeat_flags]
    argv += [f"--confirm={record_id}", "--yes"]
    if len(find_all_by_name(skill.name)) > 1:
        argv.append(f"--from={skill_repo_name(skill)}")
    return [*argv, "--", skill.name]


_WINDOWS_SAFE = re.compile(r"[A-Za-z0-9._=/:\\-]+")


def render_command(argv: Sequence[str]) -> str | None:
    """`argv` as one line to paste into the owner's shell, or None when no safe line
    exists. POSIX shells get `shlex.quote`. On Windows the owner may paste into `cmd`,
    PowerShell or Git Bash, which expand different characters inside double quotes
    (`%`, `!`, `$`, a backtick), so a line is made only when every argument holds
    letters, digits and `._=/:\\-` alone, with no final backslash (it would escape the
    closing quote); each goes in double quotes."""
    if sys.platform != "win32":
        return " ".join(shlex.quote(a) for a in argv)
    if not all(_WINDOWS_SAFE.fullmatch(a) and not a.endswith("\\") for a in argv):
        return None
    return " ".join(f'"{a}"' for a in argv)


def repeat_command(skill: Skill, opts: TargetOptions, record_id: str) -> str | None:
    """The paste-ready command of `repeat_argv`, or None (see `render_command`). The
    program writes it on a line of its own; no scanner text goes into it."""
    return render_command(repeat_argv(skill, opts, record_id))


# The reuse preview of R46 (no scanner runs, nothing is written)


@dataclass(frozen=True)
class ScanPreview:
    skill: str
    clone: str  # "" when the skill is not in a clone
    source: str
    paid: bool
    detail: str
    error: CliError | None = None

    @property
    def item(self) -> str:
        return f"{self.skill} (from {self.source}): {self.detail}"

    def dry_run_note(self) -> str:
        return f"would scan: {self.detail}"


def _stored_need(record: ModelScanRecord | None, fingerprint: str) -> tuple[bool, str]:
    """(paid scan needed, why) from the stored result alone: `skilljudge` is not asked
    before the owner's yes, so a stored non-pass counts as paid, because only a changed
    prompt or version decides, and a stored pass is reused whatever changed (R32c)."""
    if record is None or record.fingerprint != fingerprint:
        return True, "needs a paid model scan"
    if record.verdict == "pass":
        return False, "no paid scan: a stored pass covers these files"
    return True, (
        f"no paid scan if skilljudge is unchanged: a stored {record.verdict} covers these files"
    )


def scan_preview(skill: Skill, opts: TargetOptions, *, check: bool = False) -> ScanPreview:
    """What installing a library skill would cost, from local files only (R46)."""
    clone = library_repo_name(skill) or ""
    if opts.force and not check:
        return ScanPreview(skill.name, clone, clone, False, "no scan (--force)")
    try:
        return _inspect_preview(skill, clone, opts, check=check)
    except (ScanToolError, SkillHashError, RecursionError) as exc:
        error = _scan_failed(skill.name, exc)
    except (CopyError, LockFileError, OSError, ValueError) as exc:
        error = _scan_input_error(skill.name, exc)
    return ScanPreview(
        skill.name, clone, clone, True, "needs a paid model scan", error if check else None
    )


def _inspect_preview(skill: Skill, clone: str, opts: TargetOptions, *, check: bool) -> ScanPreview:
    key = lock_key(clone, skill.name)
    tree_hash, fingerprint = inspect_scanned_copy(skill.path)
    if check and not opts.force:
        _skilljudge_hash_tool()
    entry = load_lock().skills.get(key, LockEntry())
    if opts.force:
        return ScanPreview(skill.name, clone, clone, False, "no scan (--force)")
    if check:
        _check_preview_uvx(entry.rule_scan, vetted_path(clone, skill.name), tree_hash, fingerprint)
    origin = library_repo_origin(skill)
    source = f"{clone}, {origin}" if origin else clone
    paid, detail = _stored_need(entry.model_scan, fingerprint)
    return ScanPreview(skill.name, clone, source, paid, detail)


def _check_preview_uvx(
    record: RuleScanRecord | None, vetted: Path, tree_hash: str, fingerprint: str
) -> None:
    try:
        _rule_scan_tool()
    except ScanToolError:
        if record is None or not rule_scan_reusable(
            record, record.skill_sha256, RULE_SCANNER_VERSION, fingerprint
        ):
            raise
        # A matching, read-only vetted tree gives skilljudge the same input as the
        # real run. With no such tree the preview cannot check the external hash.
        if check_vetted_copy(vetted, tree_hash) == "ok" and not rule_scan_reusable(
            record, skill_hash(vetted).skill_sha256, RULE_SCANNER_VERSION, fingerprint
        ):
            raise


def require_library_yes(action: str, skills: Sequence[Skill], opts: TargetOptions) -> bool:
    """The R46 gate for the library skills of a command: True with `--yes`, False under
    `--dry-run`, else a `confirmation_required` refusal that lists the skills, their
    sources and which of them need a paid scan. No scanner runs and nothing is written
    before it."""
    ctx = run_context()
    if ctx.dry_run:
        return False
    if ctx.yes:
        return True
    previews = [scan_preview(s, opts) for s in skills]
    paid = sum(1 for p in previews if p.paid)
    note = (
        f"{paid} of {len(previews)} skill(s) need a paid model scan (OpenRouter, the owner's key)"
    )
    return require_yes(action, note, [p.item for p in previews])


# The gate


@dataclass
class ChangeSteps:
    """What the running dashboard change reports about its work (R24e, D109): each step
    goes to the page's progress poll and is kept for the result, so a step that ends
    between two polls is still shown."""

    progress: Progress
    texts: list[str] = field(default_factory=list)
    reused: bool = False  # a stored scan stood in for a model call

    def report(self, text: str, reused: bool = False) -> None:
        self.texts.append(text)
        self.reused = self.reused or reused
        self.progress.update(text)


_CHANGE_STEPS: ContextVar[ChangeSteps | None] = ContextVar("skillm_change_steps", default=None)
STEP_SCAN_REUSED = "stored scan reused, nothing sent, no cost"
SCAN_COST_TEXT = "about 0,22 cent"


def report_step(text: str, reused: bool = False) -> None:
    """Tell the dashboard change that runs on this thread what it is doing now; a
    command line run has none and this does nothing."""
    steps = _CHANGE_STEPS.get()
    if steps is not None:
        steps.report(text, reused)


def _scan_failed(skill: str, cause: object) -> CliError:
    return CliError(
        KIND_SCAN_FAILED,
        f"'{skill}': {scanner_text(str(cause))}. Nothing was stored; retry",
        retryable=True,
    )


def _scan_input_error(skill: str, cause: object) -> CliError:
    return CliError(KIND_OPERATION_FAILED, f"'{skill}': {cause}")


def _scan_copy(skill: Skill, clone: str, commit: str | None = None) -> ScannedCopy:
    lock_key(clone, skill.name)
    return make_scanned_copy(skill.path, commit=commit)


class _ScanGate:
    """One library skill through the rule scan, the model scan and the owner's
    confirmation into its vetted copy."""

    def __init__(self, skill: Skill, clone: str, copy: ScannedCopy, opts: TargetOptions) -> None:
        self.skill = skill
        self.clone = clone
        self.copy = copy
        self.opts = opts
        self.notes: list[str] = []
        self.repo_url = _repo_url(skill)
        self.hashes = SkillHash("", "", "")
        self.changed = False

    def run(self) -> GateOutcome:
        """A refusal after this call stored a scan result still reports the change (R5a)."""
        outcome = self._run()
        return replace(outcome, changed=outcome.changed or self.changed)

    def _run(self) -> GateOutcome:
        if self.opts.force:
            self.notes.append("--force: no scan was run")
            return self._publish()
        self.hashes = skill_hash(self.copy.path)
        refusal = self._rule_scan()
        if refusal:
            return GateOutcome(error=refusal)
        record, reused = self._model_scan()
        return self._decide(record, reused)

    def _stored(self) -> LockEntry:
        found = load_lock().skills.get(lock_key(self.clone, self.skill.name))
        return found or LockEntry()

    def _rule_reusable(self, record: RuleScanRecord | None) -> bool:
        return rule_scan_reusable(
            record, self.hashes.skill_sha256, RULE_SCANNER_VERSION, self.copy.fingerprint
        )

    def _update(self, change: Callable[[LockEntry], None]) -> None:
        """Change this skill's lock entry in one short locked step (never a scan)."""
        with locked_lock() as lock:
            key = check_key_free(lock, self.clone, self.skill.name)
            entry = lock.skills.setdefault(key, LockEntry())
            if self.repo_url:
                entry.repo_url = self.repo_url
            change(entry)
        self.changed = True

    def _rule_scan(self) -> CliError | None:
        record = self._stored().rule_scan
        sha = self.hashes.skill_sha256
        if self._rule_reusable(record):
            assert record is not None
            passed, output = record.passed, record.output
            self.notes.append("rule-based scan: stored result reused")
        else:
            passed, output = run_rule_scanner(self.copy.path)
            self._update(lambda e: self._store_rule(e, passed, output))
            self.notes.append(f"rule-based scan: {'pass' if passed else 'refused'}")
        if passed:
            return None
        text_id = "rule-" + sha[:12]
        remember_scanned_text(text_id, self.copy.path)
        return CliError(
            KIND_SCAN_BLOCKED,
            f"'{self.skill.name}': the rule-based scanner refused it "
            "(medium severity or higher), skipped",
            hint="\n".join(
                f"rule scanner: {scanner_text(line)}"
                for line in _clip(output, _ERROR_OUTPUT_CHARS).split("\n")
            )
            if output
            else None,
            context={"scanner": "rule", "text_id": text_id},
        )

    def _store_rule(self, entry: LockEntry, passed: bool, output: str) -> None:
        entry.rule_scan = RuleScanRecord(
            self.hashes.skill_sha256,
            passed,
            RULE_SCANNER_VERSION,
            output,
            _now(),
            self.copy.commit,
            self.copy.fingerprint,
        )

    def _reusable(self, record: ModelScanRecord | None) -> bool:
        if record is None:
            return False
        h = self.hashes
        if not model_scan_reusable(
            record, h.skill_sha256, h.prompt_hash, h.version, self.copy.fingerprint
        ):
            return False
        # A copy that lost links never counts as a clean result, whatever is stored.
        return not (scan_forced_incomplete(self.copy) and record.verdict in ("pass", "warn"))

    def _model_scan(self) -> tuple[ModelScanRecord, bool]:
        stored = self._stored().model_scan
        if stored is not None and self._reusable(stored):
            report_step(STEP_SCAN_REUSED, reused=True)
            return stored, True
        h = self.hashes
        endpoint = EU_BASE_URL if self.opts.eu else GLOBAL_BASE_URL
        report_step(f"scanning with a model, {SCAN_COST_TEXT}, sent to {endpoint}")
        verdict, arms = run_model_scan(self.copy.path, self.opts.eu, h)
        verdict, arms = apply_link_rule(verdict, arms, self.copy)

        def store(entry: LockEntry) -> None:
            record_model_scan(
                entry,
                skill_sha256=h.skill_sha256,
                verdict=verdict,
                prompt_hash=h.prompt_hash,
                skilljudge_version=h.version,
                arms=arms,
                fingerprint=self.copy.fingerprint,
                commit=self.copy.commit,
            )

        try:
            self._update(store)
        except ValueError as exc:
            raise ScanToolError(f"the result cannot be stored: {exc}") from exc
        fresh = self._stored().model_scan
        if fresh is None:
            raise ScanToolError("the stored result vanished")
        return fresh, False

    def _decide(self, record: ModelScanRecord, reused: bool) -> GateOutcome:
        verdict = record.verdict
        named = self.opts.confirm_id  # before anything is published, a pass too
        # The snapshot the scanner read, for the owner of a result shown to decide on
        # (R24e): one that waits or is blocked, or another one than the confirmed id.
        if verdict != "pass" or named not in (None, result_id(record)):
            remember_scanned_text(result_id(record), self.copy.path)
        self.notes.append(f"model scan: {verdict}" + (" (stored result reused)" if reused else ""))
        if verdict == "block":
            return GateOutcome(error=self._blocked(record))
        if named is not None and named != result_id(record):
            return GateOutcome(error=self._other_result(record, named))
        if verdict == "pass":
            self.notes += _finding_lines(record.arms) + _note_lines(record.arms)
            return self._publish()
        if record.confirmed_at is None and self.opts.confirm and reused:
            self._confirm_reused(record)
            self.notes.append("confirmed the stored result (--confirm)")
            return self._publish()
        if model_scan_cleared(record):
            self.notes.append(f"confirmed by the owner at {record.confirmed_at}")
            self.notes += _finding_lines(record.arms)
            return self._publish()
        return GateOutcome(
            error=CliError(
                KIND_SCAN_FLAGGED,
                f"'{self.skill.name}': the model scan gave {verdict}; it waits for "
                "the owner's confirmation, skipped",
                hint=self._shown(record),
                action="user",
                context={"verdict": verdict, "result_id": result_id(record)},
            )
        )

    def _shown(self, record: ModelScanRecord) -> str:
        """What the owner is shown for a result that waits: its verdict, its id, its
        findings, and the command, which the program writes on a line of its own."""
        return "\n".join(
            [
                f"verdict: {record.verdict}",
                f"result id: {result_id(record)}",
                *_finding_lines(record.arms),
                *self._how_to_confirm(record),
                ASK_OWNER_LINE,
            ]
        )

    def _how_to_confirm(self, record: ModelScanRecord) -> list[str]:
        argv = repeat_argv(self.skill, self.opts, result_id(record))
        command = render_command(argv)
        if command is not None:
            return [
                "To let it in after reading the findings, the owner runs this command:",
                "  " + command,
            ]
        return [  # Windows, and an argument its shell cannot take safely
            "To let it in after reading the findings, the owner runs skillm with "
            "these arguments (no line that is safe to paste exists here):",
            "  " + json.dumps(argv, ensure_ascii=True),
        ]

    def _other_result(self, record: ModelScanRecord, named: str) -> CliError:
        """R10k: the stored result is not the one the owner confirmed; show it."""
        return CliError(
            KIND_CONFLICT,
            f"'{self.skill.name}': the stored result is not the one named {named} "
            f"(it is {result_id(record)}), so nothing was confirmed; decide again",
            hint=self._shown(record),
            action="user",
            context={"named": named, "result_id": result_id(record)},
        )

    def _blocked(self, record: ModelScanRecord) -> CliError:
        lines = ["verdict: block (an attack; confirming does not apply)"]
        return CliError(
            KIND_SCAN_BLOCKED,
            f"'{self.skill.name}': the model scan found an attack, skipped",
            hint="\n".join(lines + _finding_lines(record.arms)),
            context={"scanner": "model", "verdict": "block"},
        )

    def _confirm_reused(self, record: ModelScanRecord) -> None:
        """R10k: store the confirmation of the very result this run reused."""
        stamp = _now()
        seen = (record.skill_sha256, record.time, record.fingerprint)

        def change(entry: LockEntry) -> None:
            now = entry.model_scan
            if now is None or (now.skill_sha256, now.time, now.fingerprint) != seen:
                raise ValueError("the stored result changed meanwhile; run it again")
            confirm_model_scan(entry, stamp)

        self._update(change)
        problem = _log_change(
            "confirm",
            self.skill.name,
            get_paths().skillm,
            f"{record.verdict} {seen[0]}",
        )
        if problem:
            self.notes.append(problem)

    def _publish(self) -> GateOutcome:
        """R35: the scanned copy becomes the vetted copy, recorded in the lock file in
        one locked step; the install folders then link to it (R7)."""
        sha = self.hashes.skill_sha256 or None
        name = self.skill.name
        with locked_lock() as lock:
            key = check_key_free(lock, self.clone, name)
            entry = lock.skills.setdefault(key, LockEntry())
            path = vetted_path(self.clone, name)
            previous = entry.vetted
            if self._can_keep_vetted(previous, path):
                self._note_left_out(sorted({p for p, _ in self.copy.links}))
                return GateOutcome(target=path, notes=tuple(self.notes))
            vetted = make_vetted_copy(self.copy, self.clone, name)
            if self.repo_url:
                entry.repo_url = self.repo_url
            record_vetted(entry, vetted, self.copy.commit, sha)
        problem = _log_change("vetted_publish", name, vetted.path.parent, vetted.path)
        self._note_left_out(vetted.left_out)
        if problem:
            self.notes.append(problem)
        return GateOutcome(target=vetted.path, notes=tuple(self.notes), changed=True)

    def _can_keep_vetted(self, previous: VettedRecord | None, path: Path) -> bool:
        return (
            not self.changed
            and previous is not None
            and previous.sha256 == self.copy.tree_hash
            and check_vetted_copy(path, previous.sha256) == "ok"
        )

    def _note_left_out(self, paths: list[str]) -> None:
        self.notes += [f"left out of the vetted copy (a link): {path}" for path in paths]


def scan_gate(skill: Skill, opts: TargetOptions, commit: str | None = None) -> GateOutcome:
    """Take one library skill through the scans into its vetted copy (R10 to R10k, R34,
    R35) and say what its install folders link to. The scanned copy comes from `commit`
    of the clone when it is given (a reinstall, R44a), else from the checked-out one.

    Needs the owner's yes (R46) and refuses without it: no scanner runs and nothing
    is written under `--dry-run` or without `--yes`, whatever the caller did before.
    Every failure comes back as `GateOutcome.error`; a failed call stores nothing.
    """
    ctx = run_context()
    if ctx.dry_run or not ctx.yes:
        return GateOutcome(
            error=CliError(
                KIND_CONFIRMATION_REQUIRED,
                f"'{skill.name}': scanning and installing a library skill needs the owner's yes",
                hint=ASK_OWNER_LINE,
                action="user",
            )
        )
    clone = library_repo_name(skill)
    if clone is None:
        return GateOutcome(
            error=CliError(KIND_OPERATION_FAILED, f"'{skill.name}' is not in the library")
        )
    try:
        copy = _scan_copy(skill, clone, commit)
    except CopyError as exc:
        return GateOutcome(error=_scan_input_error(skill.name, exc))
    try:
        with copy:
            return _ScanGate(skill, clone, copy, opts).run()
    except (ScanToolError, SkillHashError, RecursionError) as exc:
        return GateOutcome(error=_scan_failed(skill.name, exc))
    except (CopyError, LockFileError, OSError, ValueError) as exc:
        return GateOutcome(error=_scan_input_error(skill.name, exc))
