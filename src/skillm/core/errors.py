from collections.abc import Sequence
from dataclasses import dataclass

# --- CLI standard layer ---
# Output and errors, exit codes, global flags, the confirmation gate and the
# introspection command, per CLI Design Standard 0.2.0-draft.12 (spec R42, R46,
# R49). Later slices call emit_result, emit_error/fail, CliError, require_yes
# and register_command_meta; they do not print results or exit codes themselves.

STANDARD_NAME = "cli-design-standard"
STANDARD_VERSION = "0.2.0-draft.12"
SCHEMA_VERSION = "1"
SCHEMA_COMMAND = "schema"

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2
# F1a table; keys are decimal strings, as D6 `exit_codes` wants.
EXIT_CODES: dict[str, str] = {
    str(EXIT_OK): "success",
    str(EXIT_FAILURE): "failure",
    str(EXIT_USAGE): "usage error",
}

# Error kinds with a shared meaning (F3c). Any other kind is tool-defined.
KIND_INVALID_INPUT = "invalid_input"
KIND_NOT_FOUND = "not_found"
KIND_CONFLICT = "conflict"
KIND_PERMISSION_DENIED = "permission_denied"
KIND_UNAUTHENTICATED = "unauthenticated"
KIND_TIMEOUT = "timeout"
KIND_UNAVAILABLE = "unavailable"
KIND_OUTCOME_UNKNOWN = "outcome_unknown"
KIND_INTERRUPTED = "interrupted"
KIND_CURSOR_UNAVAILABLE = "cursor_unavailable"
KIND_CONFIRMATION_REQUIRED = "confirmation_required"
KIND_OPERATION_FAILED = "operation_failed"
KIND_PRECONDITION_FAILED = "precondition_failed"
STANDARD_KINDS = frozenset(
    {
        KIND_INVALID_INPUT,
        KIND_NOT_FOUND,
        KIND_CONFLICT,
        KIND_PERMISSION_DENIED,
        KIND_UNAUTHENTICATED,
        KIND_TIMEOUT,
        KIND_UNAVAILABLE,
        KIND_OUTCOME_UNKNOWN,
        KIND_INTERRUPTED,
        KIND_CURSOR_UNAVAILABLE,
        KIND_CONFIRMATION_REQUIRED,
        KIND_OPERATION_FAILED,
        KIND_PRECONDITION_FAILED,
    }
)
# Tool-defined kinds (unprefixed, never one of STANDARD_KINDS).
KIND_ISSUES_FOUND = "issues_found"  # doctor found problems
KIND_SCAN_BLOCKED = "scan_blocked"  # a scan refused the skill; no confirmation helps
KIND_SCAN_FLAGGED = "scan_flagged"  # a warn or incomplete result waits for the owner
KIND_SCAN_FAILED = "scan_failed"  # a scan gave no result; retry, nothing was stored
KIND_NOT_INSTALLED = "not_installed"  # a library skill has no vetted copy yet (R19b)
KIND_VETTED_CHANGED = "vetted_changed"  # a vetted copy fails its hash check (R19b)
KIND_VETTED_MISSING = "vetted_missing"  # a recorded vetted copy is gone (R19c)
TOOL_KINDS = frozenset(
    {
        KIND_ISSUES_FOUND,
        KIND_SCAN_BLOCKED,
        KIND_SCAN_FLAGGED,
        KIND_SCAN_FAILED,
        KIND_NOT_INSTALLED,
        KIND_VETTED_CHANGED,
        KIND_VETTED_MISSING,
    }
)

# R46: the line every `--yes` refusal carries, so an agent asks the owner first.
ASK_OWNER_LINE = "ask the owner in this conversation before re-running with `--yes`"


def exit_code_for(kind: str) -> int:
    """Exit code of a failure: the kind carries the cause, the code the class (F1d)."""
    return EXIT_USAGE if kind == KIND_INVALID_INPUT else EXIT_FAILURE


