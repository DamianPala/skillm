import json
import os
import re
from collections.abc import Iterable
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path

from skillm.backend.fsutil import _atomic_write
from skillm.backend.links import TargetOptions
from skillm.backend.paths import get_paths
from skillm.backend.paths import home_short
from skillm.backend.usage.readers import SHELF_PREFIX
from skillm.core.errors import CliError
from skillm.core.errors import KIND_PRECONDITION_FAILED
from skillm.core.output import _CONTROL_CHARS
from skillm.core.output import log

# --- Shelves ---
# The shelf state file, the generator of both shelf forms, and `shelve` /
# `unshelve` (R11 to R18, R37 to R40). The commands are thin: `shelve_skill`,
# `unshelve_skill` and `take_off_shelf` take no argparse namespace, so `apply` and
# the dashboard can call them. An interrupted call is finished by running it again
# (R18): the order of the writes below is what makes that true.

SHELF_STATE_VERSION = 1
SHELF_DESCRIPTION_LIMIT = 1024  # R14
SHELF_FORM_SHARED = "shared"  # R39: Codex and Antigravity read it
SHELF_FORM_CLAUDE = "claude"  # R40: Claude Code reads it
_TOPIC_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
# A name that goes into a shelf description is held to the Agent Skills name
# alphabet, so a third-party skill's name cannot carry text into a shelf.
_SHELF_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_PATHS_NOTE = "The skill's relative paths resolve from its folder."
_SHELF_TMP_NAME = ".SKILL.md.skillm-tmp"


@dataclass(frozen=True)
class ShelfEntry:
    """One shelved skill: its name, its folder (what the shelf link points to)."""

    name: str
    folder: str  # absolute path of the skill folder or its vetted copy
    topic: str
    hint: str | None = None


@dataclass
class ShelfState:
    """The state file: entries by skill name, and a lead sentence per topic."""

    entries: dict[str, ShelfEntry] = field(default_factory=dict)
    leads: dict[str, str] = field(default_factory=dict)

    def topics(self) -> list[str]:
        return sorted({e.topic for e in self.entries.values()})

    def topic_entries(self, topic: str) -> list[ShelfEntry]:
        return sorted(
            (e for e in self.entries.values() if e.topic == topic),
            key=lambda e: e.name,
        )

    def lead(self, topic: str) -> str:
        """The topic's lead sentence (R38), the default when none was set."""
        return self.leads.get(topic) or f"{topic} skills, by name."

    def copy(self) -> "ShelfState":
        return ShelfState(dict(self.entries), dict(self.leads))

    def document(self) -> dict[str, object]:
        topics = self.topics()
        entries: dict[str, object] = {}
        for name in sorted(self.entries):
            e = self.entries[name]
            item: dict[str, object] = {"folder": e.folder, "topic": e.topic}
            if e.hint:
                item["hint"] = e.hint
            entries[name] = item
        return {
            "version": SHELF_STATE_VERSION,
            "topics": {t: {"lead": self.leads[t]} for t in topics if t in self.leads},
            "entries": entries,
        }


def _single_line(text: str) -> str:
    return " ".join(text.split())


# Claude Code expands `$ARGUMENTS`, `$0` and `` !`command` `` in a skill body, so the
# owner's hint and lead text must not carry either character into a shelf.
_SHELF_ACTIVE_CHARS = re.compile(r"[`$]")


def _text_problem(text: object) -> bool:
    """True unless `text` is a non-empty single line without control characters or
    a character a harness expands (`_SHELF_ACTIVE_CHARS`)."""
    return (
        not isinstance(text, str)
        or not text
        or text != _single_line(text)
        or bool(_CONTROL_CHARS.search(text))
        or bool(_SHELF_ACTIVE_CHARS.search(text))
    )


def _parse_entry(name: object, raw: object) -> ShelfEntry | str:
    """One entry of the state file, or why it is bad."""
    if not isinstance(name, str) or not _SHELF_SKILL_NAME_RE.match(name):
        return f"has an entry with the bad name {name!r}"
    if not isinstance(raw, dict):
        return f"has the entry '{name}' that is not an object"
    folder, topic, hint = raw.get("folder"), raw.get("topic"), raw.get("hint")
    if not isinstance(folder, str) or not os.path.isabs(folder):
        return f"has the entry '{name}' without an absolute folder"
    if not isinstance(topic, str) or not _TOPIC_RE.match(topic):
        return f"has the entry '{name}' without a valid topic"
    if hint is not None and _text_problem(hint):
        return f"has the entry '{name}' with a bad hint"
    return ShelfEntry(name, folder, topic, hint)


