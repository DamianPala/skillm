#!/usr/bin/env python
"""Skill manager for AI coding agents.

Manages per-project and global skill installation, library, and router generation.

Discovery:    list, info
Install:      install [-g], uninstall [-g], status
Library:      add, remove, update
Security:     scan
Infra:        router, doctor
"""
# PYTHON_ARGCOMPLETE_OK

__version__ = "0.1.0"

import argparse
import logging
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field

if sys.platform == "win32":
    import ctypes
from pathlib import Path
from urllib.parse import urlparse

try:
    import argcomplete
except ImportError:
    argcomplete = None

_HOME: Path = Path.home()
SKILLS_DIR: Path = _HOME / ".agents" / "sources"
LIBRARY_DIR: Path = _HOME / ".agents" / "_library"
ROUTER_DIR: Path = SKILLS_DIR / "_router"
ROUTER_FILE: Path = ROUTER_DIR / "SKILL.md"

IGNORED_DIRS = {
    "_router",
    "_dev",
    "_library",
    ".git",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    ".hatch",
}

HELPER_DIRS = {"scripts", "references", "assets"}
CHARS_PER_TOKEN = 4  # rough estimate for English text

# Relative paths from a base dir (home for global, project root for local).
# Used for project-level detection and as fallback for global detection.
AGENT_CONFIGS: dict[str, Path] = {
    "claude-code": Path(".claude") / "skills",
    "codex": Path(".codex") / "skills",
    "cursor": Path(".cursor") / "skills",
    "windsurf": Path(".windsurf") / "skills",
    "gemini-cli": Path(".gemini") / "skills",
    "kiro": Path(".kiro") / "skills",
    "opencode": Path(".config") / "opencode" / "skills",
    "copilot": Path(".copilot") / "skills",
    "goose": Path(".config") / "goose" / "skills",
    "roo": Path(".roo") / "skills",
    "augment": Path(".augment") / "skills",
}

# Env vars that override the default global skills dir for specific agents.
_AGENT_ENV_VARS: dict[str, str] = {
    "claude-code": "CLAUDE_CONFIG_DIR",
    "codex": "CODEX_HOME",
}

# Agents whose global path differs from project path (AGENT_CONFIGS).
_AGENT_GLOBAL_OVERRIDES: dict[str, Path] = {
    "windsurf": _HOME / ".codeium" / "windsurf" / "skills",
}


def _agent_global_dir(agent: str) -> Path | None:
    """Resolve global skills dir for an agent, respecting env var overrides."""
    env_var = _AGENT_ENV_VARS.get(agent)
    if env_var:
        val = os.environ.get(env_var)
        if val:
            return Path(val) / "skills"
    if agent in _AGENT_GLOBAL_OVERRIDES:
        return _AGENT_GLOBAL_OVERRIDES[agent]
    rel = AGENT_CONFIGS.get(agent)
    if rel:
        return _HOME / rel
    return None


log = logging.getLogger(__name__)


# --- Data ---


@dataclass
class Skill:
    name: str
    path: Path
    description: str | None = None
    source: str = "local"
    helpers: list[str] = field(default_factory=list)
    frontmatter: dict[str, str] = field(default_factory=dict)


# --- Core ---


def parse_frontmatter(content: str) -> dict[str, str]:
    match = re.match(r"^---\s*\n(.*?)\n---", content, re.DOTALL)
    if not match:
        return {}
    fm: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" in line:
            key, _, value = line.partition(":")
            fm[key.strip()] = value.strip()
    return fm


def find_skill(dir_path: Path) -> Skill | None:
    skill_file = dir_path / "SKILL.md"
    if not skill_file.is_file():
        return None
    fm = parse_frontmatter(skill_file.read_text(encoding="utf-8"))
    name = fm.get("name") or dir_path.name
    desc = fm.get("description")
    if desc and desc.startswith('"') and desc.endswith('"'):
        desc = desc[1:-1]
    try:
        dir_path.resolve().relative_to(LIBRARY_DIR.resolve())
        source = "library"
    except ValueError:
        source = "local"
    helpers = sorted(h for h in HELPER_DIRS if (dir_path / h).is_dir())
    return Skill(
        name=name,
        path=dir_path,
        description=desc,
        source=source,
        helpers=helpers,
        frontmatter=fm,
    )


def scan_tree(base: Path, depth: int = 0, max_depth: int = 3) -> list[Skill]:
    if depth > max_depth or not base.is_dir():
        return []
    skills: list[Skill] = []
    for item in sorted(base.iterdir()):
        if not item.is_dir() or item.name in IGNORED_DIRS or item.name.startswith("."):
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
    source_rank = 0 if skill.source != "library" else 1
    skill_file = skill.path / "SKILL.md"
    size = skill_file.stat().st_size if skill_file.is_file() else 0
    return (source_rank, -size)


def _scan_all_raw() -> list[Skill]:
    """Scan both SKILLS_DIR and LIBRARY_DIR, no dedup."""
    return scan_tree(SKILLS_DIR) + scan_tree(LIBRARY_DIR)


