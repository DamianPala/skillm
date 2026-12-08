import re
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path

from skillm.backend.fsutil import _WINDOWS_RESERVED

# --- Data ---

# Skill.source of a skill found only in a project root install folder (R19)
SOURCE_PROJECT = "project"


@dataclass
class Skill:
    name: str
    path: Path
    description: str | None = None
    source: str = "local"
    helpers: list[str] = field(default_factory=list)
    frontmatter: dict[str, str] = field(default_factory=dict)
    shadowed: bool = False  # set by mark_shadowed(): another skill of this name wins
    name_rejected: bool = (
        False  # the frontmatter name was unsafe; the folder name is used
    )

    @property
    def origin(self) -> str:
        """`third-party` for a library skill, `project` for one found only in the
        project root's install folders (a cloned repo controls them, R19), `own` for
        every other (Terms, D99)."""
        if self.source == "library":
            return "third-party"
        return "project" if self.source == SOURCE_PROJECT else "own"


# --- Core ---


# F10: the frontmatter is read from at most this much of a SKILL.md, so a hostile
# file cannot make the parser slow; a block that does not close inside it is no
# frontmatter.
FRONTMATTER_MAX_BYTES = 64 * 1024
FRONTMATTER_MAX_LINES = 1000

_BLOCK_HEADER = re.compile(r"^([|>])[+-]?[0-9]?[+-]?\s*(#.*)?$")


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip())


def _read_block_scalar(
    lines: list[str], i: int, key_indent: int, header: str
) -> tuple[str, int]:
    """Read a YAML block scalar body that starts at lines[i].

    The body is every following blank line or line indented deeper than the key.
    Folded (`>`) joins the lines of a paragraph with a space and keeps a blank
    line as a newline; literal (`|`) keeps the line breaks. Chomping and indent
    indicators are accepted, but trailing newlines are always dropped.
    """
    body: list[str] = []
    while i < len(lines) and (
        not lines[i].strip() or _indent_of(lines[i]) > key_indent
    ):
        body.append(lines[i])
        i += 1
    content = [ln for ln in body if ln.strip()]
    if not content:
        return "", i
    base = min(_indent_of(ln) for ln in content)
    stripped = [ln[base:].rstrip() if ln.strip() else "" for ln in body]
    if header.startswith("|"):
        return "\n".join(stripped).strip("\n"), i
    paragraphs: list[list[str]] = [[]]
    for ln in stripped:
        if ln:
            paragraphs[-1].append(ln)
        elif paragraphs[-1]:
            paragraphs.append([])
    return "\n".join(" ".join(p) for p in paragraphs if p), i


def _find_closing_quote(text: str, quote: str, start: int = 1) -> int:
    """Index of the quote that closes a quoted string, scanning from `start`, or -1.

    `text[0]` is the opening quote when start is 1; a continuation line is scanned
    from 0.
    """
    i = start
    while i < len(text):
        ch = text[i]
        if quote == '"' and ch == "\\":
            i += 2
            continue
        if ch == quote:
            if quote == "'" and text[i + 1 : i + 2] == "'":
                i += 2
                continue
            return i
        i += 1
    return -1


def _read_quoted(lines: list[str], i: int, first: str) -> tuple[str, int]:
    """Join a quoted string that continues past its first line.

    Returns (first, i) unchanged when no later line closes the quote, so a stray
    quote cannot swallow the keys after it. The quotes stay in the result, as for
    a one-line value; find_skill removes them.
    """
    quote = first[0]
    parts = [first]
    for j in range(i, len(lines)):
        part = lines[j].strip()
        parts.append(part)
        if _find_closing_quote(part, quote, 0) != -1:
            return " ".join(p for p in parts if p), j + 1
    return first, i


def unquote(value: str) -> str:
    """Remove one pair of matching quotes around a frontmatter value."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        inner = value[1:-1]
        return inner.replace("''", "'") if value[0] == "'" else inner
    return value


def _frontmatter_lines(content: str) -> list[str] | None:
    """The lines between the opening `---` line and the next line that starts with
    `---`, found in one pass over at most FRONTMATTER_MAX_BYTES and
    FRONTMATTER_MAX_LINES; None when there is no such block inside both limits."""
    pieces = content[:FRONTMATTER_MAX_BYTES].split("\n", FRONTMATTER_MAX_LINES + 1)
    if not pieces or pieces[0].rstrip() != "---":
        return None
    body: list[str] = []
    for piece in pieces[1 : FRONTMATTER_MAX_LINES + 1]:
        line = piece.rstrip("\r")
        if line.startswith("---"):
            return body
        body.append(line)
    return None


def parse_frontmatter(content: str) -> dict[str, str]:
    """Read `key: value` lines of the leading frontmatter block (spec R33).

    A value written as a folded or literal block scalar, or as a quoted string
    over several lines, is read as its full text. A one-line value is returned
    as written, quotes included.
    """
    lines = _frontmatter_lines(content)
    if lines is None:
        return {}
    fm: dict[str, str] = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        value = value.strip()
        header = _BLOCK_HEADER.match(value)
        if header:
            value, i = _read_block_scalar(lines, i, _indent_of(line), header.group(1))
        elif not value:  # a nested mapping: its keys must not set top-level ones
            _, i = _read_block_scalar(lines, i, _indent_of(line), ">")
        elif (
            value.startswith(('"', "'")) and _find_closing_quote(value, value[0]) == -1
        ):
            value, i = _read_quoted(lines, i, value)
        fm[key.strip()] = value
    return fm


def safe_folder_name(name: str) -> bool:
    """One safe path component, for a skill name and for a folder name alike (F9).

    Not empty, hidden, over 255 characters or ending in a dot or a space; no
    separator, `..`, `:` (drive and stream syntax) or control character; and not
    a Windows reserved device name such as `CON` or `com1.txt`.
    """
    return (
        bool(name)
        and len(name) <= 255
        and not name.startswith(".")
        and not name.endswith((".", " "))
        and ".." not in name
        and not re.search(r"[/\\:\x00-\x1f\x7f]", name)
        and not _WINDOWS_RESERVED.match(name)
    )
