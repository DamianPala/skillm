import errno
import json
import os
import stat
import sys
from pathlib import Path

from skillm.backend.copies import hash_folder
from skillm.backend.fsutil import COPY_MAX_DEPTH
from skillm.backend.fsutil import CopyError
from skillm.backend.fsutil import _CHUNK
from skillm.backend.fsutil import _Dir
from skillm.backend.fsutil import _TMP
from skillm.backend.fsutil import _check_name
from skillm.backend.fsutil import _fsync_dir
from skillm.backend.fsutil import _is_git_name
from skillm.backend.fsutil import _make_read_only_dir
from skillm.backend.fsutil import _no_duplicate_keys
from skillm.backend.fsutil import _remove_at
from skillm.backend.fsutil import _write_all
from skillm.backend.fsutil import _writer_lock
from skillm.backend.fsutil import lock_key
from skillm.backend.lock import Lock
from skillm.backend.lock import VettedCopy
from skillm.backend.paths import get_paths
from skillm.backend.snapshot import ScannedCopy


def vetted_path(clone: str, skill: str) -> Path:
    """`vetted/<clone>/<skill>` in the skillm folder; both names are one folder name."""
    _check_name(clone, "clone")
    _check_name(skill, "skill")
    return get_paths().vetted / clone / skill


def vetted_path_for_key(key: str) -> Path:
    """The vetted folder of a lock key; the lock file never says where a copy lives."""
    clone, _, skill = key.partition("/")
    return vetted_path(clone, skill)


def _open_vetted_root(create: bool) -> _Dir | None:
    """The vetted folder, opened without following a link; None when absent."""
    path = get_paths().vetted
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.mkdir(path, 0o755)
        except FileExistsError:
            pass
    try:
        return _Dir.open_root(path)
    except FileNotFoundError:
        return None


def _sub_or_make(parent: _Dir, name: str) -> _Dir:
    try:
        return parent.sub(name)
    except FileNotFoundError:
        pass
    try:
        parent.make_sub(name, 0o755).close()
    except FileExistsError:
        pass
    return parent.sub(name)


def _copy_tree_into(
    src: _Dir, dst: _Dir, left_out: list[str], prefix: str = "", depth: int = 0
) -> None:
    """Copy regular files and folders; links are left out and listed by path."""
    if depth > COPY_MAX_DEPTH * 2:
        raise CopyError(f"{src.path} is nested too deeply to copy")
    for name in src.names():
        path = f"{prefix}/{name}" if prefix else name
        st = src.stat(name)
        if _is_git_name(name):
            raise CopyError(f"{path}: a git folder in a copy that is to be vetted")
        if stat.S_ISLNK(st.st_mode):
            left_out.append(path)
        elif stat.S_ISDIR(st.st_mode):
            with src.sub(name) as s, dst.make_sub(name) as d:
                _copy_tree_into(s, d, left_out, path, depth + 1)
        elif stat.S_ISREG(st.st_mode):
            _copy_regular(src, dst, name, bool(st.st_mode & 0o100))
        else:
            raise CopyError(f"{path}: neither a regular file, a folder nor a link")


def _copy_regular(src: _Dir, dst: _Dir, name: str, executable: bool) -> None:
    src_fd = src.open_read(name)
    try:
        dest_fd = dst.create(name, 0o700 if executable else 0o600)
        try:
            while chunk := os.read(src_fd, _CHUNK):
                _write_all(dest_fd, chunk)
        finally:
            os.close(dest_fd)
    finally:
        os.close(src_fd)


def _renameat2_exchange(
    first: _Dir, first_name: str, second: _Dir, second_name: str
) -> bool:
    """Swap two entries in one atomic step (Linux `renameat2` with RENAME_EXCHANGE).

    False when this platform or kernel cannot; the caller then uses two renames.
    """
    if sys.platform != "linux" or first.fd is None or second.fd is None:
        return False
    import ctypes

    try:
        func = ctypes.CDLL(None, use_errno=True).renameat2
    except (OSError, AttributeError):
        return False
    func.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    func.restype = ctypes.c_int
    rename_exchange = 2
    ok = func(
        first.fd,
        os.fsencode(first_name),
        second.fd,
        os.fsencode(second_name),
        rename_exchange,
    )
    if ok == 0:
        return True
    err = ctypes.get_errno()
    if err in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EPERM):
        return False
    raise OSError(err, os.strerror(err))


