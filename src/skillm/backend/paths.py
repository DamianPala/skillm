import json
import os
from dataclasses import dataclass
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any

# --- Paths ---

# Set by main() from --skills-dir; None means the default sources folder.
_sources_override: Path | None = None


@dataclass(frozen=True)
class Paths:
    """Every location skillm reads or writes, derived from one home folder.

    Build it with get_paths() at call time, never at import, so a changed HOME,
    CLAUDE_CONFIG_DIR or CODEX_HOME is honoured.
    """

    home: Path
    sources: Path
    claude_config: Path
    codex_home: Path

    @property
    def agents(self) -> Path:
        return self.home / ".agents"

    @property
    def skillm(self) -> Path:
        """The one folder skillm writes for itself (spec Terms)."""
        return self.agents / "_skillm"

    @property
    def library(self) -> Path:
        return self.skillm / "library"

    @property
    def vetted(self) -> Path:
        return self.skillm / "vetted"

    @property
    def rescued(self) -> Path:
        return self.skillm / "rescued"

    @property
    def shelf_links(self) -> Path:
        return self.skillm / "shelf"

    @property
    def lock_file(self) -> Path:
        return self.skillm / "lock.json"

    @property
    def shelf_state(self) -> Path:
        return self.skillm / "shelves.json"

    @property
    def action_log(self) -> Path:
        return self.skillm / "actions.jsonl"

    @property
    def notes(self) -> Path:
        return self.skillm / "notes.json"

    @property
    def claude_skills(self) -> Path:
        """Claude Code folder: $CLAUDE_CONFIG_DIR/skills, else ~/.claude/skills."""
        return self.claude_config / "skills"

    @property
    def shared_skills(self) -> Path:
        return self.agents / "skills"

    @property
    def old_library(self) -> Path:
        """Pre-0.2 library place, only read by the layout migration."""
        return self.agents / "_library"

    @property
    def old_shelf(self) -> Path:
        """Pre-0.2 shelf place, only read by the layout migration."""
        return self.agents / "shelf"

    @property
    def antigravity_conversations(self) -> Path:
        """Antigravity's conversation databases (R24c, read-only)."""
        return self.home / ".gemini" / "antigravity-cli" / "conversations"

    @property
    def usage_cache(self) -> Path:
        """What the usage readers took from each session file, by path, size and
        modification time (R45); safe to delete, it is rebuilt."""
        return self.skillm / "usage-cache.json"


def get_paths() -> Paths:
    home = Path.home()
    claude_env = os.environ.get("CLAUDE_CONFIG_DIR")
    codex_env = os.environ.get("CODEX_HOME")
    return Paths(
        home=home,
        sources=_sources_override or home / ".agents" / "sources",
        claude_config=Path(claude_env) if claude_env else home / ".claude",
        codex_home=Path(codex_env) if codex_env else home / ".codex",
    )


def set_sources_dir(path: Path | None) -> None:
    """Override the sources folder (--skills-dir); None restores the default."""
    global _sources_override
    _sources_override = path


def append_action_log(
    action: str,
    skill: str,
    folder: Path | str,
    target: Path | str,
    when: datetime | None = None,
) -> None:
    """Append one JSON line per change to the action log (spec R26a).

    Fields: time (UTC, ISO 8601), action, skill, folder (where the change was
    made), target (what the link points to, or the item acted on). The line is
    written with one O_APPEND write, so concurrent writers do not interleave.
    """
    stamp = (when or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    record = {
        "time": stamp,
        "action": action,
        "skill": skill,
        "folder": str(folder),
        "target": str(target),
    }
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    log_file = get_paths().action_log
    log_file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(log_file, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        written = os.write(fd, line)
        if written != len(line):
            # A short write would glue the next record onto a cut line.
            raise OSError(
                f"action log: wrote {written} of {len(line)} bytes to {log_file}"
            )
    finally:
        os.close(fd)


def read_action_log() -> list[dict[str, Any]]:
    """The action log's records, oldest first (R26a).

    A missing log is an empty list and a malformed line is skipped. A log that exists
    but cannot be read raises OSError, so a caller that needs every record can refuse.
    """
    try:
        text = get_paths().action_log.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    records: list[dict[str, Any]] = []
    # Records end at a line feed only: a name may hold U+2028 or a lone CR, which
    # `splitlines()` would cut a record at.
    for line in text.split("\n"):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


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
ESTIMATE_READ_MAX = 1024 * 1024  # bytes of a SKILL.md a token estimate reads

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


def _agent_global_dir(agent: str) -> Path | None:
    """Resolve global skills dir for an agent, respecting env var overrides."""
    paths = get_paths()
    if agent == "claude-code":
        return paths.claude_skills
    if agent == "codex":
        return paths.codex_home / "skills"
    if agent == "windsurf":
        return paths.home / ".codeium" / "windsurf" / "skills"
    rel = AGENT_CONFIGS.get(agent)
    if rel:
        return paths.home / rel
    return None


def home_short(p: Path) -> str:
    return str(p).replace(str(get_paths().home), "~")
