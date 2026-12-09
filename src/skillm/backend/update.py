import hashlib
import os
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from skillm.backend.copies import make_scanned_copy
from skillm.backend.discovery import _skill_priority
from skillm.backend.frontmatter import Skill, safe_folder_name
from skillm.backend.fsutil import GIT_DEADLINE_SECONDS, CopyError, _is_git_name, lock_key
from skillm.backend.git import _Deadline, _git_env, _git_out
from skillm.backend.library import skills_in_folder
from skillm.backend.links import SkillResult, TargetOptions, _log_change
from skillm.backend.lock import LockFileError, VettedRecord, load_lock
from skillm.backend.paths import get_paths
from skillm.backend.scan.gate import _stored_need, scan_gate, scan_preview
from skillm.backend.scan.rule import SkillHashError, skill_hash
from skillm.backend.snapshot import ScannedCopy, _check_git_metadata, _resolve_commit
from skillm.backend.tools import find_tool
from skillm.backend.vetted import vetted_path
from skillm.core.errors import (
    KIND_INVALID_INPUT,
    KIND_NOT_FOUND,
    KIND_OPERATION_FAILED,
    KIND_PRECONDITION_FAILED,
    CliError,
)
from skillm.core.output import log, preview_fields, require_yes, scanner_text

# --- Update (R31 to R31c) ---
# `update_libraries` and the pieces under it take plain values, so a page or
# a script can call them. A fetch moves only the clone's remote refs; the clone's own
# branch moves (`reset --hard`) only after the owner's yes, and a vetted copy changes
# only through the scan gate, so what an agent loads never changes before a scan.

FETCH_TIMEOUT_SECONDS = 600.0
_FILES_SHOWN = 20
# What a clone's own git config may hold during `fetch` or `reset --hard`: only the
# keys git itself writes for a plain clone (`git clone`, `--depth 1`, `fetch`,
# `branch --set-upstream-to`, `init --object-format` or `--ref-format`). Any other key
# is refused, so a setting that runs a program, adds an include or sends git to another
# place never has to be named on a list.
_UPDATE_CONFIG_KEYS = frozenset(
    {
        "core.repositoryformatversion",
        "core.filemode",
        "core.bare",
        "core.logallrefupdates",
        "core.ignorecase",
        "core.precomposeunicode",
        "core.symlinks",
        "extensions.objectformat",
        "extensions.refstorage",
    }
)
_UPDATE_CONFIG_SECTIONS = re.compile(
    r"^(remote\..+\.(url|fetch)|branch\..+\.(remote|merge))$", re.DOTALL
)

SKILL_UNCHANGED = "unchanged"
SKILL_CHANGED = "changed"
SKILL_UNKNOWN = "unknown"  # not comparable with the upstream files yet
SKILL_REPLACED = "replaced"
SKILL_KEPT = "kept"  # the old vetted copy stays: the new files did not pass
SKILL_GONE = "gone"
SKILL_FAILED = "failed"

CLONE_UP_TO_DATE = "up_to_date"
CLONE_MOVED = "moved"
CLONE_WOULD_MOVE = "would_move"
CLONE_FAILED = "failed"


@dataclass
class SkillUpdate:
    """What `update` found or did for one installed or shelved skill of a clone."""

    skill: str
    status: str
    files: list[str] = field(default_factory=list)  # changed files, from the survey
    notes: list[str] = field(default_factory=list)
    error: CliError | None = None
    # For the refusal without `--yes` (R46): whether the new files need a paid model
    # scan, and why, from the stored result alone.
    paid: bool = True
    need: str = "needs a paid model scan"
    compare_problem: CliError | None = None

    def as_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "skill": self.skill,
            "status": self.status,
            "changed_files": self.files,
            "notes": self.notes,
        }
        if self.error:
            data["error"] = {"kind": self.error.kind, "message": self.error.message}
        return data


@dataclass
class CloneUpdate:
    """What `update` found or did for one library clone."""

    name: str
    path: Path
    status: str = CLONE_UP_TO_DATE
    head: str = ""  # the commit the clone is at
    upstream: str = ""  # the commit the fetch brought it to
    error: CliError | None = None
    skills: list[SkillUpdate] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return self.status == CLONE_MOVED or any(s.status == SKILL_REPLACED for s in self.skills)

    def as_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "clone": self.name,
            "status": self.status,
            "from": self.head,
            "to": self.upstream,
            "skills": [s.as_dict() for s in self.skills],
        }
        if self.error:
            data["error"] = {"kind": self.error.kind, "message": self.error.message}
        return data

    def to_move(self) -> bool:
        return bool(self.head and self.upstream and self.head != self.upstream)