def _dedup_skills(raw: list[Skill]) -> list[Skill]:
    """Deduplicate skills by name, keeping the highest-priority one."""
    groups: dict[str, list[Skill]] = {}
    for s in raw:
        groups.setdefault(s.name, []).append(s)

    unique: list[Skill] = []
    for name, copies in groups.items():
        copies.sort(key=_skill_priority)
        unique.append(copies[0])
        for dup in copies[1:]:
            log.debug(f"Duplicate '{name}' at {dup.path}, shadowed by {copies[0].path}")
    return unique


def scan_all() -> list[Skill]:
    return _dedup_skills(_scan_all_raw())


def find_all_by_name(name: str) -> list[Skill]:
    """Find all skills with given name across all sources (no dedup)."""
    return [s for s in _scan_all_raw() if s.name == name]


def library_repo_name(skill: Skill) -> str | None:
    """Extract library repo dir name from a skill path, or None if not in library."""
    try:
        rel = skill.path.resolve().relative_to(LIBRARY_DIR.resolve())
        return rel.parts[0] if rel.parts else None
    except ValueError:
        return None


def skill_repo_name(skill: Skill) -> str:
    """Get the top-level folder name for any skill (library or local)."""
    repo = library_repo_name(skill)
    if repo:
        return repo
    try:
        rel = skill.path.resolve().relative_to(SKILLS_DIR.resolve())
        return rel.parts[0] if rel.parts else skill.name
    except ValueError:
        return skill.name


def library_repo_origin(skill: Skill) -> str | None:
    """Get owner/repo shorthand from git remote of a library skill, or full URL."""
    url = _repo_url(skill)
    if not url:
        return None
    m = re.search(r"github\.com[/:]([^/]+/[^/]+?)(?:\.git)?$", url)
    return m.group(1) if m else url


# --- Utilities ---


def find_project_root() -> Path | None:
    cwd = Path.cwd()
    home = _HOME
    for parent in [cwd, *cwd.parents]:
        if parent == home:
            return None
        if (parent / ".git").exists():
            return parent
    return None


def detect_agents(base: Path) -> dict[str, Path]:
    """Detect agents with config dirs under base.

    For global installs (base == home), respects env var overrides
    like $CLAUDE_CONFIG_DIR and $CODEX_HOME.
    """
    found: dict[str, Path] = {}
    is_global = base == _HOME
    for agent, rel_path in AGENT_CONFIGS.items():
        if is_global:
            skills_dir = _agent_global_dir(agent)
            if skills_dir and skills_dir.parent.is_dir():
                found[agent] = skills_dir
        else:
            config_root = base / rel_path.parent
            if config_root.is_dir():
                found[agent] = base / rel_path
    return found


def _create_link(link: Path, target: Path) -> None:
    """Create a directory link: symlink on Unix, junction on Windows, copy as fallback."""
    # Try symlink first (works everywhere if permissions allow)
    try:
        link.symlink_to(target, target_is_directory=True)
        return
    except OSError:
        pass
    # On Windows, fall back to NTFS junction (no admin required)
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                check=True,
                capture_output=True,
            )
            return
        except subprocess.CalledProcessError:
            pass
    # Fallback: copy directory (loses live-edit)
    shutil.copytree(target, link)
    log.warning(f"Copied (no symlink/junction support): {home_short(link)}")


def _is_link(path: Path) -> bool:
    """Check if path is a symlink or junction."""
    if path.is_symlink():
        return True
    if sys.platform == "win32" and path.is_dir():
        # Check for NTFS junction via reparse point attribute
        FILE_ATTRIBUTE_REPARSE_POINT = 0x400
        attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        if attrs != -1 and attrs & FILE_ATTRIBUTE_REPARSE_POINT:
            return True
    return False


def _remove_link(link: Path) -> None:
    """Remove a symlink, junction, or copied directory."""
    if link.is_symlink():
        link.unlink()
    elif sys.platform == "win32" and link.is_dir():
        # Check reparse point directly (junction) without re-calling _is_link
        attrs = ctypes.windll.kernel32.GetFileAttributesW(str(link))
        if attrs != -1 and attrs & 0x400:
            subprocess.run(
                ["cmd", "/c", "rmdir", str(link)], check=True, capture_output=True
            )
        else:
            shutil.rmtree(link)
    elif link.is_dir():
        shutil.rmtree(link)
    elif link.is_file():
        link.unlink()


def symlink_skill(link: Path, target: Path) -> bool:
    if _is_link(link):
        if link.resolve() == target:
            return False
        _remove_link(link)
    if link.exists():
        log.warning(f"  {link} exists and is not a link, skipping")
        return False
    link.parent.mkdir(parents=True, exist_ok=True)
    _create_link(link, target)
    return True


def home_short(p: Path) -> str:
    return str(p).replace(str(_HOME), "~")


def _short_path(p: Path) -> str:
    """Shorten path to first 2 segments + ... + last segment."""
    short = home_short(p)
    parts = short.split("/")
    if len(parts) <= 4:
        return short
    return "/".join(parts[:3]) + "/.../" + parts[-1]


