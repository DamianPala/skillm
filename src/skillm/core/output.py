import json
import logging
import re
import shlex
import sys
from collections.abc import Mapping, Sequence

from skillm.core.errors import ASK_OWNER_LINE, KIND_CONFIRMATION_REQUIRED, CliError, run_context

log = logging.getLogger(__name__)

# C0 and C1 controls except LF and TAB, the line and paragraph separators, and the
# bidirectional controls that reorder what a terminal shows.
_CONTROL_CHARS = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]"
)


def _escape_one(char: str) -> str:
    code = ord(char)
    return f"\\x{code:02x}" if code < 0x100 else f"\\u{code:04x}"


def escape_controls(text: str) -> str:
    """Show ESC, C1, bidi and other control characters as text (O3d); keep LF and TAB."""
    return _CONTROL_CHARS.sub(lambda m: _escape_one(m.group()), text)


def scanner_text(text: str) -> str:
    """Text a scanner or a model produced, on one line: every control character,
    newline and bidi mark is a visible escape, so it cannot pass for a line the
    program wrote."""
    return escape_controls(text.replace("\n", "\\n").replace("\t", "\\t"))


def emit_result(data: Mapping[str, object], text: str = "") -> None:
    """Write the result of a command to stdout: JSON with --json, else `text`."""
    ctx = run_context()
    if ctx.json_output or ctx.json_default:
        sys.stdout.write(json.dumps(data, ensure_ascii=True) + "\n")
    elif text:
        print(escape_controls(text))


def _human_error(err: CliError) -> str:
    lines = [f"Error: {escape_controls(err.message)}"]
    if err.hint:
        lines.append(escape_controls(err.hint))
    if err.next_argv:
        lines.append("Next: " + " ".join(shlex.quote(a) for a in err.next_argv))
    return "\n".join(lines)


def emit_error(err: CliError) -> int:
    """Write the error to stderr and return its exit code.

    The F3 object is the last stderr line when JSON is selected or stderr is not a
    terminal (F2b); at a terminal the same facts print as plain lines.
    """
    ctx = run_context()
    if ctx.json_output or ctx.json_default or not sys.stderr.isatty():
        line = json.dumps(err.document(), ensure_ascii=True)
    else:
        line = _human_error(err)
    sys.stderr.write(line + "\n")
    return err.exit_code


def fail(err: CliError) -> int:
    """For commands that return codes: emit the error and give the exit code."""
    return emit_error(err)


def preview_fields(
    targets: Sequence[str], confirmation_items: Sequence[str] = ()
) -> dict[str, object]:
    return {
        "targets": list(dict.fromkeys([*confirmation_items, *targets])),
        "requires_confirmation": bool(confirmation_items),
    }


def require_yes(action: str, cost_note: str, items: Sequence[str] = ()) -> bool:
    """The R46 gate; call after every other check, before the first side effect.

    Returns True when `--yes` was given (go on). Returns False under `--dry-run`
    (the command previews and changes nothing, R3c). Otherwise raises
    `confirmation_required` (exit 1) with the line "ask the owner in this
    conversation before re-running with `--yes`" and no `next`, so the refusal
    never hands over the consent (D9c).
    """
    ctx = run_context()
    if ctx.dry_run:
        return False
    if ctx.yes:
        return True
    message = f"{action} needs the owner's yes: {cost_note}"
    if items:
        message += f" (would change: {', '.join(items)})"
    raise CliError(
        KIND_CONFIRMATION_REQUIRED,
        message,
        hint=ASK_OWNER_LINE,
        action="user",
        context={"would_change": list(items), "cost": cost_note},
    )
