import logging
from pathlib import Path

from skillm.backend.migration import _refuse_unsafe_managed_folders
from skillm.backend.migration import migrate_old_layout
from skillm.backend.paths import set_sources_dir
from skillm.backend.trash import require_trash
from skillm.core.errors import refuse_unsupported_dry_run
from skillm.core.errors import run_context


def prepare_command(
    *, command: str, skills_dir: Path | None, verbose: bool, writes: bool, go: bool
) -> int:
    """Prepare a parsed invocation and return a nonzero exit code if it must stop."""
    refuse_unsupported_dry_run(command)
    if skills_dir:
        set_sources_dir(skills_dir.resolve())

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
    )

    # `apply` without --go only prints its plan (R27), so it writes nothing.
    writes = writes and not (
        command == "apply" and not (go and not run_context().dry_run)
    )
    if writes and _refuse_unsafe_managed_folders():
        return 1
    if command == "remove" and not require_trash("remove"):
        return 1  # R27b: before the migration moves anything
    if writes and command == "apply" and not require_trash("apply"):
        return 1  # R27b, R41: before the migration moves anything
    # R48: only a command that writes moves old folders.
    # A preview (--dry-run) writes nothing, the migration included.
    if writes and not run_context().dry_run and migrate_old_layout():
        return 1
    return 0
