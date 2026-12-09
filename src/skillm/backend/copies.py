import hashlib
import os
import stat
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from skillm.backend.fsutil import (
    _CHUNK,
    COPY_MAX_DEPTH,
    GIT_DEADLINE_SECONDS,
    CopyError,
    _check_component,
    _check_relpath,
    _Dir,
    _make_read_only,
    _writable,
)
from skillm.backend.git import _Deadline
from skillm.backend.snapshot import ScannedCopy, _Budget, _locate_clone, _open_snapshot, _Snapshot

# Folder hash for the vetted copy (R32a); stdlib only, no skilljudge


def hash_folder(folder: Path, require_read_only: bool = False) -> str:
    """SHA-256 over a folder's names, kinds, executable bits and file bytes.

    Links are hashed by their target text and never followed. Any added, removed,
    renamed or edited file, link or folder, and a changed executable bit, changes it;
    timestamps do not. With `require_read_only`, a writable file or folder (POSIX)
    raises CopyError, which is how the vetted copy's read-only mode is checked (R35).
    """
    with _Dir.open_root(folder) as top:
        if require_read_only and _writable(top.mode()):
            raise CopyError(f"{folder} is writable")
        records: list[tuple[str, bytes]] = []
        _hash_dir(top, "", records, require_read_only, 0)
    return _hash_records(records)


def _hash_records(records: Sequence[tuple[str, bytes]]) -> str:
    outer = hashlib.sha256()
    for path, payload in sorted(records, key=lambda r: r[0].encode("utf-8", "surrogateescape")):
        raw = path.encode("utf-8", "surrogateescape")
        outer.update(len(raw).to_bytes(8, "big") + raw + payload)
    return outer.hexdigest()


def _hash_dir(
    folder: _Dir,
    prefix: str,
    records: list[tuple[str, bytes]],
    read_only: bool,
    depth: int,
) -> None:
    if depth > COPY_MAX_DEPTH * 2:
        raise CopyError(f"{folder.path} is nested too deeply to hash")
    for name in folder.names():
        path = f"{prefix}/{name}" if prefix else name
        st = folder.stat(name)
        if stat.S_ISLNK(st.st_mode):
            target = folder.readlink(name).encode("utf-8", "surrogateescape")
            records.append((path, b"L" + hashlib.sha256(target).digest()))
            continue
        if read_only and _writable(st.st_mode):
            raise CopyError(f"{folder.path / name} is writable")
        if stat.S_ISDIR(st.st_mode):
            records.append((path, b"D" + b"\0" * 32))
            with folder.sub(name) as child:
                _hash_dir(child, path, records, read_only, depth + 1)
        elif stat.S_ISREG(st.st_mode):
            tag = b"X" if st.st_mode & 0o100 else b"F"
            records.append((path, tag + _hash_file(folder, name)))
        else:
            records.append((path, b"O" + b"\0" * 32))


def _hash_file(folder: _Dir, name: str) -> bytes:
    inner = hashlib.sha256()
    fd = folder.open_read(name)
    try:
        while chunk := os.read(fd, _CHUNK):
            inner.update(chunk)
    finally:
        os.close(fd)
    return inner.digest()


def scan_fingerprint(tree_hash: str, links: Sequence[tuple[str, str]]) -> str:
    """skillm's own fingerprint of a scanned copy: its tree hash plus the link list.

    Every part is length-prefixed, so no two different copies share a fingerprint
    through the way names and bytes are joined. Reuse of a stored scan result needs
    this to match as well as the `skilljudge` hash (R32c, R32e).
    """
    digest = hashlib.sha256(b"skillm-scan-fingerprint-v1\0")

    def part(raw: str) -> None:
        data = raw.encode("utf-8", "surrogateescape")
        digest.update(len(data).to_bytes(8, "big") + data)

    part(tree_hash)
    digest.update(len(links).to_bytes(8, "big"))
    for path, target in sorted(links):
        part(path)
        part(target)
    return digest.hexdigest()


def _require_real_dir(snap: _Snapshot, rel: str) -> None:
    """Every folder from the clone root to the skill is a real folder, not a link."""
    parts = rel.split("/") if rel else []
    for i in range(1, len(parts) + 1):
        prefix = "/".join(parts[:i])
        if snap.kind_of(prefix) != "dir":
            raise CopyError(f"{prefix} is not a plain folder in the clone (link or missing)")


class _DirTree:
    """The folders of a copy being written, each made once and held open."""

    def __init__(self, root: _Dir) -> None:
        self.root = root
        self.base = os.path.realpath(root.path)
        self._open: dict[str, _Dir] = {"": root}

    def folder(self, rel: str) -> _Dir:
        found = self._open.get(rel)
        if found is None:
            parent_rel, _, name = rel.rpartition("/")
            found = self.folder(parent_rel).make_sub(name)
            self._open[rel] = found
        return found

    def check_inside(self, sub: str) -> None:
        real = os.path.realpath(self.root.path / sub)
        if not real.startswith(self.base + os.sep):
            raise CopyError(f"{sub} would be written outside the copy")

    def close(self) -> None:
        for rel, folder in self._open.items():
            if rel:
                folder.close()