def parse_shelf_state(data: object) -> ShelfState | str:
    """The state from parsed JSON, or why it is bad (R17)."""
    if not isinstance(data, dict):
        return "is not a JSON object"
    if data.get("version", SHELF_STATE_VERSION) != SHELF_STATE_VERSION:
        return f"has the unknown version {data.get('version')!r}"
    raw_entries, raw_topics = data.get("entries", {}), data.get("topics", {})
    if not isinstance(raw_entries, dict) or not isinstance(raw_topics, dict):
        return "has entries or topics that are not objects"
    state = ShelfState()
    for name, raw in raw_entries.items():
        entry = _parse_entry(name, raw)
        if isinstance(entry, str):
            return entry
        state.entries[entry.name] = entry
    for topic, raw in raw_topics.items():
        problem = _parse_lead(state, topic, raw)
        if problem:
            return problem
    return state


def _parse_lead(state: ShelfState, topic: object, raw: object) -> str | None:
    """Read one topic's lead into `state`; why it is bad, or None."""
    lead = raw.get("lead") if isinstance(raw, dict) else None
    if not isinstance(topic, str) or not _TOPIC_RE.match(topic):
        return f"has the bad topic {topic!r}"
    if _text_problem(lead):
        return f"has the topic '{topic}' without a valid lead"
    state.leads[topic] = str(lead)
    return None


def _state_error(path: Path, why: str) -> CliError:
    return CliError(
        KIND_PRECONDITION_FAILED,
        f"the shelf state {home_short(path)} {why}; nothing was changed",
        hint="Fix or move the file by hand: skillm never resets it",
    )


def load_shelf_state() -> ShelfState | CliError:
    """Read the state file: empty without a file; a corrupt file is an error and is
    never reset (R17)."""
    path = get_paths().shelf_state
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ShelfState()
    except (OSError, ValueError) as err:
        return _state_error(
            path,
            f"cannot be read ({getattr(err, 'strerror', None) or 'not valid JSON'})",
        )
    parsed = parse_shelf_state(data)
    return _state_error(path, parsed) if isinstance(parsed, str) else parsed


def save_shelf_state(state: ShelfState) -> None:
    path = get_paths().shelf_state
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(state.document(), indent=2, ensure_ascii=False) + "\n"
    _atomic_write(path, text, 0o600)


# The generator.


def _shelf_link_dir() -> str:
    """The absolute shelf link folder every shelf states its paths from (R15)."""
    return os.path.abspath(get_paths().shelf_links)


def _entry_label(entry: ShelfEntry) -> str:
    return f"{entry.name} ({entry.hint})" if entry.hint else entry.name


def shelf_description(form: str, lead: str, entries: Sequence[ShelfEntry]) -> str:
    """The description of one shelf form (R39, R40); entries sorted by name (R13)."""
    listed = ", ".join(_entry_label(e) for e in entries)
    if form == SHELF_FORM_CLAUDE:
        how = "To use one, invoke this skill with the skill's name as its argument."
    else:
        how = (
            f"If a task fits one, read {_shelf_link_dir()}/[name]/SKILL.md directly "
            "and follow it; you need not open this skill first."
        )
    return f"{lead} {how} Skills: {listed}."


def shelf_body(form: str, entries: Sequence[ShelfEntry]) -> str:
    links = _shelf_link_dir()
    listing = "\n".join(f"- {_entry_label(e)}" for e in entries)
    if form == SHELF_FORM_CLAUDE:
        return (
            f"Read `{links}/$0/SKILL.md` now and follow it.\n\n{_PATHS_NOTE}\n\n"
            f"Skills, for a call without a name:\n\n{listing}\n"
        )
    return (
        f"If a task fits one of the skills below, read `{links}/[name]/SKILL.md` "
        f"directly and follow it; you need not open this skill first.\n\n"
        f"{_PATHS_NOTE}\n\nSkills:\n\n{listing}\n"
    )


def render_shelf(
    form: str, topic: str, lead: str, entries: Sequence[ShelfEntry]
) -> tuple[str, str]:
    """(description, whole SKILL.md text) of one shelf; the same entries give the
    same bytes (R13)."""
    description = shelf_description(form, lead, entries)
    quoted = "'" + description.replace("'", "''") + "'"  # YAML single-quoted
    head = f"---\nname: {SHELF_PREFIX}{topic}\ndescription: {quoted}\n---\n\n"
    return description, head + shelf_body(form, entries)


