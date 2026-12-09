import importlib
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from skillm.backend.discovery import (
    _skill_priority,
    estimate_tokens,
    find_all_by_name,
    skill_repo_name,
)
from skillm.backend.frontmatter import Skill
from skillm.backend.fsutil import _resolve_path
from skillm.backend.paths import (
    AGENT_CONFIGS,
    _agent_global_dir,
    append_action_log,
    get_paths,
    home_short,
    read_action_log,
)
from skillm.core.errors import (
    KIND_CONFLICT,
    KIND_INVALID_INPUT,
    KIND_NOT_FOUND,
    KIND_OPERATION_FAILED,
    KIND_PRECONDITION_FAILED,
    CliError,
)
from skillm.core.output import log

# --- Utilities ---


def find_project_root() -> Path | None:
    cwd = Path.cwd()
    home = get_paths().home
    for parent in [cwd, *cwd.parents]:
        if parent == home:
            return None
        if (parent / ".git").exists():
            return parent
    return None


def _create_junction(link: Path, target: Path) -> bool:
    """Make an NTFS junction with the system call, never through a shell: a skill name
    can hold `&` or `%`, which `cmd` would read as syntax. False where it cannot be."""
    if sys.platform != "win32":
        return False
    try:
        winapi = importlib.import_module("_winapi")
        winapi.CreateJunction(str(target), str(link))
    except (ImportError, AttributeError, OSError):
        return False
    return True


def _create_link(link: Path, target: Path) -> None:
    """Create a directory link: symlink on Unix, junction on Windows, copy as fallback."""
    # Try symlink first (works everywhere if permissions allow)
    try:
        link.symlink_to(target, target_is_directory=True)
        return
    except OSError:
        pass
    # On Windows, fall back to an NTFS junction (no admin required)
    if _create_junction(link, target):
        return
    # Fallback: copy directory (loses live-edit)
    shutil.copytree(target, link)
    log.warning(f"Copied (no symlink/junction support): {home_short(link)}")


def _is_link(path: Path) -> bool:
    """Check if path is a symlink or junction."""
    return path.is_symlink() or os.path.isjunction(path)


def _remove_link(link: Path) -> None:
    """Remove a symlink, junction, or copied directory."""
    if link.is_symlink():
        link.unlink()
    elif os.path.isjunction(link):
        os.rmdir(link)  # a junction goes without touching what it points to
    elif link.is_dir():
        shutil.rmtree(link)
    elif link.is_file():
        link.unlink()


# --- Commands: Install / Uninstall ---


def resolve_skill(name: str, from_repo: str | None) -> Skill | CliError:
    """Resolve a skill name to one skill by the shared-name rule (R3, R3a, R3b).

    A name no skill has, or a shared name given without `--from`, is returned as a
    CliError that names the way out; the caller skips that skill and goes on.
    """
    all_matches = find_all_by_name(name)
    if not all_matches:
        return CliError(
            KIND_NOT_FOUND,
            f"'{name}' not found. Run 'skillm list' to see available.",
            next_argv=["skillm", "list"],
        )

    if from_repo:
        filtered = [s for s in all_matches if skill_repo_name(s) == from_repo]
        if not filtered:
            repos = [skill_repo_name(s) for s in all_matches]
            return CliError(
                KIND_NOT_FOUND,
                f"'{name}' not found in '{from_repo}'. Available in: {', '.join(repos)}",
            )
        return min(filtered, key=_skill_priority)

    if len(all_matches) > 1:
        return _shared_name_error(name, all_matches)
    return all_matches[0]


def _shared_name_error(name: str, matches: list[Skill]) -> CliError:
    """The R3a refusal: one line per candidate with its top folder."""
    lines: list[str] = []
    candidates: list[dict[str, object]] = []
    for s in sorted(matches, key=_skill_priority):
        _, active = estimate_tokens(s)
        lines.append(
            f"--from {skill_repo_name(s)}  ({s.origin}, ~{active} active "
            f"tokens, {home_short(s.path)})"
        )
        candidates.append({"from": skill_repo_name(s), "origin": s.origin, "path": str(s.path)})
    return CliError(
        KIND_CONFLICT,
        f"'{name}' is shared by {len(matches)} skills, skipped. "
        "Use --from <top folder> to pick one.",
        hint="\n".join(lines),
        context={"candidates": candidates},
    )