def _publish(txn: _Dir, clone_dir: _Dir, skill: str) -> None:
    """Put `txn/new` at `clone_dir/skill` so a reader never sees a half-written copy.

    With no earlier copy: one rename. With one: an atomic exchange where the platform
    has it (the old copy then sits in `txn/new`), else the old copy is parked as
    `txn/old`, which the next run puts back if the published path is missing. A folder
    that changes parent needs its own write bit, so the top folders are made writable
    for the owner just for the move and read-only again right after; the files inside
    stay read-only throughout.
    """
    with txn.sub("new") as new:
        try:
            old = clone_dir.sub(skill)
        except FileNotFoundError:
            old = None
        try:
            new.chmod_self(0o755)
            if old is not None:
                old.chmod_self(0o755)
            _move_into_place(txn, clone_dir, skill, old is not None)
        except BaseException:
            if old is not None:
                old.chmod_self(0o555)  # the old copy is back at the published path
            raise
        finally:
            if old is not None:
                old.close()
        new.chmod_self(0o555)


def _move_into_place(txn: _Dir, clone_dir: _Dir, skill: str, replacing: bool) -> None:
    if not replacing:
        txn.rename("new", clone_dir, skill)
    elif not _renameat2_exchange(txn, "new", clone_dir, skill):
        clone_dir.rename(skill, txn, "old")
        try:
            txn.rename("new", clone_dir, skill)
        except OSError:
            txn.rename("old", clone_dir, skill)
            raise


def _read_meta(folder: _Dir) -> tuple[str, str]:
    """The (clone, skill) a work folder belongs to, from its JSON `meta` record.

    The names are taken exactly as written (no stripping) and validated like any name;
    anything else raises CopyError.
    """
    fd = folder.open_read("meta")
    try:
        raw = os.read(fd, 4096)
    finally:
        os.close(fd)
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
        clone, skill = data["clone"], data["skill"]
    except (ValueError, KeyError, TypeError) as exc:
        raise CopyError(f"the work folder's meta record is unreadable: {exc}") from exc
    if not (isinstance(clone, str) and isinstance(skill, str)) or len(data) != 2:
        raise CopyError("the work folder's meta record is not a clone and a skill")
    return _check_name(clone, "clone"), _check_name(skill, "skill")


def _recover_tmp(vetted: _Dir) -> None:
    """Under the writer lock: finish or discard what an interrupted run left behind.

    A work folder that parked an old copy as `old` while its published path is gone
    gets the old copy back, read-only again. A work folder is removed only when it
    holds no parked copy, or the published path is confirmed present; otherwise it
    stays, since it may hold the only copy.
    """
    try:
        tmp = vetted.sub(_TMP)
    except FileNotFoundError:
        return
    with tmp:
        for token in tmp.names():
            try:
                with tmp.sub(token) as txn:
                    safe = _restore_parked(vetted, txn)
            except (OSError, CopyError):
                continue
            if not safe:
                continue
            try:
                _remove_at(tmp, token)
            except (OSError, CopyError):
                pass


def _restore_parked(vetted: _Dir, txn: _Dir) -> bool:
    """Put a parked old copy back if its published path is missing; True when the work
    folder can be removed (nothing parked, or the published path now exists)."""
    if "old" not in txn.names():
        return True
    if "meta" not in txn.names():
        return False
    clone, skill = _read_meta(txn)
    with _sub_or_make(vetted, clone) as clone_dir:
        try:
            clone_dir.stat(skill)
        except FileNotFoundError:
            txn.rename("old", clone_dir, skill)
            with clone_dir.sub(skill) as restored:
                restored.chmod_self(0o555)
        try:
            return stat.S_ISDIR(clone_dir.stat(skill).st_mode)
        except FileNotFoundError:
            return False


def make_vetted_copy(
    source: "ScannedCopy | Path",
    clone: str,
    skill: str,
    expected_hash: str | None = None,
) -> VettedCopy:
    """Make `vetted/<clone>/<skill>` from a scanned copy that passed (R35).

    The copy is built in a work folder under `vetted/.tmp/`, from the scanned copy's own
    files (not from the clone), made read-only, checked against the hash taken when the
    scanned copy was built (`expected_hash`, or a ScannedCopy's `tree_hash`; a mismatch
    means a scanner or another process changed the files and fails the call), then
    published in one atomic step, replacing any earlier vetted copy of the skill (see
    `_publish`). Links of the source are left out and named in `left_out` (R10f). On
    any failure the earlier copy stays. Runs under the writer lock.
    """
    if isinstance(source, ScannedCopy):
        source_path = source.path
        expected_hash = expected_hash or source.tree_hash or None
        known_links = [path for path, _ in source.links]
    else:
        source_path, known_links = Path(source), []
    dest = vetted_path(clone, skill)
    try:
        with _writer_lock():
            digest, left_out = _build_and_publish(
                source_path, clone, skill, expected_hash
            )
    except OSError as exc:
        raise CopyError(f"cannot make the vetted copy {dest}: {exc}") from exc
    return VettedCopy(dest, digest, sorted({*left_out, *known_links}))