def live_entries(state: ShelfState, topic: str) -> list[ShelfEntry]:
    """The topic's entries whose folder still exists; a missing one stays out of
    the shelf (R16)."""
    return [e for e in state.topic_entries(topic) if os.path.isdir(e.folder)]


def _shelf_install_folders() -> list[tuple[str, Path]]:
    """(form, folder) a shelf is written to: the Claude Code folder when its parent
    exists, the shared folder always (R11)."""
    paths = get_paths()
    found = [(SHELF_FORM_SHARED, paths.shared_skills)]
    if paths.claude_config.is_dir():
        found.insert(0, (SHELF_FORM_CLAUDE, paths.claude_skills))
    return found


def check_shelf_sizes(state: ShelfState, topics: Iterable[str]) -> CliError | None:
    """R14: the error when a description of one of `topics` would pass the limit."""
    for topic in sorted(set(topics)):
        live = live_entries(state, topic)
        for form in (SHELF_FORM_SHARED, SHELF_FORM_CLAUDE):
            length = (
                len(shelf_description(form, state.lead(topic), live)) if live else 0
            )
            if length > SHELF_DESCRIPTION_LIMIT:
                return CliError(
                    KIND_PRECONDITION_FAILED,
                    f"the shelf '{topic}' would have a description of {length} "
                    f"characters, over the {SHELF_DESCRIPTION_LIMIT} limit; "
                    "nothing was changed",
                    hint="Put the skill on another topic, or shorten the hints",
                )
    return None


@dataclass(frozen=True)
class ShelfFile:
    """One generated shelf skill file."""

    topic: str
    form: str
    path: Path
    length: int  # characters of its description
    status: str  # written | removed

    def as_dict(self) -> dict[str, object]:
        return {
            "topic": self.topic,
            "form": self.form,
            "path": str(self.path),
            "description_length": self.length,
            "status": self.status,
        }


def _write_shelf_skill(folder: Path, text: str) -> None:
    if folder.is_symlink():
        raise OSError(f"{home_short(folder)} is a link, not writing through it")
    folder.mkdir(parents=True, exist_ok=True)
    _atomic_write(folder / "SKILL.md", text, 0o644)


def _remove_shelf_skill(folder: Path) -> bool:
    """Remove a generated shelf skill; True when one was there."""
    if folder.is_symlink() or not folder.is_dir():
        return False
    for name in ("SKILL.md", _SHELF_TMP_NAME):
        (folder / name).unlink(missing_ok=True)
    try:
        folder.rmdir()
    except OSError:
        log.warning(f"{home_short(folder)} holds other files, left in place")
    return True


def write_shelves(state: ShelfState, retired: Iterable[str] = ()) -> list[ShelfFile]:
    """Generate every shelf from `state` alone (R17); remove the shelf of each topic
    in `retired` or without a live entry (R12, R16). Each file is replaced
    atomically (R18). Raises OSError."""
    done: list[ShelfFile] = []
    written: set[str] = set()
    for topic in state.topics():
        live = live_entries(state, topic)
        for form, folder in _shelf_install_folders() if live else []:
            description, text = render_shelf(form, topic, state.lead(topic), live)
            target = folder / f"{SHELF_PREFIX}{topic}"
            _write_shelf_skill(target, text)
            done.append(
                ShelfFile(topic, form, target / "SKILL.md", len(description), "written")
            )
            written.add(topic)
    paths = get_paths()
    for topic in sorted((set(retired) | set(state.topics())) - written):
        for form, folder in (
            (SHELF_FORM_CLAUDE, paths.claude_skills),
            (SHELF_FORM_SHARED, paths.shared_skills),
        ):
            target = folder / f"{SHELF_PREFIX}{topic}"
            if _remove_shelf_skill(target):
                done.append(ShelfFile(topic, form, target / "SKILL.md", 0, "removed"))
    return done


# Commands.


@dataclass(frozen=True)
class ShelveRequest:
    name: str
    topic: str
    from_repo: str | None = None
    hint: str | None = None
    about: str | None = None
    force: bool = False
    confirm: bool = False  # --confirm[=ID], for a library skill (R10k)
    confirm_id: str | None = None
    eu: bool = False  # --eu: the model scan goes to the EU endpoint (R10e)
    repeat_flags: tuple[str, ...] = ()  # the flags a printed confirm command carries

    def target_options(self) -> TargetOptions:
        return TargetOptions(
            force=self.force,
            confirm=self.confirm,
            confirm_id=self.confirm_id,
            eu=self.eu,
            command="shelve",
            repeat_flags=self.repeat_flags,
        )