@dataclass(frozen=True)
class TargetOptions:
    """What `prepare_target` and the scan gate need from the command line."""

    force: bool = False  # skip both scans (R10, R10b)
    confirm: bool = False  # --confirm[=ID]: confirm a stored flagged result this run reuses
    confirm_id: str | None = None  # --confirm=ID: only the stored result with this id
    eu: bool = False  # --eu: the model scan goes to OpenRouter's EU endpoint (R10e)
    command: str = "install"  # the command a printed `--confirm --yes` repeats
    repeat_flags: tuple[str, ...] = ()  # the flags of this run the repeat carries


# Harness folders `install` never writes: Claude Code is written by default when
# its folder exists, Codex reads the shared folder instead (R5a, R6a).
_DEFAULT_AGENTS = frozenset({"claude-code", "codex"})


def extra_agent_names() -> list[str]:
    """The harnesses `--agent` accepts: the table minus the ones written by default
    or never (R6a)."""
    return sorted(set(AGENT_CONFIGS) - _DEFAULT_AGENTS)


@dataclass(frozen=True)
class InstallScope:
    """The install folders one call writes, global or of the project root."""

    label: str  # "global" or "project"
    folders: list[Path]


def resolve_scope(
    *, project: bool, agent: str | None = None, for_install: bool = True
) -> InstallScope | CliError:
    """The install folders of the scope (R5, R6, R6a, R9, D103).

    Global: the shared folder, and the Claude Code folder when its parent exists
    (always for `uninstall`, which only reads what is there). Project: the project
    root's `.agents/skills` and `.claude/skills`. `agent` adds one more harness.
    """
    if agent is not None and agent not in extra_agent_names():
        return CliError(
            KIND_INVALID_INPUT,
            f"--agent '{agent}' is not accepted: claude-code and the shared folder "
            "are written by default, and codex is never written (R5a)",
            hint=f"Accepted: {', '.join(extra_agent_names())}",
        )
    paths = get_paths()
    if project:
        root = find_project_root()
        if root is None:
            return CliError(
                KIND_PRECONDITION_FAILED,
                "--project needs a project root: no folder with .git at or above "
                "the working directory (the home folder never counts)",
                hint="Run it inside a git repository, or drop --project for global",
            )
        claude, shared = root / ".claude" / "skills", root / ".agents" / "skills"
        use_claude = True
        extra = root / AGENT_CONFIGS[agent] if agent else None
    else:
        claude, shared = paths.claude_skills, paths.shared_skills
        use_claude = paths.claude_config.is_dir() or not for_install
        extra = _agent_global_dir(agent) if agent else None
    folders = ([claude] if use_claude else []) + [shared] + ([extra] if extra else [])
    return InstallScope("project" if project else "global", folders)


# Per-folder outcomes. Only `failed` is a failure; `not_a_link` is a warning (R8, R9).
LINK_INSTALLED = "installed"
LINK_COPIED = "copied"
LINK_ALREADY = "already_installed"
LINK_WOULD_INSTALL = "would_install"
LINK_REPLACED = "replaced"
LINK_WOULD_REPLACE = "would_replace"
LINK_FAILED = "failed"
LINK_REMOVED = "removed"
LINK_WOULD_REMOVE = "would_remove"
LINK_ABSENT = "absent"
LINK_NOT_A_LINK = "not_a_link"
LINK_STATUSES = (
    LINK_INSTALLED,
    LINK_COPIED,
    LINK_ALREADY,
    LINK_WOULD_INSTALL,
    LINK_REPLACED,
    LINK_WOULD_REPLACE,
    LINK_FAILED,
    LINK_REMOVED,
    LINK_WOULD_REMOVE,
    LINK_ABSENT,
    LINK_NOT_A_LINK,
)
_LINK_FAILURE_KINDS = {LINK_FAILED: KIND_OPERATION_FAILED}


@dataclass(frozen=True)
class LinkResult:
    """What one install folder got for one skill."""

    folder: Path
    path: Path
    status: str
    message: str = ""

    @property
    def changed(self) -> bool:
        return self.status in (LINK_INSTALLED, LINK_COPIED, LINK_REPLACED, LINK_REMOVED)

    def as_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "folder": str(self.folder),
            "path": str(self.path),
            "status": self.status,
        }
        if self.message:
            data["message"] = self.message
        return data