def _tree_digest(root: Path) -> dict[str, str]:
    """Every file and link below `root` by relative path, with a digest of its bytes
    or its link text; nothing is followed."""
    found: dict[str, str] = {}
    for top, dirs, files in os.walk(root, followlinks=False):
        dirs.sort()
        links = [d for d in dirs if os.path.islink(os.path.join(top, d))]
        for name in sorted(files + links):
            path = os.path.join(top, name)
            rel = os.path.relpath(path, root)
            if os.path.islink(path):
                found[rel] = "link:" + os.readlink(path)
                continue
            digest = hashlib.sha256()
            with open(path, "rb") as handle:
                for chunk in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(chunk)
            found[rel] = digest.hexdigest()
    return found


def changed_files(old: Path, new: Path) -> list[str]:
    """The files that differ between two folders, added, removed or changed."""
    before, after = _tree_digest(old), _tree_digest(new)
    return [rel for rel in sorted(before | after) if before.get(rel) != after.get(rel)]


def _update_config_allowed(key: str) -> bool:
    key = key.lower()
    return key in _UPDATE_CONFIG_KEYS or bool(_UPDATE_CONFIG_SECTIONS.match(key))


def _check_update_config(clone: Path, deadline: _Deadline) -> None:
    """Refuse a clone whose own git config holds a key a plain clone does not have, so
    nothing `fetch` or `reset --hard` would act on can come from it (R31)."""
    listing = _git_out(clone, ("config", "--local", "--list", "-z", "--no-includes"), deadline)
    for record in listing.split(b"\0"):
        key = record.split(b"\n", 1)[0].decode("utf-8", "replace")
        if key and not _update_config_allowed(key):
            raise CopyError(
                f"{clone / '.git' / 'config'} sets {key}, which a plain clone does not "
                "have, so the clone is refused"
            )


