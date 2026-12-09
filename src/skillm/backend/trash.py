import os
import stat
from pathlib import Path

import send2trash

from skillm.backend.paths import get_paths, home_short
from skillm.core.output import log, scanner_text


def trash_problem(path: Path) -> str | None:
    """Remove a link or send other paths to the trash; return an escaped failure line."""
    is_link = is_link_path(path)
    try:
        if is_link:
            _remove_link_path(path)
        else:
            send2trash.send2trash(str(path))
    except Exception as err:
        reason = scanner_text(str(err) or type(err).__name__)
        if is_link:
            return f"could not remove {scanner_text(home_short(path))}: {reason}"
        return f"could not send {scanner_text(home_short(path))} to the trash: {reason}"
    return None


def trash_path(path: Path) -> bool:
    """`trash_problem` that logs the failure and returns whether the path went."""
    problem = trash_problem(path)
    if problem is not None:
        log.error(problem)
    return problem is None


def is_link_path(path: Path) -> bool:
    """Check a symlink or Windows junction without following it."""
    return path.is_symlink() or os.path.isjunction(path)


def link_target_text(path: Path) -> str:
    """Return the link's own target text for the action log, without resolving it."""
    return os.readlink(path)


def _remove_link_path(path: Path) -> None:
    """Remove the link itself, leaving its target untouched."""
    if os.path.isjunction(path):
        os.rmdir(path)
    else:
        os.unlink(path)


def link_free_problem(path: Path, home: Path) -> str | None:
    """Why `path` is not a real folder reached without a link, else None.

    Every component from the home folder down to `path` is looked at with `lstat`;
    a missing component ends the check with None, since nothing is there to follow.
    A path outside the home folder (a `CLAUDE_CONFIG_DIR`, say) is judged by every
    component from the filesystem root down.
    """
    try:
        parts = path.relative_to(home).parts
        chain = [home.joinpath(*parts[:i]) for i in range(1, len(parts) + 1)]
    except ValueError:
        chain = [p for p in reversed(path.parents) if p != Path(p.anchor)] + [path]
    for part in chain:
        try:
            mode = os.lstat(part).st_mode
        except FileNotFoundError:
            return None
        except OSError as err:
            return f"{part}: {err.strerror or err}"
        if stat.S_ISLNK(mode):
            return f"{part} is a link"
        if not stat.S_ISDIR(mode):
            return f"{part} is not a folder"
    return None


def _add_owner_write(fd: int) -> None:
    """Give an open directory or regular file the owner write bit; skip the rest."""
    mode = os.fstat(fd).st_mode
    if stat.S_ISDIR(mode) or stat.S_ISREG(mode):
        os.fchmod(fd, mode | 0o200)


def make_writable(path: Path) -> bool:
    """Give a read-only tree (a vetted copy) the owner write bit so it can be trashed.

    Refuses (False, logged) when `path` or any folder above it below the home
    folder is a link. Modes are changed through descriptors opened without
    following links, so nothing outside the tree can be touched (F6).
    """
    problem = link_free_problem(path, get_paths().home)
    if problem:
        log.error(f"Refusing to change the modes of {home_short(path)}: {problem}")
        return False
    if hasattr(os, "fwalk"):
        _make_writable_fd(path)
    else:
        _make_writable_walk(path)
    return True


def _make_writable_fd(path: Path) -> None:
    """POSIX: change modes through descriptors opened without following links."""
    for _top, _dirs, files, dirfd in os.fwalk(path, follow_symlinks=False):
        _add_owner_write(dirfd)
        for name in files:
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
            except OSError:  # a link (ELOOP) or an unreadable file: leave it
                continue
            try:
                _add_owner_write(fd)
            finally:
                os.close(fd)


def _make_writable_walk(path: Path) -> None:
    """Where `os.fwalk` is missing: walk without following links, `lstat` each entry
    and change only real directories and regular files (R41, F13)."""
    for top, dirs, files in os.walk(path, followlinks=False):
        for name in [".", *dirs, *files]:
            entry = os.path.join(top, name)
            mode = os.lstat(entry).st_mode
            if stat.S_ISDIR(mode) or stat.S_ISREG(mode):
                os.chmod(entry, mode | 0o200)