@dataclass
class SkillResult:
    """What one named skill got: a skill-level error, or one result per folder."""

    skill: str
    target: Path | None = None
    error: CliError | None = None
    links: list[LinkResult] = field(default_factory=list)
    unshelved_from: str | None = None  # the topic a global install took it off (R11d)
    notes: list[str] = field(default_factory=list)  # scan results, left-out links
    kept_links: list[str] = field(default_factory=list)  # R52: links added in sources
    mutated: bool = False
    confirmation_item: str | None = None
    release_targets: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(
            self.mutated
            or self.unshelved_from
            or self.kept_links
            or any(link.changed for link in self.links)
        )

    @property
    def failure(self) -> CliError | None:
        """Why this skill counts as failed for the exit rule (R10a), else None."""
        if self.error:
            return self.error
        for link in self.links:
            kind = _LINK_FAILURE_KINDS.get(link.status)
            if kind:
                return CliError(kind, link.message)
        return None

    def as_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "skill": self.skill,
            "ok": self.failure is None,
            "links": [link.as_dict() for link in self.links],
        }
        if self.target is not None:
            data["target"] = str(self.target)
        if self.unshelved_from is not None:
            data["unshelved_from"] = self.unshelved_from
        if self.notes:
            data["notes"] = list(self.notes)
        if self.kept_links:
            data["kept_links"] = list(self.kept_links)
        failure = self.failure
        if failure:
            error: dict[str, object] = {
                "kind": failure.kind,
                "message": failure.message,
            }
            if failure.hint:
                error["hint"] = failure.hint
            data["error"] = error
        return data


def _log_change(action: str, skill: str, folder: Path, target: Path | str) -> str | None:
    """Append the R26a line; the problem text when it cannot be written."""
    try:
        append_action_log(action, skill, os.path.abspath(folder), target)
    except OSError as err:
        return (
            f"{action} of '{skill}' in {home_short(folder)} was made but the action "
            f"log cannot be written: {err.strerror or err}"
        )
    return None


def _replace_link(link: Path, target: Path) -> None:
    """Swap the link `link` for one to `target`: the new link is made beside it and
    renamed over it, so the name never goes missing (R8). A copy or a junction cannot
    be renamed over a link; then the old link goes first."""
    temp = link.with_name(f".{link.name}.skillm-{os.getpid()}")
    if _is_link(temp):
        _remove_link(temp)
    _create_link(temp, target)
    try:
        os.replace(temp, link)
        return
    except OSError:
        pass
    try:
        _remove_link(link)
        os.replace(temp, link)
    except (OSError, subprocess.CalledProcessError):
        if os.path.lexists(temp):
            _remove_link(temp)
        raise


def _link_one(
    name: str, target: Path, folder: Path, dry_run: bool, action: str = "install"
) -> LinkResult:
    """Link `target` as `name` in `folder` (R7, R8): a link to another folder, or a
    broken one, is replaced; a real folder or file is left alone with a warning."""
    link = folder / name
    old = _resolve_path(link) if _is_link(link) else None
    if old is not None and old == _resolve_path(target):
        return LinkResult(folder, link, LINK_ALREADY)
    if old is None and os.path.lexists(link):
        message = f"{home_short(link)} is not a link, skipping"
        return LinkResult(folder, link, LINK_NOT_A_LINK, message)
    was = f"was a link to {home_short(old)}" if old is not None else ""
    if dry_run:
        return LinkResult(
            folder, link, LINK_WOULD_INSTALL if old is None else LINK_WOULD_REPLACE, was
        )
    try:
        folder.mkdir(parents=True, exist_ok=True)
        (_create_link if old is None else _replace_link)(link, target)
    except (OSError, subprocess.CalledProcessError) as err:
        detail = getattr(err, "strerror", None) or err
        message = f"cannot link {home_short(link)}: {detail}"
        return LinkResult(folder, link, LINK_FAILED, message)
    problem = _log_change(action, name, folder, target)
    if problem:
        return LinkResult(folder, link, LINK_FAILED, problem)
    if not _is_link(link):
        return LinkResult(folder, link, LINK_COPIED, was)
    return LinkResult(folder, link, LINK_INSTALLED if old is None else LINK_REPLACED, was)