def _fetch_env() -> dict[str, str]:
    """The git environment of every call, plus the owner's own ssh command."""
    env = _git_env()
    for key in ("GIT_SSH", "GIT_SSH_COMMAND"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def fetch_git_update(clone: Path) -> tuple[bool, str]:
    """Fetch the clone's remote (R31): returns (ok, error text). Tests replace it.

    https and ssh only, no hook, no submodule, no tag, no prompt, and a time limit that
    kills the whole process group. A shallow clone stays shallow.
    """
    git = find_tool("git")  # never one in the current directory
    if git is None:
        return False, "git was not found in PATH"
    args = [git, "-c", "protocol.allow=never", "-c", "protocol.https.allow=always"]
    args += ["-c", "protocol.ssh.allow=always", "-c", "protocol.file.allow=never"]
    args += ["-c", "protocol.ext.allow=never", "-c", f"core.hooksPath={os.devnull}"]
    args += ["-c", "core.fsmonitor=false", "-c", "gc.auto=0"]
    args += ["-c", "maintenance.auto=false", "-C", str(clone)]
    args += ["fetch", "--no-tags", "--no-recurse-submodules"]
    if os.path.lexists(clone / ".git" / "shallow"):
        args.append("--depth=1")
    deadline = _Deadline(FETCH_TIMEOUT_SECONDS)
    try:
        proc = subprocess.Popen(
            args,
            env=_fetch_env(),
            start_new_session=os.name == "posix",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        deadline.cancel()
        return False, f"cannot run git: {exc}"
    deadline.watch(proc)
    try:
        _, err = proc.communicate()
    finally:
        deadline.cancel()
    if deadline.expired:
        return (
            False,
            f"git fetch did not finish within {FETCH_TIMEOUT_SECONDS:g} seconds",
        )
    return proc.returncode == 0, err.decode("utf-8", "replace").strip()[:300]


def _clone_problem(name: str) -> CliError | None:
    """Why the library folder `name` is no clone `update` may work on, else None."""
    if not safe_folder_name(name) or _is_git_name(name):
        return CliError(KIND_INVALID_INPUT, f"'{name}' is not a library folder name")
    path = get_paths().library / name
    if not os.path.lexists(path):
        return CliError(
            KIND_NOT_FOUND,
            f"'{name}' not found in the library",
            hint="`skillm list` shows the skills and their clones",
        )
    if path.is_symlink() or not path.is_dir() or not (path / ".git").is_dir():
        return CliError(
            KIND_PRECONDITION_FAILED,
            f"'{name}' is not a git clone, so it has no upstream to update from",
        )
    return None


def update_targets(repo: str | None) -> list[str] | CliError:
    """The clones one `update` works on: the named one, else every git clone."""
    if repo is not None:
        return _clone_problem(repo) or [repo]
    library = get_paths().library
    try:
        names = sorted(e.name for e in library.iterdir()) if library.is_dir() else []
    except OSError as err:
        return CliError(KIND_OPERATION_FAILED, f"cannot read the library: {err}")
    return [n for n in names if _clone_problem(n) is None]


def _inspect_clone(name: str) -> CloneUpdate:
    """Fetch one clone and find the commit it would move to; a failure is named and
    leaves the clone as it was (R31a)."""
    clone = CloneUpdate(name, get_paths().library / name)

    def fail_with(text: str) -> CloneUpdate:
        clone.status = CLONE_FAILED
        clone.error = CliError(
            KIND_OPERATION_FAILED, f"{name}: {scanner_text(text)}; it was not changed"
        )
        return clone

    deadline = _Deadline(GIT_DEADLINE_SECONDS)
    try:
        _check_git_metadata(clone.path, deadline)
        _check_update_config(clone.path, deadline)
        clone.head = _resolve_commit(clone.path, None, deadline)
    except (CopyError, OSError) as exc:
        return fail_with(f"cannot read the clone: {exc}")
    finally:
        deadline.cancel()
    ok, error = fetch_git_update(clone.path)
    if not ok:
        return fail_with(f"git fetch failed: {error}")
    deadline = _Deadline(GIT_DEADLINE_SECONDS)
    try:
        clone.upstream = _upstream_commit(clone.path, deadline)
    except CopyError as exc:
        return fail_with(str(exc))
    finally:
        deadline.cancel()
    return clone


def _upstream_commit(clone: Path, deadline: _Deadline) -> str:
    """The commit the clone's branch follows, else the remote's default branch."""
    try:
        return _resolve_commit(clone, "@{upstream}", deadline)
    except CopyError:
        pass
    try:
        return _resolve_commit(clone, "refs/remotes/origin/HEAD", deadline)
    except CopyError:
        raise CopyError("the clone has no upstream branch to move to") from None


def _skill_in_clone(clone: Path, name: str) -> Skill | None:
    found = [s for s in skills_in_folder(clone) if s.name == name]
    return min(found, key=_skill_priority) if found else None


def _differs(record: VettedRecord, copy: ScannedCopy) -> bool:
    """The hash rule (R32b): the vetted copy and a scanned copy differ when their
    `skilljudge hash` differs; a copy made with `--force` has no such hash, so skillm's
    own folder hash decides."""
    if record.skill_sha256 is None:
        return copy.tree_hash != record.sha256
    return skill_hash(copy.path).skill_sha256 != record.skill_sha256


def _compare_vetted(
    clone: str, skill: Skill, record: VettedRecord, commit: str | None
) -> tuple[bool, list[str], str]:
    """(changed, changed files, scan fingerprint of the files) of a vetted copy against
    the clone's files at `commit` (the checked-out one when None)."""
    with make_scanned_copy(skill.path, commit=commit) as copy:
        if not _differs(record, copy):
            return False, [], copy.fingerprint
        files = changed_files(vetted_path(clone, skill.name), copy.path)
        return True, files, copy.fingerprint


def _upstream_need(clone: str, name: str, fingerprint: str) -> tuple[bool, str]:
    """(paid scan needed, why) for the upstream files of a changed skill, from the
    stored result alone (R46, R32c); a lock file that cannot be read counts as paid."""
    try:
        entry = load_lock().skills.get(lock_key(clone, name))
    except LockFileError:
        return True, "needs a paid model scan"
    return _stored_need(entry.model_scan if entry else None, fingerprint)


def _survey_skill(clone: CloneUpdate, name: str, record: VettedRecord) -> SkillUpdate:
    """Compare one vetted skill with the upstream files, without moving anything."""
    skill = _skill_in_clone(clone.path, name)
    if skill is None:
        return SkillUpdate(name, SKILL_GONE, notes=["not in the clone's files"])
    try:
        changed, files, fingerprint = _compare_vetted(clone.name, skill, record, clone.upstream)
    except (CopyError, SkillHashError, OSError) as exc:
        note = f"cannot compare with the upstream files yet: {scanner_text(str(exc))}"
        return SkillUpdate(
            name, SKILL_UNKNOWN, notes=[note], compare_problem=_compare_problem(clone, name, exc)
        )
    if not changed:
        return SkillUpdate(name, SKILL_UNCHANGED, files)
    paid, need = _upstream_need(clone.name, name, fingerprint)
    return SkillUpdate(name, SKILL_CHANGED, files, paid=paid, need=need)


def _vetted_records(clone: str) -> list[tuple[str, VettedRecord]]:
    """The installed or shelved skills of a clone: those with a vetted copy (D78)."""
    return [
        (key.partition("/")[2], entry.vetted)
        for key, entry in sorted(load_lock().skills.items())
        if key.partition("/")[0] == clone and entry.vetted is not None
    ]


def survey_clone(clone: CloneUpdate) -> None:
    """Fill `clone.skills` with the comparison of every vetted copy (R31, R31a)."""
    try:
        records = _vetted_records(clone.name)
    except LockFileError as exc:
        clone.status = CLONE_FAILED
        clone.error = CliError(KIND_OPERATION_FAILED, f"{clone.name}: {exc}")
        return
    clone.skills = [_survey_skill(clone, name, rec) for name, rec in records]


def _move_clone(clone: CloneUpdate) -> CliError | None:
    """Move the clone's branch and files to the upstream commit (R31)."""
    deadline = _Deadline(GIT_DEADLINE_SECONDS)
    try:
        _git_out(clone.path, ("reset", "--hard", "--quiet", clone.upstream), deadline)
    except CopyError as exc:
        return CliError(
            KIND_OPERATION_FAILED,
            f"{clone.name}: cannot move to {clone.upstream[:12]}: {scanner_text(str(exc))}",
        )
    finally:
        deadline.cancel()
    problem = _log_change(
        "update", clone.name, get_paths().library, f"{clone.head} {clone.upstream}"
    )
    if problem:
        log.warning(problem)
    return None


def _compare_problem(clone: CloneUpdate, skill: str, error: Exception) -> CliError:
    return CliError(
        KIND_OPERATION_FAILED, f"{clone.name}/{skill}: cannot compare: {scanner_text(str(error))}"
    )


def _refresh_skill(clone: CloneUpdate, item: SkillUpdate, opts: TargetOptions) -> None:
    """After the move: compare the vetted copy with the clone's files and, when they
    differ, take the new files through the scan gate; the old copy stays unless the
    gate publishes (R31)."""
    skill = _skill_in_clone(clone.path, item.skill)
    if skill is None:
        item.status = SKILL_GONE
        item.notes.append("no longer in the clone; its old vetted copy stays")
        return
    try:
        record = load_lock().skills[lock_key(clone.name, skill.name)].vetted
        if record is None:
            raise KeyError(skill.name)
        changed, files, _ = _compare_vetted(clone.name, skill, record, None)
    except (CopyError, SkillHashError, LockFileError, OSError, KeyError) as exc:
        item.status = SKILL_FAILED
        item.error = _compare_problem(clone, item.skill, exc)
        return
    item.files = files
    if not changed:
        item.status = SKILL_UNCHANGED
        return
    _publish_refresh(clone, item, skill, opts)


def _publish_refresh(
    clone: CloneUpdate, item: SkillUpdate, skill: Skill, opts: TargetOptions
) -> None:
    outcome = scan_gate(skill, opts)
    item.notes += list(outcome.notes)
    if outcome.error or outcome.target is None:
        item.status = SKILL_KEPT
        item.error = outcome.error or CliError(
            KIND_OPERATION_FAILED, f"'{item.skill}' could not be scanned"
        )
        return
    item.status = SKILL_REPLACED
    problem = _log_change("update", item.skill, outcome.target.parent, outcome.target)
    if problem:
        item.notes.append(problem)


def _update_scans(clones: list[CloneUpdate]) -> list[tuple[CloneUpdate, SkillUpdate]]:
    return [(c, s) for c in clones for s in c.skills if s.status in (SKILL_CHANGED, SKILL_UNKNOWN)]


def _update_gate_items(
    changed: list[tuple[CloneUpdate, SkillUpdate]], opts: TargetOptions
) -> list[str]:
    return [
        f"{s.skill} (from {c.name}): {len(s.files)} file(s) changed"
        + ("" if opts.force else f", {s.need}")
        for c, s in changed
    ]


def update_preview(clones: list[CloneUpdate], opts: TargetOptions) -> dict[str, object]:
    targets = [f"{c.name}: move to {c.upstream}" for c in clones if c.to_move()]
    return preview_fields(targets, _update_gate_items(_update_scans(clones), opts))


def _update_yes(clones: list[CloneUpdate], opts: TargetOptions) -> None:
    """R46: obtain approval before moving clones with skills to scan."""
    changed = _update_scans(clones)
    if not changed:
        return
    paid = sum(1 for _, s in changed if s.paid)
    note = (
        f"{paid} of {len(changed)} skill(s) need a paid model scan (OpenRouter, the owner's key)"
        if not opts.force
        else "--force: no scan, the new files are taken as they are"
    )
    require_yes("update", note, _update_gate_items(changed, opts))


def _preview_clone(clone: CloneUpdate, opts: TargetOptions) -> None:
    if clone.to_move():
        clone.status = CLONE_WOULD_MOVE
        return
    for item in clone.skills:
        if item.status not in (SKILL_CHANGED, SKILL_UNKNOWN):
            continue
        if item.compare_problem:
            item.status, item.error = SKILL_FAILED, item.compare_problem
            continue
        skill = _skill_in_clone(clone.path, item.skill)
        if skill is not None and (problem := scan_preview(skill, opts, check=True).error):
            item.status, item.error = SKILL_KEPT, problem


def update_libraries(
    names: Sequence[str], opts: TargetOptions, *, dry_run: bool
) -> list[CloneUpdate]:
    """Fetch every named clone, compare its vetted copies with the upstream files and,
    unless `dry_run`, move it and take changed skills through the scan gate (R31 to
    R31c). A clone whose fetch fails is named and left as it was."""
    clones = [_inspect_clone(name) for name in names]
    for clone in clones:
        if clone.error is None:
            survey_clone(clone)
    live = [c for c in clones if c.error is None]
    if dry_run:
        for clone in live:
            _preview_clone(clone, opts)
        return clones
    _update_yes(live, opts)
    for clone in live:
        _finish_clone(clone, opts)
    return clones


def _finish_clone(clone: CloneUpdate, opts: TargetOptions) -> None:
    if clone.to_move():
        problem = _move_clone(clone)
        if problem:
            clone.status, clone.error = CLONE_FAILED, problem
            return
        clone.status = CLONE_MOVED
    for item in clone.skills:
        if item.status in (SKILL_CHANGED, SKILL_UNKNOWN):
            _refresh_skill(clone, item, opts)


def _clone_lines(clone: CloneUpdate) -> list[str]:
    short = f"{clone.head[:12]} -> {clone.upstream[:12]}"
    head = {
        CLONE_UP_TO_DATE: f"{clone.name}: up to date ({clone.head[:12]})",
        CLONE_MOVED: f"{clone.name}: moved {short}",
        CLONE_WOULD_MOVE: f"{clone.name}: would move {short}",
        CLONE_FAILED: f"{clone.name}: failed",
    }[clone.status]
    lines = [head]
    for item in clone.skills:
        if item.status == SKILL_UNCHANGED:
            continue
        shown = ", ".join(item.files[:_FILES_SHOWN])
        more = len(item.files) - _FILES_SHOWN
        if more > 0:
            shown += f", and {more} more"
        detail = f" ({shown})" if shown else ""
        lines.append(f"  {item.skill}: {item.status}{detail}")
        lines += [f"    {note}" for note in item.notes]
        if item.error and item.error.hint:
            lines += [f"    {line}" for line in item.error.hint.splitlines()]
    return lines


def _update_failures(clones: list[CloneUpdate]) -> list[SkillResult]:
    results: list[SkillResult] = []
    for clone in clones:
        if clone.error:
            results.append(SkillResult(clone.name, error=clone.error))
        for item in clone.skills:
            results.append(SkillResult(f"{clone.name}/{item.skill}", error=item.error))
    return results
