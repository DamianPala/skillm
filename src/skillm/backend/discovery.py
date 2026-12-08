import os
import re
import subprocess
from pathlib import Path

from skillm.backend.frontmatter import FRONTMATTER_MAX_BYTES
from skillm.backend.frontmatter import SOURCE_PROJECT
from skillm.backend.frontmatter import Skill
from skillm.backend.frontmatter import parse_frontmatter
from skillm.backend.frontmatter import safe_folder_name
from skillm.backend.frontmatter import unquote
from skillm.backend.fsutil import CopyError
from skillm.backend.fsutil import _is_git_name
from skillm.backend.fsutil import _real
from skillm.backend.git import _git_args
from skillm.backend.git import _git_env
from skillm.backend.paths import CHARS_PER_TOKEN
from skillm.backend.paths import ESTIMATE_READ_MAX
from skillm.backend.paths import HELPER_DIRS
from skillm.backend.paths import IGNORED_DIRS
from skillm.backend.paths import get_paths
from skillm.backend.trash import link_free_problem
from skillm.core.output import log


def _read_skill_head(skill_file: Path) -> str | None:
    """The first bytes of SKILL.md as text; None when it cannot be read (F10)."""
    try:
        with skill_file.open("rb") as handle:
            head = handle.read(FRONTMATTER_MAX_BYTES)
    except OSError:
        return None
    return head.decode("utf-8", errors="replace")


def _in_library(path: Path) -> bool:
    """True for the library folder and anything below it, by its own path or by where
    it resolves to (a source link into the library counts)."""
    library = get_paths().library
    if Path(os.path.abspath(path)).is_relative_to(os.path.abspath(library)):
        return True
    return path.resolve().is_relative_to(library.resolve())


def library_chain_problem() -> str | None:
    """Why the skillm folder or the library is a link, or has one above it (F11)."""
    paths = get_paths()
    return link_free_problem(paths.skillm, paths.home) or link_free_problem(
        paths.library, paths.home
    )


def managed_folder_problems() -> list[str]:
    """Why a writing command must not touch the library: the skillm folder or the
    library is a link or sits below one, or a clone root in it is a link (F11, F12)."""
    chain = library_chain_problem()
    if chain:
        return [chain]
    library = get_paths().library
    if not library.is_dir():
        return []
    return [f"{e} is a link" for e in sorted(library.iterdir()) if e.is_symlink()]


def find_skill(dir_path: Path) -> Skill | None:
    if _is_git_name(dir_path.name):
        return None
    skill_file = dir_path / "SKILL.md"
    in_library = _in_library(dir_path)
    if in_library and (skill_file.is_symlink() or library_chain_problem()):
        return None
    if not skill_file.is_file():
        return None
    head = _read_skill_head(skill_file)
    if head is None:
        return None
    fm = parse_frontmatter(head)
    declared = unquote(fm.get("name", ""))
    rejected = bool(declared) and not safe_folder_name(declared)
    name = declared if declared and not rejected else dir_path.name
    if not safe_folder_name(name):
        return None  # neither the declared name nor the folder name can be an identity
    desc = unquote(fm["description"]) if fm.get("description") else None
    source = "library" if in_library else "local"
    helpers = sorted(h for h in HELPER_DIRS if (dir_path / h).is_dir())
    return Skill(
        name=name,
        path=dir_path,
        description=desc,
        source=source,
        helpers=helpers,
        frontmatter=fm,
        name_rejected=rejected,
    )


def scan_tree(base: Path, depth: int = 0, max_depth: int = 3) -> list[Skill]:
    """Find skills under `base`. Inside the library a folder link is not a skill and
    is not descended into, so a clone cannot pass an outside folder off as one of
    its skills (F11); elsewhere, links are followed."""
    if depth > max_depth or not base.is_dir():
        return []
    skip_links = _in_library(base)
    if skip_links and library_chain_problem():
        return []
    skills: list[Skill] = []
    for item in sorted(base.iterdir()):
        if not item.is_dir() or item.name in IGNORED_DIRS or item.name.startswith("."):
            continue
        if _is_git_name(item.name):
            continue
        if skip_links and item.is_symlink():
            continue
        skill = find_skill(item)
        if skill:
            skills.append(skill)
        else:
            skills.extend(scan_tree(item, depth + 1, max_depth))
    return skills


def _skill_priority(skill: Skill) -> tuple[int, int]:
    """Return sort key for dedup: lower = higher priority.

    Owned (non-library) skills win over library. Within same source,
    longer SKILL.md wins (more content = more complete).
    """
    source_rank = {"library": 1, SOURCE_PROJECT: 2}.get(skill.source, 0)
    skill_file = skill.path / "SKILL.md"
    size = skill_file.stat().st_size if skill_file.is_file() else 0
    return (source_rank, -size)


def _scan_all_raw() -> list[Skill]:
    """Scan the three roots of spec R1, no dedup: sources, rescued, library."""
    paths = get_paths()
    return (
        scan_tree(paths.sources) + scan_tree(paths.rescued) + scan_tree(paths.library)
    )


def _group_by_name(raw: list[Skill]) -> dict[str, list[Skill]]:
    """Group skills by name, each group sorted by the shared-name rule (R3)."""
    groups: dict[str, list[Skill]] = {}
    for s in raw:
        groups.setdefault(s.name, []).append(s)
    for copies in groups.values():
        copies.sort(key=_skill_priority)
    return groups