def install_into_folders(
    name: str,
    target: Path,
    folders: Sequence[Path],
    *,
    dry_run: bool = False,
    action: str = "install",
) -> list[LinkResult]:
    """Link `target` as `name` into every folder; one result per folder.

    Idempotent (R8): a link to the same folder is `already_installed`; a link to
    another folder, or a broken one, is `replaced` atomically; a real folder or file
    is `not_a_link`, left alone, a warning and no failure. A link that cannot be
    made becomes a copy and the result says `copied` (R7). Every link made is logged
    (R26a) under `action` (`shelve` for the shelf link folder). With `dry_run` nothing
    is written.
    """
    return [_link_one(name, target, folder, dry_run, action) for folder in folders]


def _link_text(link: Path) -> str:
    """Where a link points, as the action log's target."""
    try:
        return os.readlink(link)
    except OSError:
        return str(link)


def _unlink_one(name: str, folder: Path, dry_run: bool, action: str = "uninstall") -> LinkResult:
    link = folder / name
    if not os.path.lexists(link):
        return LinkResult(folder, link, LINK_ABSENT)
    if not _is_link(link):
        message = f"{home_short(link)} is not a link, skipping"
        return LinkResult(folder, link, LINK_NOT_A_LINK, message)
    if dry_run:
        return LinkResult(folder, link, LINK_WOULD_REMOVE)
    target = _link_text(link)
    try:
        _remove_link(link)
    except (OSError, subprocess.CalledProcessError) as err:
        detail = getattr(err, "strerror", None) or err
        message = f"cannot remove {home_short(link)}: {detail}"
        return LinkResult(folder, link, LINK_FAILED, message)
    problem = _log_change(action, name, folder, target)
    if problem:
        return LinkResult(folder, link, LINK_FAILED, problem)
    return LinkResult(folder, link, LINK_REMOVED)


def uninstall_from_folders(
    name: str,
    folders: Sequence[Path],
    *,
    dry_run: bool = False,
    action: str = "uninstall",
) -> list[LinkResult]:
    """Remove the links named `name` from every folder; one result per folder (R9).

    A real folder or file with that name is left alone (`not_a_link`); a folder
    without the name is `absent`. Every link removed is logged (R26a) under `action`
    (`unshelve` for the shelf link folder).
    """
    return [_unlink_one(name, folder, dry_run, action) for folder in folders]


_LINK_TEXT = {
    LINK_INSTALLED: "installed",
    LINK_COPIED: "installed as a copy (no link support here)",
    LINK_ALREADY: "already installed",
    LINK_WOULD_INSTALL: "would install",
    LINK_REPLACED: "replaced a link to another folder",
    LINK_WOULD_REPLACE: "would replace a link to another folder",
    LINK_FAILED: "failed",
    LINK_REMOVED: "removed",
    LINK_WOULD_REMOVE: "would remove",
    LINK_NOT_A_LINK: "not a link, skipping",
}


def _link_lines(result: SkillResult) -> list[str]:
    lines = []
    for link in result.links:
        text = _LINK_TEXT.get(link.status)
        if text:  # `absent` is data for --json, no line for a person
            lines.append(f"{result.skill}: {home_short(link.folder)} {text}")
    return lines


# --- Commands: remove ---


def _logged_install_folders() -> tuple[list[Path], list[str]]:
    """Install folders the action log recorded (R26a), project ones included (F4).

    A missing log is fine; one that exists but cannot be read is reported, since
    the check would otherwise miss the projects it names.
    """
    try:
        records = read_action_log()
    except OSError as err:
        log_file = get_paths().action_log
        return [], [f"  cannot read the action log {home_short(log_file)}: {err.strerror}"]
    folders: list[Path] = []
    for record in records:
        folder = record.get("folder")
        if record.get("action") == "install" and isinstance(folder, str) and os.path.isabs(folder):
            folders.append(Path(os.path.normpath(folder)))
    return folders, []


def _install_folders_to_check() -> tuple[list[Path], list[str]]:
    """Every folder whose links can reach a skill, and the problems met finding them:
    the global install folders, the shelf link folder, the current project's install
    folders and every project install folder in the action log (F3, F4). A folder
    that does not exist is still returned; reading it decides."""
    paths = get_paths()
    found = [paths.claude_skills, paths.shared_skills, paths.shelf_links]
    root = find_project_root()
    if root:
        found += [root / ".claude" / "skills", root / ".agents" / "skills"]
    logged, problems = _logged_install_folders()
    unique = dict.fromkeys(Path(os.path.normpath(f)) for f in found + logged)
    return list(unique), problems