def _link(p: Path) -> str:
    """Return OSC 8 clickable file link with shortened display text."""
    full = str(p.resolve())
    display = _short_path(p)
    return f"\033]8;;file://{full}\033\\{display}\033]8;;\033\\"


def classify_source(source: str) -> tuple[str, str]:
    """Classify add source as git URL, GitHub shorthand, local path, or raw URL."""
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
    skill_file = skill.path / "SKILL.md"
    if not skill_file.is_file():
        return 0, 0
    content = skill_file.read_text(encoding="utf-8")
    active = len(content) // CHARS_PER_TOKEN
    # Idle cost: reconstruct what agents see on startup (name + description + triggers)
    fm = skill.frontmatter
    idle_parts = [f"- {fm.get('name', skill.name)}"]
    if fm.get("description"):
        idle_parts.append(fm["description"])
    idle = sum(len(p) for p in idle_parts) // CHARS_PER_TOKEN
    return idle, active


def repo_name_from_url(url: str) -> str:
    name = url.rstrip("/").rsplit("/", 1)[-1]
    if name.endswith(".git"):
        name = name[:-4]
    return name


# --- Commands: Discovery ---


def _collect_installed_rows(
    base: Path,
) -> list[tuple[str, list[str], int, int, str]]:
    """Collect installed skills with their agents, merged into unique rows.

    Returns [(skill_name, [agents], idle, active, source_path)]
    """
    # skill_name -> (agents, idle, active, source)
    merged: dict[str, tuple[list[str], int, int, str]] = {}
    for agent, sdir in sorted(detect_agents(base).items()):
        if not sdir.is_dir():
            continue
        links = sorted(
            p for p in sdir.iterdir() if _is_link(p) and p.name not in IGNORED_DIRS
        )
        for link in links:
            name = link.name
            if link.exists():
                skill = find_skill(link.resolve())
                if skill:
                    idle, active = estimate_tokens(skill)
                    source = _link(link.resolve())
                else:
                    idle, active, source = 0, 0, _link(link.resolve())
            else:
                name = f"{link.name} [broken]"
                idle, active, source = 0, 0, "?"
            if name in merged:
                merged[name][0].append(agent)
            else:
                merged[name] = ([agent], idle, active, source)
    return [(name, *data) for name, data in sorted(merged.items())]


def _print_installed_table(
    scope: str, rows: list[tuple[str, list[str], int, int, str]]
) -> bool:
    """Print installed skills table for a scope. Returns True if any skills found."""
    if not rows:
        return False
    wn = max(len(r[0]) for r in rows)
    wa = max(len(", ".join(r[1])) for r in rows)
    wa = max(wa, 6)  # min width for AGENTS header
    total_idle = sum(r[2] for r in rows)
    total_active = sum(r[3] for r in rows)
    print(f"\n{scope}:\n")
    print(
        f"  {'SKILL':<{wn}}  {'AGENTS':<{wa}}  {'IDLE_TK':>7}  {'ACTIVE_TK':>9}  SOURCE"
    )
    print(f"  {'-' * wn}  {'-' * wa}  {'-' * 7}  {'-' * 9}  {'-' * 40}")
    for name, agents, idle, active, source in rows:
        agents_str = ", ".join(agents)
        print(f"  {name:<{wn}}  {agents_str:<{wa}}  {idle:>7}  {active:>9}  {source}")
    print(f"\n  {len(rows)} skills, ~{total_idle} idle / ~{total_active} active tokens")
    return True


def _list_installed() -> int:
    """Show installed skills grouped by scope and agent."""
    root = find_project_root()

    if root:
        print(f"\nProject: {root}")
        rows = _collect_installed_rows(root)
        if not _print_installed_table("Project", rows):
            print("  No skills installed locally.")
    else:
        print("\nNo project root found (run from a git repo to see local installs).")

    rows = _collect_installed_rows(_HOME)
    if not _print_installed_table("Global", rows):
        print("\nGlobal:\n  No skills installed globally.")

    print()
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    if getattr(args, "installed", False):
        return _list_installed()

    raw = _scan_all_raw()
    skills = _dedup_skills(raw)
    if not skills:
        print("No skills found.")
        return 0

    # Build duplicates map: name -> all repo labels
    dupes: dict[str, list[str]] = {}
    for s in raw:
        dupes.setdefault(s.name, []).append(skill_repo_name(s))
    dupes = {name: repos for name, repos in dupes.items() if len(repos) > 1}

    if args.query:
        q = args.query.lower()
        skills = [
            s
            for s in skills
            if q in s.name.lower() or (s.description and q in s.description.lower())
        ]
        if not skills:
            print(f"No skills matching '{args.query}'.")
            return 0

    w = max(max(len(s.name) for s in skills), 5)
    print(
        f"\n{'SKILL':<{w}}  {'SOURCE':<8}  {'IDLE_TK':>7}  {'ACTIVE_TK':>9}  DESCRIPTION"
    )
    print(f"{'-' * w}  {'-' * 8}  {'-' * 7}  {'-' * 9}  {'-' * 44}")

    for s in sorted(skills, key=lambda s: s.name):
        desc = s.description or "(no description)"
        if len(desc) > 72:
            desc = desc[:69] + "..."
        idle, active = estimate_tokens(s)
        print(f"{s.name:<{w}}  {s.source:<8}  {idle:>7}  {active:>9}  {desc}")
        if s.name in dupes:
            print(f"  ↳ --from: {', '.join(dupes[s.name])}")

    print(f"\nTotal: {len(skills)} skill(s)")
    print("  Install: skillm install <skill>    Info: skillm info <skill>")
    return 0