def mark_shadowed(raw: list[Skill]) -> list[Skill]:
    """Set `shadowed` on every skill the shared-name rule (R3) does not pick.

    Returns the same skills in their input order, so `list --json` (R43c) can
    show each of them with the shadowed ones marked.
    """
    for copies in _group_by_name(raw).values():
        copies[0].shadowed = False
        for dup in copies[1:]:
            dup.shadowed = True
            log.debug(
                f"Duplicate '{dup.name}' at {dup.path}, shadowed by {copies[0].path}"
            )
    return raw


def scan_all_marked() -> list[Skill]:
    """Every skill of the three roots, the shadowed ones marked."""
    return mark_shadowed(_scan_all_raw())


def _dedup_skills(raw: list[Skill]) -> list[Skill]:
    """Deduplicate skills by name, keeping the highest-priority one."""
    return [copies[0] for copies in _group_by_name(raw).values()]


def scan_all() -> list[Skill]:
    return _dedup_skills(_scan_all_raw())


def find_all_by_name(name: str) -> list[Skill]:
    """Find all skills with given name across all sources (no dedup)."""
    return [s for s in _scan_all_raw() if s.name == name]


def library_repo_name(skill: Skill) -> str | None:
    """Extract library repo dir name from a skill path, or None if not in library."""
    try:
        rel = skill.path.resolve().relative_to(get_paths().library.resolve())
        return rel.parts[0] if rel.parts else None
    except ValueError:
        return None


def skill_repo_name(skill: Skill) -> str:
    """Get the top-level folder name for any skill (library or local)."""
    repo = library_repo_name(skill)
    if repo:
        return repo
    paths = get_paths()
    for root in (paths.sources, paths.rescued):
        try:
            rel = skill.path.resolve().relative_to(root.resolve())
        except ValueError:
            continue
        return rel.parts[0] if rel.parts else skill.name
    return skill.name


def library_repo_origin(skill: Skill) -> str | None:
    """Get owner/repo shorthand from git remote of a library skill, or full URL."""
    url = _repo_url(skill)
    if not url:
        return None
    m = re.search(r"github\.com[/:]([^/]+/[^/]+?)(?:\.git)?$", url)
    return m.group(1) if m else url


# `git@host:owner/repo.git`, the scp-like form of an ssh git URL.
_SCP_LIKE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*@[A-Za-z0-9][A-Za-z0-9.-]*:[^\s-][^\s]*$"
)


def classify_source(source: str) -> tuple[str, str]:
    """Classify add source as git URL, GitHub shorthand, local path, or raw URL."""
    if _SCP_LIKE.match(source):
        return "git", source
    if "://" in source:
        if source.endswith(".md"):
            return "url", source
        if source.endswith(".git"):
            return "git", source
        # URL without .git or .md: assume git repo
        return "git", source
    if source.startswith(("/", ".", "~")):
        return "local", source
    if re.match(r"^[a-zA-Z0-9_-][a-zA-Z0-9_.-]*/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*$", source):
        if source.endswith(".git"):
            return "git", source
        return "github", f"https://github.com/{source}.git"
    return "local", source


def estimate_tokens(skill: Skill) -> tuple[int, int]:
    """Return (idle_tokens, active_tokens) for a skill.

    idle = frontmatter fields loaded on session start (name, description, triggers).
    active = full SKILL.md content loaded when skill is activated.
    """
    idle, active, _approximate = estimate_tokens_marked(skill)
    return idle, active


def estimate_tokens_marked(skill: Skill) -> tuple[int, int, bool]:
    """`estimate_tokens` and whether the active figure is approximate: at most
    ESTIMATE_READ_MAX bytes of `SKILL.md` are read, and a larger file is estimated
    from its size in bytes."""
    skill_file = skill.path / "SKILL.md"
    if not skill_file.is_file():
        return 0, 0, False
    try:
        with skill_file.open("rb") as handle:
            raw = handle.read(ESTIMATE_READ_MAX + 1)
            size = os.fstat(handle.fileno()).st_size
    except OSError:
        return idle_tokens(skill), 0, False
    if len(raw) > ESTIMATE_READ_MAX:
        return idle_tokens(skill), size // CHARS_PER_TOKEN, True
    content = raw.decode("utf-8", errors="replace")
    return idle_tokens(skill), len(content) // CHARS_PER_TOKEN, False


def idle_tokens(skill: Skill) -> int:
    """The cost of a skill's listing line, estimated from what `find_skill` read of
    its frontmatter (a bounded head), never from the whole file."""
    # Reconstruct what agents see on startup (name + description + triggers)
    idle_parts = [f"- {skill.name}"]
    if skill.description:
        idle_parts.append(skill.description)
    return sum(len(p) for p in idle_parts) // CHARS_PER_TOKEN


def _repo_url(skill: Skill) -> str | None:
    """Get full remote URL for a library skill."""
    repo_name = library_repo_name(skill)
    if not repo_name:
        return None
    repo_dir = get_paths().library / repo_name
    if not (repo_dir / ".git").is_dir():
        return None
    try:
        result = subprocess.run(
            _git_args(repo_dir, "config", "--get", "remote.origin.url"),
            capture_output=True,
            text=True,
            env=_git_env(),
        )
    except (CopyError, OSError):
        return None
    if result.returncode != 0:
        return None
    url = result.stdout.strip()
    if url.endswith(".git"):
        url = url[:-4]
    return url


def _clone_of(real: str) -> str | None:
    """The clone folder a resolved path lies in, or None outside the library."""
    try:
        parts = Path(real).relative_to(_real(get_paths().library)).parts
    except ValueError:
        return None
    return parts[0] if parts else None