def _check_alias(parent: _Dir, name: str) -> None:
    """Refuse `name` when another entry of `parent` is, or on some filesystems would be,
    the same folder: a name equal after case folding, or the same device and inode.
    Otherwise a second lock key could replace the files a first key's installs show."""
    wanted = name.casefold()
    try:
        mine = parent.stat(name)
    except FileNotFoundError:
        mine = None
    for other in parent.names():
        if other == name:
            continue
        same_inode = False
        if mine is not None:
            theirs = parent.stat(other)
            same_inode = (theirs.st_dev, theirs.st_ino) == (mine.st_dev, mine.st_ino)
        if other.casefold() == wanted or same_inode:
            raise CopyError(
                f"{name!r} would share its folder with {other!r} in {parent.path}: "
                "two keys must not name one place"
            )


def check_key_free(lock: "Lock", clone: str, skill: str) -> str:
    """The lock key for the pair, unless another key names the same vetted folder
    (equal after case folding). Call it under `locked_lock` before recording."""
    key = lock_key(clone, skill)
    for other in lock.skills:
        if other != key and other.casefold() == key.casefold():
            raise CopyError(
                f"the key {key!r} collides with {other!r}: same vetted folder"
            )
    return key


def _build_and_publish(
    source: Path, clone: str, skill: str, expected_hash: str | None
) -> tuple[str, list[str]]:
    vetted = _open_vetted_root(create=True)
    assert vetted is not None
    with vetted:
        _recover_tmp(vetted)
        _check_alias(vetted, clone)
        with (
            _sub_or_make(vetted, _TMP) as tmp,
            _sub_or_make(vetted, clone) as clone_dir,
        ):
            _check_alias(clone_dir, skill)
            token = os.urandom(8).hex()
            txn = tmp.make_sub(token)
            try:
                with txn:
                    digest, left_out = _stage(source, txn, clone, skill, expected_hash)
                    _publish(txn, clone_dir, skill)
            finally:
                try:
                    _remove_at(tmp, token)
                except (OSError, CopyError):
                    pass
        _fsync_dir(vetted.path / clone)
    return digest, left_out


def _stage(
    source: Path, txn: _Dir, clone: str, skill: str, expected_hash: str | None
) -> tuple[str, list[str]]:
    """Write `txn/new` (the copy, read-only, hash checked) and `txn/meta`."""
    fd = txn.create("meta", 0o600)
    try:
        _write_all(fd, json.dumps({"clone": clone, "skill": skill}).encode())
    finally:
        os.close(fd)
    left_out: list[str] = []
    with _Dir.open_root(source) as src, txn.make_sub("new") as new:
        _copy_tree_into(src, new, left_out)
        _make_read_only_dir(new)
    digest = hash_folder(txn.path / "new", require_read_only=True)
    if expected_hash is not None and digest != expected_hash:
        raise CopyError(
            "the scanned copy changed after it was built (a scanner or another "
            "process wrote to it): the vetted copy is not made"
        )
    return digest, sorted(left_out)


def drop_vetted_copy(clone: str, skill: str) -> bool:
    """Remove a skill's vetted copy; True when one was there (R9a).

    Refuses when `vetted/` or `vetted/<clone>` is a link, and removes through folder
    descriptors only, so nothing outside the vetted tree is touched. It does not touch
    the lock file: the caller calls `clear_vetted` on the lock entry, which keeps the
    scan results, preferably first, so a crash leaves an orphan folder rather than a
    lock entry for a missing copy. Runs under the writer lock.
    """
    vetted_path(clone, skill)
    with _writer_lock():
        vetted = _open_vetted_root(create=False)
        if vetted is None:
            return False
        with vetted:
            _recover_tmp(vetted)
            try:
                clone_dir = vetted.sub(clone)
            except FileNotFoundError:
                return False
            with clone_dir:
                existed = skill in clone_dir.names()
                try:
                    _remove_at(clone_dir, skill)
                except OSError as exc:
                    raise CopyError(
                        f"cannot remove the vetted copy of {skill}: {exc}"
                    ) from exc
            return existed


def check_vetted_copy(path: Path, expected_hash: str) -> str:
    """R32a: "ok", "changed" or "missing", from the stdlib hash alone.

    A file or folder that is writable counts as changed: the copy must stay read-only.
    """
    try:
        actual = hash_folder(path, require_read_only=True)
    except FileNotFoundError:
        return "missing"
    except (OSError, CopyError):
        return "changed"
    return "ok" if actual == expected_hash else "changed"