def _repo_url(skill: Skill) -> str | None:
    """Get full remote URL for a library skill."""
    repo_name = library_repo_name(skill)
    if not repo_name:
        return None
    repo_dir = LIBRARY_DIR / repo_name
    if not (repo_dir / ".git").is_dir():
        return None
    result = subprocess.run(
        ["git", "-C", str(repo_dir), "config", "--get", "remote.origin.url"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    url = result.stdout.strip()
    if url.endswith(".git"):
        url = url[:-4]
    return url


def _find_installations(s: Skill) -> list[str]:
    """Find where a skill is installed: returns list like ['global/claude-code', 'project/claude-code']."""
    resolved = s.path.resolve()
    installations: list[str] = []

    scopes: list[tuple[str, Path]] = []
    root = find_project_root()
    if root:
        scopes.append(("project", root))
    scopes.append(("global", _HOME))

    for scope, base in scopes:
        for agent, sdir in sorted(detect_agents(base).items()):
            if not sdir.is_dir():
                continue
            for link in sdir.iterdir():
                if _is_link(link) and link.name not in IGNORED_DIRS:
                    if link.resolve() == resolved:
                        installations.append(f"{scope}/{agent}")
                        break

    return installations


def _print_skill_detail(s: Skill) -> None:
    idle, active = estimate_tokens(s)
    url = _repo_url(s)
    repo_origin = library_repo_origin(s)
    # Only show origin shorthand (owner/repo) on Source line, not full URLs
    origin = repo_origin if repo_origin and repo_origin != url else None
    installations = _find_installations(s)
    if installations:
        by_scope: dict[str, list[str]] = {}
        for inst in installations:
            scope, agent = inst.split("/", 1)
            by_scope.setdefault(scope, []).append(agent)
        parts = [f"{scope}: {', '.join(agents)}" for scope, agents in by_scope.items()]
        print(f"  Installed:   {' | '.join(parts)}")
    else:
        print("  Installed:   no")
    print(f"  Source:      {s.source}{f' ({origin})' if origin else ''}")
    if url:
        print(f"  Repo:        {url}")
    print(f"  Description: {s.description or '(no description)'}")
    print(f"  Tokens:      ~{idle} idle / ~{active} active")
    if s.helpers:
        print(f"  Helpers:     {', '.join(s.helpers)}")
    print(f"  Path:        {_link(s.path)}")
    extra = {
        k: v for k, v in s.frontmatter.items() if k not in ("name", "description") and v
    }
    if extra:
        print("  Frontmatter:")
        for k, v in extra.items():
            print(f"    {k}: {v}")


def cmd_info(args: argparse.Namespace) -> int:
    from_repo = getattr(args, "from_repo", None)
    all_matches = find_all_by_name(args.skill)
    if not all_matches:
        log.error(f"'{args.skill}' not found")
        return 1

    # --from: show detail for a specific repo version
    if from_repo:
        filtered = [s for s in all_matches if skill_repo_name(s) == from_repo]
        if not filtered:
            repos = [skill_repo_name(s) for s in all_matches]
            log.error(
                f"'{args.skill}' not found in '{from_repo}'. Available in: {', '.join(repos)}"
            )
            return 1
        print(f"\nName: {args.skill}")
        print(f"\n  [{from_repo}]")
        _print_skill_detail(filtered[0])
        print()
        return 0

    # Pick the effective skill: installed locally > installed globally > dedup primary
    all_matches.sort(key=_skill_priority)
    effective = all_matches[0]
    for s in all_matches:
        insts = _find_installations(s)
        if any(i.startswith("project/") for i in insts):
            effective = s
            break
        if any(i.startswith("global/") for i in insts) and effective is all_matches[0]:
            effective = s

    others = [s for s in all_matches if s is not effective]

    print(f"\nName: {args.skill}")
    print()
    _print_skill_detail(effective)

    if others:
        print(f"\n  Also available ({len(others)}):")
        for s in others:
            label = library_repo_origin(s) or skill_repo_name(s)
            _, active = estimate_tokens(s)
            print(f"    {label}: ~{active} active tokens")

    print()
    return 0


# --- Commands: Install / Uninstall ---


def run_security_scan(skill_path: Path) -> tuple[bool, str]:
    """Run security scan on a skill. Returns (passed, output)."""
    if not shutil.which("uvx"):
        return True, ""  # skip scan if uvx unavailable
    result = subprocess.run(
        [
            "uvx",
            "--from",
            SCANNER_PKG,
            SCANNER_BIN,
            "scan",
            str(skill_path),
            "--fail-on-severity",
            "medium",
            "--format",
            "summary",
        ],
        capture_output=True,
        text=True,
    )
    output = result.stdout + result.stderr
    return result.returncode == 0, output.strip()


def _resolve_skill(name: str, from_repo: str | None) -> Skill | None:
    """Resolve a skill name to a single Skill, checking for ambiguity.

    Returns the Skill or None (with error logged).
    """
    all_matches = find_all_by_name(name)
    if not all_matches:
        log.error(f"  '{name}' not found. Run 'skillm list' to see available.")
        return None

    if from_repo:
        filtered = [s for s in all_matches if skill_repo_name(s) == from_repo]
        if not filtered:
            repos = [skill_repo_name(s) for s in all_matches]
            log.error(
                f"  '{name}' not found in '{from_repo}'. Available in: {', '.join(repos)}"
            )
            return None
        return sorted(filtered, key=_skill_priority)[0]

    if len(all_matches) > 1:
        repos = []
        for s in sorted(all_matches, key=_skill_priority):
            repo = skill_repo_name(s)
            _, active = estimate_tokens(s)
            repos.append(f"    {repo}: ~{active} active tokens ({home_short(s.path)})")
        log.error(
            f"  '{name}' found in {len(all_matches)} locations. "
            f"Use --from REPO to pick one:\n" + "\n".join(repos)
        )
        return None

    return all_matches[0]


def cmd_install(args: argparse.Namespace) -> int:
    if args.is_global:
        agents = detect_agents(_HOME)
        if not agents:
            log.error("No agents detected")
            return 1
        scope_label = "globally"
    else:
        root = find_project_root()
        if not root:
            log.error("No project root found (no .git above CWD, or CWD is home)")
            return 1
        agents = detect_agents(root)
        if not agents:
            agents = {"claude-code": root / AGENT_CONFIGS["claude-code"]}
        scope_label = f"in {home_short(root)}"

    from_repo = getattr(args, "from_repo", None)
    total = 0
    errors = 0
    for name in args.skills:
        skill = _resolve_skill(name, from_repo)
        if not skill:
            errors += 1
            continue
        # Security gate: scan library skills before install
        if skill.source == "library" and not args.force:
            passed, output = run_security_scan(skill.path)
            if not passed:
                log.warning(f"  {name}: security scan found issues (MEDIUM+):")
                for line in output.splitlines():
                    log.warning(f"    {line}")
                log.warning(
                    f"  Skipping '{name}'. Use --force to install anyway, "
                    f"or 'skillm scan {name}' for full report."
                )
                errors += 1
                continue
            log.info(f"  {name}: security scan passed")
        target = skill.path.resolve()
        for agent, sdir in sorted(agents.items()):
            link = sdir / name
            if symlink_skill(link, target):
                log.info(f"  {name}: {agent} installed")
                total += 1
            elif _is_link(link) and link.resolve() == target:
                log.info(f"  {name}: {agent} already installed")

    if total:
        log.info(f"Installed {total} symlink(s) {scope_label}")
    return 1 if errors and not total else 0


def cmd_uninstall(args: argparse.Namespace) -> int:
    if args.is_global:
        agents = detect_agents(_HOME)
        if not agents:
            log.error("No agents detected")
            return 1
        scope_label = "globally"
    else:
        root = find_project_root()
        if not root:
            log.error("No project root found")
            return 1
        agents = detect_agents(root)
        scope_label = f"from {home_short(root)}"

    total = 0
    for name in args.skills:
        for agent, sdir in sorted(agents.items()):
            link = sdir / name
            if _is_link(link):
                _remove_link(link)
                log.info(f"  {name}: {agent} removed")
                total += 1
            elif link.exists():
                log.warning(f"  {name}: {agent} not a link, skipping")

    if total:
        log.info(f"Removed {total} symlink(s) {scope_label}")
    else:
        log.warning("Nothing to uninstall")
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    """Alias for 'list --installed'."""
    return _list_installed()


# --- Commands: Library ---


def cmd_add(args: argparse.Namespace) -> int:
    if args.npx:
        return _add_npx(args.source)

    source_type, url = classify_source(args.source)
    if source_type == "url":
        return _add_url(url, args.force)
    if source_type in ("git", "github"):
        return _add_git(url, args.force)
    return _add_local(args.source, args.force)


def _add_npx(source: str) -> int:
    if not shutil.which("npx"):
        log.error("npx not found. Install Node.js or use native: skillm add <source>")
        return 1
    cmd = ["npx", "skills", "add", source]
    log.info(f"Delegating: {' '.join(cmd)}")
    return subprocess.run(cmd, check=False).returncode


def _add_git(url: str, force: bool = False) -> int:
    name = repo_name_from_url(url)
    target = LIBRARY_DIR / name

    if target.exists():
        if not force:
            log.error(f"'{name}' already exists in library/. Use --force to overwrite.")
            return 1
        log.info(f"Removing existing '{name}'...")
        if shutil.which("trash-put"):
            subprocess.run(["trash-put", str(target)], check=False)
        else:
            shutil.rmtree(target)

    LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
    log.info(f"Cloning {url} -> library/{name}/")
    result = subprocess.run(
        ["git", "clone", "--depth", "1", url, str(target)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        log.error(f"git clone failed: {result.stderr.strip()}")
        return 1

    skills = scan_tree(target, max_depth=2)
    if skills:
        log.info(f"Found {len(skills)} skill(s): {', '.join(s.name for s in skills)}")
    else:
        log.warning(f"No SKILL.md files found in {name}")

    return 0


def _add_local(path_str: str, force: bool = False) -> int:
    source = Path(path_str).resolve()
    if not source.is_dir():
        log.error(f"'{path_str}' is not a directory")
        return 1

    name = source.name
    link = SKILLS_DIR / name

    if link.exists() or _is_link(link):
        if not force:
            log.error(
                f"'{name}' already exists in {home_short(SKILLS_DIR)}/. Use --force to overwrite."
            )
            return 1
        _remove_link(link)

    SKILLS_DIR.mkdir(parents=True, exist_ok=True)
    _create_link(link, source)
    log.info(f"Linked {name} -> {home_short(source)}")
    return 0


def _add_url(url: str, force: bool = False) -> int:
    """Download a single SKILL.md from a URL and add to skills directory."""
    log.info(f"Downloading {url}")
    result = subprocess.run(
        ["curl", "-fSL", url],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        stderr = result.stderr.strip()
        log.error(f"Download failed: {url}{f' ({stderr})' if stderr else ''}")
        return 1

    content = result.stdout
    fm = parse_frontmatter(content)
    name = fm.get("name")
    if not name:
        # Derive name from URL filename without extension
        name = url.rstrip("/").rsplit("/", 1)[-1]
        if name.endswith(".md"):
            name = name[:-3]
        log.warning(f"No 'name' in frontmatter, using '{name}' from URL")

    # Sanitize name to prevent path traversal
    name = re.sub(r"[/\\]", "-", name).strip(".-")
    if not name:
        log.error("Could not determine a valid skill name from URL or frontmatter")
        return 1

    # Determine where to place it: use URL domain as folder name
    domain = urlparse(url).netloc.replace(".", "-")
    parent = SKILLS_DIR / domain
    target = parent / name

    # Final safety check: target must be inside SKILLS_DIR
    if not target.resolve().is_relative_to(SKILLS_DIR.resolve()):
        log.error(f"Refusing to write outside skills directory: {target}")
        return 1

    if target.exists():
        if not force:
            log.error(
                f"'{name}' already exists at {home_short(target)}. Use --force to overwrite."
            )
            return 1
        log.info(f"Overwriting existing '{name}'")

    target.mkdir(parents=True, exist_ok=True)
    (target / "SKILL.md").write_text(content, encoding="utf-8")

    skill = find_skill(target)
    if skill:
        log.info(
            f"Added skill '{skill.name}': {skill.description or '(no description)'}"
        )
    else:
        log.info(f"Saved to {home_short(target)}/SKILL.md")

    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    # Check SKILLS_DIR first, then LIBRARY_DIR
    target = SKILLS_DIR / args.name
    in_skills = target.exists() or _is_link(target)
    if not in_skills:
        target = LIBRARY_DIR / args.name
        if not target.exists() and not _is_link(target):
            log.error(f"'{args.name}' not found in skills/ or library/")
            return 1

    # Linked skill repos in SKILLS_DIR: just remove the link
    if in_skills and _is_link(target):
        _remove_link(target)
        log.info(f"Unlinked '{args.name}' from {home_short(SKILLS_DIR)}")
        return 0

    # Warn if skills from this repo are installed somewhere
    if target.is_dir():
        repo_skills = scan_tree(target, max_depth=2)
        global_agents = detect_agents(_HOME)
        root = find_project_root()
        local_agents = detect_agents(root) if root else {}
        for s in repo_skills:
            resolved = s.path.resolve()
            for agent, sdir in global_agents.items():
                link = sdir / s.name
                if _is_link(link) and link.resolve() == resolved:
                    log.warning(f"  '{s.name}' is installed globally in {agent}")
            for agent, sdir in local_agents.items():
                link = sdir / s.name
                if _is_link(link) and link.resolve() == resolved:
                    log.warning(f"  '{s.name}' is installed locally in {agent}")

    if shutil.which("trash-put"):
        result = subprocess.run(["trash-put", str(target)], check=False)
        if result.returncode != 0:
            log.error(f"trash-put failed for '{args.name}'")
            return 1
    else:
        shutil.rmtree(target)
        log.debug("trash-put not available, deleted permanently")
    log.info(f"Removed '{args.name}' from {'skills' if in_skills else 'library'}")
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    if args.name:
        target = LIBRARY_DIR / args.name
        if not target.is_dir():
            log.error(f"'{args.name}' not found in library/")
            return 1
        if not (target / ".git").is_dir():
            log.error(f"'{args.name}' is not a git repo")
            return 1
        dirs = [target]
    else:
        if not LIBRARY_DIR.is_dir():
            log.info("Library is empty")
            return 0
        dirs = sorted(
            d
            for d in LIBRARY_DIR.iterdir()
            if d.is_dir() and not d.is_symlink() and (d / ".git").is_dir()
        )
        if not dirs:
            log.info("No git-based skills in library")
            return 0

    for d in dirs:
        before = scan_tree(d, max_depth=2)
        before_names = {s.name for s in before}

        log.info(f"Updating {d.name}...")
        result = subprocess.run(
            ["git", "-C", str(d), "pull"],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            log.error(f"  {d.name}: {result.stderr.strip()}")
            continue
        if "Already up to date" in result.stdout:
            log.info(f"  {d.name}: up to date")
            continue

        after = scan_tree(d, max_depth=2)
        after_names = {s.name for s in after}

        added = after_names - before_names
        removed = before_names - after_names
        log.info(f"  {d.name}: updated")
        if added:
            log.info(f"    new: {', '.join(sorted(added))}")
        if removed:
            log.info(f"    removed: {', '.join(sorted(removed))}")

    return 0


# --- Commands: Security ---


SCANNER_PKG = "cisco-ai-skill-scanner"
SCANNER_BIN = "skill-scanner"


def cmd_scan(args: argparse.Namespace) -> int:
    if not shutil.which("uvx"):
        log.error("uvx not found. Install uv: https://docs.astral.sh/uv/")
        return 1

    if not args.all and not args.skill:
        log.error("Provide a skill name or use --all")
        return 1

    if args.all:
        cmd = [
            "uvx",
            "--from",
            SCANNER_PKG,
            SCANNER_BIN,
            "scan-all",
            str(SKILLS_DIR),
            "--recursive",
        ]
    else:
        skill_map = {s.name: s for s in scan_all()}
        if args.skill not in skill_map:
            log.error(f"'{args.skill}' not found. Run 'skillm list' to see available.")
            return 1
        cmd = [
            "uvx",
            "--from",
            SCANNER_PKG,
            SCANNER_BIN,
            "scan",
            str(skill_map[args.skill].path),
        ]

    fmt = args.format or "markdown"
    cmd.extend(["--format", fmt])
    if args.verbose:
        cmd.append("--verbose")

    return subprocess.run(cmd, check=False).returncode


# --- Commands: Infra ---


def cmd_router(args: argparse.Namespace) -> int:
    skills = scan_all()
    if not skills:
        log.warning("No skills found")
        return 1

    lines = [
        "---",
        "name: router",
        'description: "Skill routing table - maps skill names to paths."',
        "---",
        "",
        "# Skill Router",
        "",
    ]
    for s in sorted(skills, key=lambda s: s.name):
        lines.append(f"{s.name}: {home_short(s.path)}/")
    lines.append("")
    content = "\n".join(lines)

    if args.dry_run:
        print(content)
        return 0

    ROUTER_DIR.mkdir(parents=True, exist_ok=True)
    ROUTER_FILE.write_text(content, encoding="utf-8")
    log.info(f"Router: {ROUTER_FILE} ({len(skills)} skills)")
    return 0


def cmd_doctor(_args: argparse.Namespace) -> int:
    issues: list[str] = []
    dupes: dict[str, list[str]] = {}

    # 1. Frontmatter checks + collect duplicates
    raw = _scan_all_raw()
    seen_names: dict[str, str] = {}  # name -> first repo label
    skills: list[Skill] = []
    for s in raw:
        repo = skill_repo_name(s)
        if s.name in seen_names:
            if s.name not in dupes:
                dupes[s.name] = [seen_names[s.name]]
            dupes[s.name].append(repo)
            continue
        seen_names[s.name] = repo
        skills.append(s)

    for s in skills:
        if not s.frontmatter.get("name"):
            issues.append(
                f"missing name in frontmatter: {s.name} ({skill_repo_name(s)})"
            )
        if not s.description:
            issues.append(f"missing description: {s.name} ({skill_repo_name(s)})")

    # 2. Broken symlinks in all scopes
    scopes: list[tuple[str, Path, str]] = [("global", _HOME, " -g")]
    root = find_project_root()
    if root:
        scopes.append(("project", root, ""))
    for scope, base, flag in scopes:
        for agent, sdir in sorted(detect_agents(base).items()):
            if not sdir.is_dir():
                continue
            for link in sorted(sdir.iterdir()):
                if _is_link(link) and not link.exists():
                    issues.append(
                        f"broken link: {scope}/{agent}/{link.name}"
                        f"  fix: skillm uninstall{flag} {link.name}"
                    )

    # 4. Library dirs with no skills
    if LIBRARY_DIR.is_dir():
        for d in sorted(LIBRARY_DIR.iterdir()):
            if not d.is_dir():
                continue
            sub = scan_tree(d, max_depth=2)
            if not sub and not find_skill(d):
                issues.append(
                    f"empty library repo: {d.name}  fix: skillm remove {d.name}"
                )

    # Report
    if issues:
        print(f"\n{len(issues)} issue(s):\n")
        for issue in issues:
            print(f"  {issue}")
    else:
        print("\nNo issues found.")

    if dupes:
        print(f"\nDuplicates ({len(dupes)} names across repos, handled by dedup):\n")
        for name, repos in sorted(dupes.items()):
            print(f"  {name}: {', '.join(repos)}")

    print()
    return 1 if issues else 0


# --- Main ---


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Skill manager for AI coding agents.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Discovery:
  list [QUERY]              List available skills, optionally filter
  list --installed          Show installed skills (local + global)
  info SKILL                Show skill details

Install (default: local, -g for global):
  install [-g] SKILL [...]  Install skills (scans library skills first)
  install --from REPO SKILL Disambiguate when skill exists in multiple repos
  uninstall [-g] SKILL [..] Uninstall skills

Library:
  add SOURCE [--npx]        Add skill repo to library (git URL, owner/repo, local path)
  remove NAME               Remove repo from library
  update [NAME]             Update git-based library repos

Security:
  scan SKILL [--format FMT] Scan skill for security issues
  scan --all [--format FMT] Scan all skills

Infrastructure:
  router [--dry-run]        Rebuild skill router
  doctor                    Diagnose issues""",
    )
    parser.add_argument(
        "-V", "--version", action="version", version=f"%(prog)s {__version__}"
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="verbose output")
    parser.add_argument(
        "--skills-dir",
        type=Path,
        default=None,
        help="override SKILLS_DIR (default: ~/.agents/sources)",
    )

    sub = parser.add_subparsers(dest="command")

    # Discovery
    p_list = sub.add_parser("list", aliases=["ls"], help="list available skills")
    p_list.add_argument("query", nargs="?", help="filter by name or description")
    p_list.add_argument(
        "--installed", action="store_true", help="show only installed skills"
    )

    p_info = sub.add_parser("info", help="show skill details")
    p_info.add_argument("skill", help="skill name")
    p_info.add_argument(
        "--from", dest="from_repo", help="show specific library repo version"
    )

    # Install / Uninstall
    p_install = sub.add_parser("install", aliases=["i"], help="install skills")
    p_install.add_argument(
        "-g",
        "--global",
        action="store_true",
        dest="is_global",
        help="install globally",
    )
    p_install.add_argument(
        "--force", action="store_true", help="skip security scan for library skills"
    )
    p_install.add_argument(
        "--from", dest="from_repo", help="pick skill from specific library repo"
    )
    p_install.add_argument("skills", nargs="+", help="skill name(s)")

    p_uninstall = sub.add_parser("uninstall", aliases=["un"], help="uninstall skills")
    p_uninstall.add_argument(
        "-g",
        "--global",
        action="store_true",
        dest="is_global",
        help="uninstall globally",
    )
    p_uninstall.add_argument("skills", nargs="+", help="skill name(s)")

    sub.add_parser("status", aliases=["st"], help="alias for 'list --installed'")

    # Library
    p_add = sub.add_parser("add", help="add skill repo or single skill to library")
    p_add.add_argument(
        "source",
        help="git URL, owner/repo, local path, or .md URL (single skill)",
    )
    p_add.add_argument("--npx", action="store_true", help="delegate to npx skills add")
    p_add.add_argument("--force", action="store_true", help="overwrite existing")

    p_remove = sub.add_parser("remove", aliases=["rm"], help="remove from library")
    p_remove.add_argument("name", help="repo/folder name in library/")

    p_update = sub.add_parser("update", help="update library repos")
    p_update.add_argument("name", nargs="?", help="specific repo (default: all)")

    # Security
    p_scan = sub.add_parser("scan", help="scan skill for security issues")
    p_scan.add_argument("skill", nargs="?", help="skill name")
    p_scan.add_argument("--all", action="store_true", help="scan all skills")
    p_scan.add_argument(
        "--format", choices=["markdown", "json", "sarif"], default="markdown"
    )

    # Infra
    p_router = sub.add_parser("router", help="rebuild skill router")
    p_router.add_argument("--dry-run", action="store_true")

    sub.add_parser("doctor", help="diagnose issues")

    if argcomplete:
        argcomplete.autocomplete(parser)

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        return 0

    if args.skills_dir:
        global SKILLS_DIR, LIBRARY_DIR, ROUTER_DIR, ROUTER_FILE
        SKILLS_DIR = args.skills_dir.resolve()
        LIBRARY_DIR = SKILLS_DIR.parent / "_library"
        ROUTER_DIR = SKILLS_DIR / "_router"
        ROUTER_FILE = ROUTER_DIR / "SKILL.md"

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
    )

    cmds = {
        "list": cmd_list,
        "ls": cmd_list,
        "info": cmd_info,
        "install": cmd_install,
        "i": cmd_install,
        "uninstall": cmd_uninstall,
        "un": cmd_uninstall,
        "status": cmd_status,
        "st": cmd_status,
        "add": cmd_add,
        "remove": cmd_remove,
        "rm": cmd_remove,
        "update": cmd_update,
        "scan": cmd_scan,
        "router": cmd_router,
        "doctor": cmd_doctor,
    }

    return cmds[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