class CliError(Exception):
    """A failure with a stable `kind`; main() turns it into the F3 envelope."""

    def __init__(
        self,
        kind: str,
        message: str,
        *,
        hint: str | None = None,
        next_argv: Sequence[str] | None = None,
        context: dict[str, object] | None = None,
        action: str | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.hint = hint
        self.next_argv = list(next_argv) if next_argv else None
        self.context = context
        self.action = action
        self.retryable = retryable

    @property
    def exit_code(self) -> int:
        return exit_code_for(self.kind)

    def with_completed(self, targets: Sequence[str]) -> "CliError":
        """Identify the observed effects that survived a later failure (F4b)."""
        if targets:
            self.context = {**(self.context or {}), "completed": list(dict.fromkeys(targets))}
        return self

    def document(self) -> dict[str, dict[str, object]]:
        """The F3a envelope: one top-level `error` object."""
        body: dict[str, object] = {"kind": self.kind, "message": self.message}
        if self.retryable is not None:
            body["retryable"] = self.retryable
        if self.action:
            body["action"] = self.action
        if self.hint:
            body["hint"] = self.hint
        if self.next_argv:
            body["next"] = self.next_argv
        if self.context:
            body["context"] = self.context
        return {"error": body}


@dataclass
class RunContext:
    """The global flags of the running call, set once by main()."""

    json_output: bool = False
    # JSON because the command's non-TTY default says so and stdout is not a terminal
    # (O2c); the error is then the F3 object too (F2b).
    json_default: bool = False
    yes: bool = False
    dry_run: bool = False
    argv: tuple[str, ...] = ()


_run_context = RunContext()


def run_context() -> RunContext:
    return _run_context


def set_run_context(ctx: RunContext) -> None:
    global _run_context
    _run_context = ctx


# --- CLI standard layer: command metadata ---


@dataclass(frozen=True)
class CommandMeta:
    """What the parser cannot say about a command (D6b, D7, B2)."""

    effects: str  # read_only | idempotent | non_idempotent (R1a)
    confirm: bool = False  # a valid call may need --yes (R3a)
    interactive: bool = False
    conforming: bool = True
    output: dict[str, object] | None = None  # O4 schema of the JSON result
    output_description: str | None = None
    exit_codes: dict[str, str] | None = None
    # O2a: only when the command's default differs from the tool-wide one.
    format_defaults: dict[str, str] | None = None
    retained: str | None = None  # why a non-conforming command stays (B2a)


EFFECTS = ("read_only", "idempotent", "non_idempotent")
COMMAND_META: dict[str, CommandMeta] = {}


def register_command_meta(name: str, meta: CommandMeta) -> None:
    """Describe the command `name` (its full path) for `skillm schema`."""
    if meta.effects not in EFFECTS:
        raise ValueError(f"{name}: effects must be one of {EFFECTS}")
    COMMAND_META[name] = meta


# O2a, O2c: text at a terminal, JSON when stdout is not one, for every command that has
# JSON output (action commands too). A command that differs declares its own pair.
TOOL_FORMAT_DEFAULTS = {"tty": "text", "non_tty": "json"}
TEXT_FORMAT_DEFAULTS = {"tty": "text", "non_tty": "text"}

FALLBACK_META = CommandMeta(
    effects="non_idempotent",
    conforming=False,
    retained="not described yet: no register_command_meta call",
    format_defaults=TEXT_FORMAT_DEFAULTS,
)


def refuse_unsupported_dry_run(command: str) -> None:
    """A mutating command that does not honor --dry-run yet must not run under it (R4b)."""
    meta = COMMAND_META.get(command, FALLBACK_META)
    if run_context().dry_run and meta.effects != "read_only" and not meta.conforming:
        raise CliError(
            KIND_INVALID_INPUT,
            f"skillm {command}: --dry-run is not supported by this command yet",
            hint="Nothing was changed; this command has no preview yet",
        )
