import logging
from pathlib import Path

from skillm.backend.apply import apply_trash_problem
from skillm.backend.discovery import managed_folder_problems
from skillm.backend.fsutil import _resolve_path
from skillm.backend.library import library_trash_problem
from skillm.backend.migration import _refuse_unsafe_managed_folders, migrate_old_layout
from skillm.backend.paths import set_sources_dir
from skillm.core.errors import (
    KIND_OPERATION_FAILED,
    KIND_PRECONDITION_FAILED,
    CliError,
    refuse_unsupported_dry_run,
    run_context,
)


def prepare_command(
    *, command: str, skills_dir: Path | None, verbose: bool, writes: bool, go: bool
) -> int:
    """Prepare a parsed invocation and return a nonzero exit code if it must stop."""
    refuse_unsupported_dry_run(command)
    if skills_dir:
        set_sources_dir(_resolve_path(skills_dir))

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
    )

    # `apply` without --go only prints its plan (R27), so it writes nothing.
    writes = writes and (command != "apply" or go)
    if command in ("add", "remove"):
        try:
            return _prepare_library_command(command)
        except OSError as err:
            raise CliError(KIND_OPERATION_FAILED, f"{command}: {err}") from err
    if writes and _refuse_unsafe_managed_folders():
        return 1
    if command == "apply" and go and (problem := apply_trash_problem()):
        raise problem  # R27b, R41: before the migration moves anything
    # R48: only a command that writes moves old folders.
    # A preview (--dry-run) writes nothing, the migration included.
    if writes and migrate_old_layout(dry_run=run_context().dry_run):
        return 1
    return 0


def _prepare_library_command(command: str) -> int:
    problems = managed_folder_problems()
    if problems:
        raise CliError(
            KIND_PRECONDITION_FAILED,
            f"Refusing to write: {problems[0]}. Resolve it by hand.",
            context={"problems": problems},
        )
    if command == "remove" and (problem := library_trash_problem("remove")):
        raise problem  # R27b: before the migration moves anything
    # The command applies the migration only after its own read-only checks pass.
    return migrate_old_layout(dry_run=True, structured=True)
