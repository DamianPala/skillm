import logging
from pathlib import Path

from skillm.backend.apply import apply_trash_problem
from skillm.backend.fsutil import _resolve_path
from skillm.backend.migration import _refuse_unsafe_managed_folders, migrate_old_layout
from skillm.backend.paths import set_sources_dir
from skillm.backend.trash import require_trash
from skillm.core.errors import refuse_unsupported_dry_run, run_context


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
    if writes and _refuse_unsafe_managed_folders():
        return 1
    if command == "remove" and not require_trash("remove"):
        return 1  # R27b: before the migration moves anything
    if command == "apply" and go and (problem := apply_trash_problem()):
        raise problem  # R27b, R41: before the migration moves anything
    # R48: only a command that writes moves old folders.
    # A preview (--dry-run) writes nothing, the migration included.
    if writes and migrate_old_layout(dry_run=run_context().dry_run):
        return 1
    return 0
