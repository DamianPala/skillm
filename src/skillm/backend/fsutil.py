import errno
import os
import re
import stat
import sys
import threading
import unicodedata
from contextlib import suppress
from pathlib import Path
from typing import Any

from skillm.backend.paths import get_paths

if sys.platform != "win32":
    import fcntl

_WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$", re.I)

# --- Copies and lock ---

# Safety ceilings for one scanned copy. Nothing is dropped to fit: a skill over a
# ceiling fails with an error, because the hash covers every file (spec R32b).
COPY_MAX_FILES = 20_000
COPY_MAX_BYTES = 512 * 1024 * 1024
COPY_MAX_ENTRIES = 100_000  # every tree entry, copied or not
COPY_MAX_PATH = 4096  # bytes in one path inside the clone
COPY_MAX_DEPTH = 64  # folder levels inside the clone
GIT_DEADLINE_SECONDS = 300.0  # all git work for one scanned copy
LOCK_MAX_BYTES = 64 * 1024 * 1024
SCAN_OUTPUT_MAX_BYTES = 256 * 1024  # stored scanner output per record
_LINK_HOPS = 40
_LINK_TEXT_MAX = 64 * 1024
_CHUNK = 1024 * 1024
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_O_BINARY = getattr(os, "O_BINARY", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
LOCK_VERSION = 1


class CopyError(Exception):
    """A scanned or vetted copy could not be made, checked or removed safely."""


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


# Names: one portable path component (R34, R35)

_WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", re.I)
# Unicode default-ignorable code points: file systems that drop them make `.g‌it`
# the same name as `.git`.
_IGNORABLE = (
    (0xAD, 0xAD),
    (0x34F, 0x34F),
    (0x61C, 0x61C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x206F),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)


def _drop_ignorable(text: str) -> str:
    return "".join(c for c in text if not any(a <= ord(c) <= b for a, b in _IGNORABLE))


def _is_git_name(part: str) -> bool:
    """True for every spelling macOS or Windows treats as the folder `.git`.

    Ignorable code points, trailing dots and spaces, case, Unicode compatibility
    forms (NFKC, which includes NFC) and the 8.3 short name `git~1` are all folded.
    """
    text = _drop_ignorable(unicodedata.normalize("NFKC", _drop_ignorable(part)))
    return text.rstrip(". ").casefold() in (".git", "git~1")


def _portable_problem(part: str) -> str | None:
    """Why `part` is not one portable path component, or None when it is."""
    if part in ("", ".", ".."):
        return "empty or a dot name"
    if any(c in part for c in "/\\:") or any(ord(c) < 32 or ord(c) == 127 for c in part):
        return "holds a separator, a colon, NUL or a control character"
    if part[-1] in ". ":
        return "ends with a dot or a space"
    if _WINDOWS_RESERVED.match(part):
        return "is a reserved Windows name"
    return None


def _check_component(part: str, what: str) -> str:
    problem = _portable_problem(part)
    if problem:
        raise CopyError(f"refusing the {what} {part!r}: it {problem}")
    return part


def _check_name(value: str, what: str) -> str:
    """A clone or skill name: one portable component, no leading dot, not `.git`."""
    _check_component(value, f"{what} name")
    if value[0] == "." or _is_git_name(value):
        raise CopyError(f"refusing the {what} name {value!r}: it starts with a dot or names git")
    return value


def _check_relpath(rel: str) -> None:
    for part in rel.split("/"):
        _check_component(part, "path component")


# Open folders: every step goes through a descriptor, so no link is ever followed

_DIR_FD = all(
    f in os.supports_dir_fd
    for f in (os.open, os.stat, os.mkdir, os.unlink, os.rmdir, os.rename, os.readlink)
)
_is_junction = getattr(os.path, "isjunction", lambda _p: False)


def _writable(mode: int) -> bool:
    return os.name == "posix" and bool(mode & 0o222)


class _Dir:
    """An open folder. On POSIX each operation is relative to its descriptor with
    `O_NOFOLLOW`, so a link swapped into a path cannot redirect it; platforms without
    descriptor-relative calls use checked paths instead (not tested off Linux)."""

    def __init__(self, path: Path, fd: int | None) -> None:
        self.path = path
        self.fd = fd

    def __enter__(self) -> "_Dir":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def _t(self, name: str) -> str:
        return name if self.fd is not None else str(self.path / name)

    def _kw(self) -> dict[str, Any]:
        return {"dir_fd": self.fd} if self.fd is not None else {}

    @staticmethod
    def _plain_folder_error(path: Path) -> CopyError:
        return CopyError(f"{path} must be a plain folder, not a link or a file")

    @classmethod
    def open_root(cls, path: Path) -> "_Dir":
        path = Path(path)
        if not _DIR_FD:
            st = os.lstat(path)
            if not stat.S_ISDIR(st.st_mode) or _is_junction(path):
                raise cls._plain_folder_error(path)
            return cls(path, None)
        try:
            fd = os.open(path, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EMLINK):
                raise cls._plain_folder_error(path) from exc
            raise
        return cls(path, fd)

    def sub(self, name: str) -> "_Dir":
        child = self.path / name
        if self.fd is None:
            return _Dir.open_root(child)
        try:
            fd = os.open(name, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=self.fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EMLINK):
                raise self._plain_folder_error(child) from exc
            raise
        return _Dir(child, fd)

    def make_sub(self, name: str, mode: int = 0o700) -> "_Dir":
        os.mkdir(self._t(name), mode, **self._kw())
        return self.sub(name)

    def create(self, name: str, mode: int) -> int:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_BINARY
        return os.open(self._t(name), flags, mode, **self._kw())

    def open_read(self, name: str) -> int:
        flags = os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_BINARY
        fd = os.open(self._t(name), flags, **self._kw())
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise CopyError(f"{self.path / name} is not a regular file")
        return fd

    def stat(self, name: str) -> os.stat_result:
        return os.stat(self._t(name), follow_symlinks=False, **self._kw())

    def names(self) -> list[str]:
        """The folder's entries, listed through a fresh descriptor.

        On Btrfs a descriptor opened before a file was created can keep listing the
        old (empty) state, so a listing never reuses `self.fd`.
        """
        if self.fd is None:
            return sorted(os.listdir(self.path))
        fresh = os.open(".", os.O_RDONLY | _O_DIRECTORY, dir_fd=self.fd)
        try:
            return sorted(os.listdir(fresh))
        finally:
            os.close(fresh)

    def readlink(self, name: str) -> str:
        return os.readlink(self._t(name), **self._kw())

    def unlink(self, name: str) -> None:
        os.unlink(self._t(name), **self._kw())

    def rmdir(self, name: str) -> None:
        os.rmdir(self._t(name), **self._kw())

    def rename(self, name: str, dest: "_Dir", new_name: str) -> None:
        if self.fd is None or dest.fd is None:
            os.rename(self.path / name, dest.path / new_name)
        else:
            os.rename(name, new_name, src_dir_fd=self.fd, dst_dir_fd=dest.fd)

    def mode(self) -> int:
        st = os.fstat(self.fd) if self.fd is not None else os.lstat(self.path)
        return st.st_mode

    def chmod_self(self, mode: int) -> None:
        if self.fd is not None:
            os.fchmod(self.fd, mode)
        else:
            os.chmod(self.path, mode)

    def chmod_file(self, name: str, mode: int) -> None:
        fd = self.open_read(name)
        try:
            os.fchmod(fd, mode) if hasattr(os, "fchmod") else os.chmod(self.path / name, mode)
        finally:
            os.close(fd)


def _remove_at(parent: _Dir, name: str, depth: int = 0) -> None:
    """Remove an entry of an open folder; a link is unlinked, never followed.

    Read-only folders are made writable through their own descriptors, so nothing
    outside the tree is ever chmod-ed.
    """
    if depth > COPY_MAX_DEPTH * 2:
        raise CopyError(f"{parent.path / name} is nested too deeply to remove")
    try:
        st = parent.stat(name)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(st.st_mode):
        parent.unlink(name)
        return
    with parent.sub(name) as child:
        child.chmod_self(0o700)
        for entry in child.names():
            _remove_at(child, entry, depth + 1)
    parent.rmdir(name)


def _remove_tree(path: Path, ignore_errors: bool = False) -> None:
    """Remove a folder, link or file at `path` (the parent's own links are trusted)."""
    parent_path = Path(os.path.realpath(path.parent))
    try:
        with _Dir.open_root(parent_path) as parent:
            _remove_at(parent, path.name)
    except (OSError, CopyError):
        if not ignore_errors:
            raise


def _make_read_only_dir(folder: _Dir, depth: int = 0) -> None:
    """Files 0444 (0555 when executable), folders 0555, each folder after its content."""
    if depth > COPY_MAX_DEPTH * 2:
        raise CopyError(f"{folder.path} is nested too deeply")
    for name in folder.names():
        st = folder.stat(name)
        if stat.S_ISDIR(st.st_mode):
            with folder.sub(name) as child:
                _make_read_only_dir(child, depth + 1)
        elif stat.S_ISREG(st.st_mode):
            folder.chmod_file(name, 0o555 if st.st_mode & 0o100 else 0o444)
    folder.chmod_self(0o555)


def _make_read_only(path: Path) -> None:
    with _Dir.open_root(path) as folder:
        _make_read_only_dir(folder)


# Writer lock: one per skillm folder, shared by the lock file and the vetted tree


class _FileLock:
    """An exclusive lock between threads (an RLock) and processes (`flock` on a sidecar
    file), reentrant in a thread so a caller may hold it around skillm's own calls."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._rlock = threading.RLock()
        self._depth = 0
        self._fd: int | None = None

    def __enter__(self) -> "_FileLock":
        self._rlock.acquire()
        try:
            if self._depth == 0:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(self.path, os.O_RDWR | os.O_CREAT | _O_NOFOLLOW, 0o600)
                try:
                    if sys.platform != "win32":
                        fcntl.flock(fd, fcntl.LOCK_EX)
                except BaseException:
                    os.close(fd)
                    raise
                self._fd = fd
            self._depth += 1
        except BaseException:
            self._rlock.release()
            raise
        return self

    def __exit__(self, *_exc: object) -> None:
        self._depth -= 1
        if self._depth == 0 and self._fd is not None:
            os.close(self._fd)  # closing the file releases the flock
            self._fd = None
        self._rlock.release()


_FILE_LOCKS: dict[str, _FileLock] = {}
_FILE_LOCKS_GUARD = threading.Lock()


def _file_lock(path: Path) -> _FileLock:
    with _FILE_LOCKS_GUARD:
        return _FILE_LOCKS.setdefault(str(path), _FileLock(path))


def _lock_sidecar(path: Path) -> Path:
    return path.with_name(path.name + ".flock")


def _writer_lock() -> _FileLock:
    """The lock that orders every writer of the lock file and the vetted tree."""
    return _file_lock(_lock_sidecar(get_paths().lock_file))


def _fsync_dir(path: Path) -> None:
    if os.name != "posix":
        return
    try:
        fd = os.open(path, os.O_RDONLY | _O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


# Vetted copy (R35, R9a)

_TMP = ".tmp"  # work folders under vetted/; no skill name can start with a dot


def lock_key(clone: str, skill: str) -> str:
    """The lock entry key, `<clone>/<skill>`, the same pair as the vetted path."""
    return f"{_check_name(clone, 'clone')}/{_check_name(skill, 'skill')}"


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for key, value in pairs:
        if key in found:
            raise ValueError(f"duplicate key {key!r}")
        found[key] = value
    return found


def _atomic_write(path: Path, text: str, mode: int) -> None:
    """Write `text` to a temp file next to `path`, fsync it, then replace `path`
    (R18): a reader sees the old file or the new one, never a part of either."""
    tmp = path.with_name(f".{path.name}.skillm-tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(tmp, flags, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with suppress(OSError):
            tmp.unlink()
        raise


def _same_folder(first: str | Path, second: str | Path) -> bool:
    return os.path.realpath(first) == os.path.realpath(second)


def _below(target: Path, old: Path) -> Path | None:
    """The part of `target` below the folder `old`, or None when it lies elsewhere."""
    for root in (old, Path(os.path.realpath(old))):
        if target.is_relative_to(root):
            return target.relative_to(root)
    return None


def _resolve_path(path: Path) -> Path:
    """Resolve a path; on a link loop give what Python 3.13+ gives, the real path up to
    the loop, where 3.12 raises."""
    try:
        return path.resolve()
    except RuntimeError:
        return Path(os.path.realpath(path))


def _real(path: Path | str) -> str:
    return os.path.realpath(path)