def _copy_one(snap: _Snapshot, src: str, tree: _DirTree, sub: str, budget: _Budget) -> None:
    budget.add_file()
    found = snap.entry(src)
    budget.reserve(found.size)
    executable = found.executable
    parent_rel, _, name = sub.rpartition("/")
    fd = tree.folder(parent_rel).create(name, 0o700 if executable else 0o600)
    try:
        snap.copy_file(src, budget.sink(fd, found.size))
    finally:
        os.close(fd)
    tree.check_inside(sub)


def _fill_copy(snap: _Snapshot, rel: str, dest: _Dir, copy: ScannedCopy) -> None:
    tree = _DirTree(dest)
    try:
        _visit_copy_files(
            snap,
            rel,
            lambda source, name: _copy_one(snap, source, tree, name, snap.budget),
            copy.links,
            copy.skipped,
        )
    finally:
        tree.close()
    copy.file_count = snap.budget.files


def _visit_copy_files(
    snap: _Snapshot,
    rel: str,
    visit: Callable[[str, str], None],
    links: list[tuple[str, str]],
    skipped: list[str],
) -> None:
    _require_real_dir(snap, rel)
    cut = len(rel) + 1 if rel else 0
    pending: list[str] = []
    for path in snap.paths_under(rel):
        sub = path[cut:]
        _check_relpath(sub)
        kind = snap.kind_of(path)
        if kind == "file":
            visit(path, sub)
        elif kind == "link":
            pending.append(path)
        else:
            skipped.append(f"{sub}: not a regular file or link, left out")
    for path in pending:
        sub = path[cut:]
        target = snap.resolve_to_file(path)
        if target is not None:
            visit(target, sub)
        else:
            links.append((sub, snap.readlink(path)))
    skipped.extend(f"{d[cut:]}: git folder left out" for d in snap.dropped_under(rel))


@contextmanager
def _skill_snapshot(
    skill_dir: Path, clone_root: Path | None, commit: str | None
) -> Iterator[tuple[_Snapshot, str, str | None]]:
    skill_dir = Path(os.path.abspath(skill_dir))
    root_dir, rel = _locate_clone(skill_dir, clone_root)
    _check_component(skill_dir.name, "skill folder name")
    deadline = _Deadline(GIT_DEADLINE_SECONDS)
    try:
        snap, sha = _open_snapshot(root_dir, commit, deadline)
        try:
            yield snap, rel, sha
        finally:
            snap.close()
    except (OSError, ValueError) as exc:
        raise CopyError(f"cannot copy {skill_dir}: {exc}") from exc
    finally:
        deadline.cancel()


def inspect_scanned_copy(skill_dir: Path) -> tuple[str, str]:
    """Hash the same sanitized tree a scan would receive, without copying it."""
    links: list[tuple[str, str]] = []
    files: list[tuple[str, bytes]] = []
    directories: set[str] = set()
    with _skill_snapshot(skill_dir, None, None) as (snap, rel, _):

        def visit(source: str, name: str) -> None:
            found = snap.entry(source)
            snap.budget.add_file()
            snap.budget.reserve(found.size)
            digest = hashlib.sha256()
            snap.copy_file(source, snap.budget.bounded(digest.update, found.size))
            files.append((name, (b"X" if found.executable else b"F") + digest.digest()))
            parent, _, _ = name.rpartition("/")
            while parent:
                directories.add(parent)
                parent, _, _ = parent.rpartition("/")

        _visit_copy_files(snap, rel, visit, links, [])
    tree_hash = _hash_records([*files, *((d, b"D" + b"\0" * 32) for d in directories)])
    return tree_hash, scan_fingerprint(tree_hash, links)


def make_scanned_copy(
    skill_dir: Path, clone_root: Path | None = None, commit: str | None = None
) -> ScannedCopy:
    """Copy a library skill's files into a new private, read-only folder for the scans.

    Files come from the clone's checked-out commit, or from `commit` when given
    (R44a, R31c), read with hardened git plumbing and never from the working tree; a
    downloaded skill, which has no git folder, is read through folder descriptors from
    its current files. A relative link that resolves, inside the clone, to a regular
    file becomes a copy of that file. Every other link is left out and recorded in
    `links` (R10f); no link is ever created, and no git folder is copied (R10g). A file
    that is neither regular nor a link is left out and named in `skipped`. `clone_root`
    defaults to the first folder under the library that holds `skill_dir`. The copy is
    made read-only before this returns, with `tree_hash` and `fingerprint` recorded, so
    a scanner that writes into it is caught when the vetted copy is made. The caller
    removes the copy with `cleanup()`.
    """
    skill_dir = Path(os.path.abspath(skill_dir))
    root = Path(tempfile.mkdtemp(prefix="skillm-scan-"))
    copy = ScannedCopy(root / skill_dir.name, root, None)
    try:
        with _skill_snapshot(skill_dir, clone_root, commit) as (snap, rel, sha):
            copy.commit = sha
            with _Dir.open_root(root) as top, top.make_sub(skill_dir.name) as dest:
                _fill_copy(snap, rel, dest, copy)
        copy.tree_hash = hash_folder(copy.path)
        copy.fingerprint = scan_fingerprint(copy.tree_hash, copy.links)
        _make_read_only(copy.path)
    except (OSError, ValueError) as exc:
        copy.cleanup()
        raise CopyError(f"cannot copy {skill_dir}: {exc}") from exc
    except BaseException:
        copy.cleanup()
        raise
    return copy
