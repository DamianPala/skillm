import os
import re
import stat
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path

from skillm.backend.fsutil import COPY_MAX_BYTES
from skillm.backend.fsutil import COPY_MAX_DEPTH
from skillm.backend.fsutil import COPY_MAX_ENTRIES
from skillm.backend.fsutil import COPY_MAX_FILES
from skillm.backend.fsutil import COPY_MAX_PATH
from skillm.backend.fsutil import CopyError
from skillm.backend.fsutil import _CHUNK
from skillm.backend.fsutil import _Dir
from skillm.backend.fsutil import _LINK_HOPS
from skillm.backend.fsutil import _LINK_TEXT_MAX
from skillm.backend.fsutil import _O_BINARY
from skillm.backend.fsutil import _O_NOFOLLOW
from skillm.backend.fsutil import _is_git_name
from skillm.backend.fsutil import _portable_problem
from skillm.backend.fsutil import _remove_tree
from skillm.backend.fsutil import _write_all
from skillm.backend.git import _BAD_CONFIG_KEYS
from skillm.backend.git import _Deadline
from skillm.backend.git import _git_out
from skillm.backend.git import _git_popen
from skillm.backend.paths import get_paths
from skillm.backend.tools import _kill


# Scanned copy (R34, R10f, R10g)


@dataclass(frozen=True)
class _TreeEntry:
    kind: str  # "file", "link" or "odd"
    executable: bool = False
    size: int = 0
    sha: str = ""  # git object id; empty for a plain folder
    target: str = ""  # a link's target text, for a plain folder


def _split_target(text: str) -> list[str] | None:
    """Parts of a relative link target, or None for one that is not relative.

    Every part other than `.` and `..` must be one portable component, so a target
    such as `..\\..\\x` or `C:x` never resolves to a file.
    """
    drive = len(text) >= 2 and text[1] == ":" and text[0].isalpha()
    if not text or text[0] in "/\\" or "\0" in text or drive:
        return None
    parts = text.split("/")
    for part in parts:
        if part not in ("", ".", "..") and _portable_problem(part):
            return None
    return parts


class _Budget:
    """One byte budget for a copy: link targets read and file contents written, each
    reserved before it is allocated, plus the file count."""

    def __init__(self) -> None:
        self.files = 0
        self.size = 0

    def add_file(self) -> None:
        self.files += 1
        if self.files > COPY_MAX_FILES:
            raise CopyError(f"the skill has more than {COPY_MAX_FILES} files")

    def reserve(self, nbytes: int) -> None:
        self.size += nbytes
        if self.size > COPY_MAX_BYTES:
            raise CopyError(f"the skill is larger than {COPY_MAX_BYTES} bytes")

    def sink(self, fd: int, reserved: int) -> Callable[[bytes], None]:
        """Write chunks to `fd`; bytes beyond the `reserved` size are reserved first."""
        written = 0

        def write(chunk: bytes) -> None:
            nonlocal written, reserved
            written += len(chunk)
            if written > reserved:
                self.reserve(written - reserved)
                reserved = written
            _write_all(fd, chunk)

        return write


class _Snapshot:
    """An index of one clone's files as they will be copied; never follows a link.

    Subclasses fill it in `__init__` with `_index`. Every entry and folder is checked
    for duplicates, leaf-versus-folder conflicts and the size ceilings as it arrives.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.budget = _Budget()
        self._entries: dict[str, _TreeEntry] = {}
        self._dirs = {""}
        self._git_paths: list[str] = []
        self._seen = 0
        self._targets: dict[str, str] = {}

    def _count(self, path: str) -> None:
        """The ceilings on count, length and depth, for every tree record, including
        the ones under a git folder that are dropped afterwards."""
        self._seen += 1
        if self._seen > COPY_MAX_ENTRIES:
            raise CopyError(f"the clone has more than {COPY_MAX_ENTRIES} entries")
        if len(os.fsencode(path)) > COPY_MAX_PATH or path.count("/") >= COPY_MAX_DEPTH:
            raise CopyError(f"the path {path[:80]!r}... is too long or too deep")

    def _add(self, path: str, entry: _TreeEntry | None) -> None:
        """Add a leaf (`entry`) or a folder (None) at `path`."""
        parts = path.split("/")
        for i in range(1, len(parts)):
            prefix = "/".join(parts[:i])
            if prefix in self._entries:
                raise CopyError(f"{prefix!r} is both a file or link and a folder")
            self._dirs.add(prefix)
        if path in self._entries or (entry is not None and path in self._dirs):
            raise CopyError(f"{path!r} appears twice in the tree")
        if entry is None:
            self._dirs.add(path)
        else:
            self._entries[path] = entry

    def _index(self, path: str, entry: _TreeEntry | None) -> bool:
        """Count `path`, then `_add` it, except that a path with a `.git` component is
        only noted.

        Returns False when the path was dropped, so a walk does not descend into it.
        """
        self._count(path)
        parts = path.split("/")
        hit = next((i for i, p in enumerate(parts) if _is_git_name(p)), None)
        if hit is None:
            self._add(path, entry)
            return True
        dropped = "/".join(parts[: hit + 1])
        if dropped not in self._git_paths:
            self._git_paths.append(dropped)
        return False

    def kind_of(self, rel: str) -> str | None:
        """ "dir", "file", "link", "odd", or None when nothing is there."""
        found = self._entries.get(rel)
        if found is not None:
            return found.kind
        return "dir" if rel in self._dirs else None

    def entry(self, rel: str) -> _TreeEntry:
        return self._entries[rel]

    def paths_under(self, rel: str) -> list[str]:
        """Every non-folder path under the folder `rel`, without git folders."""
        prefix = rel + "/" if rel else ""
        return sorted(p for p in self._entries if p.startswith(prefix))

    def dropped_under(self, rel: str) -> list[str]:
        prefix = rel + "/" if rel else ""
        return sorted(p for p in self._git_paths if p.startswith(prefix))

    def readlink(self, rel: str) -> str:
        """A link's target text; its size is reserved before it is read."""
        found = self._entries[rel]
        if found.size > _LINK_TEXT_MAX:
            raise CopyError(f"the link {rel} has an unreasonably long target")
        if rel not in self._targets:
            self.budget.reserve(found.size)
            self._targets[rel] = self._read_target(rel)
        return self._targets[rel]

    def _read_target(self, rel: str) -> str:
        raise NotImplementedError

    def copy_file(self, rel: str, sink: Callable[[bytes], None]) -> None:
        raise NotImplementedError

    def close(self) -> None:
        return None

    def resolve_to_file(self, link_rel: str) -> str | None:
        """The clone-relative path of the regular file a link reaches inside the clone.

        None when the link is absolute, leaves the clone, dangles, loops, reaches a
        folder or a git folder, or ends in anything but a regular file.
        """
        todo = _split_target(self.readlink(link_rel))
        resolved = link_rel.split("/")[:-1]
        hops = 0
        while todo:
            part = todo.pop(0)
            if part in ("", ".", ".."):
                if not self._dot_step(part, resolved):
                    return None
                continue
            path = "/".join([*resolved, part])
            kind = self.kind_of(path)
            if kind == "link":
                hops += 1
                more = self._link_parts(path, hops)
                if more is None:
                    return None
                todo = more + todo
                continue
            if _blocks_walk(part, kind, todo):
                return None
            resolved.append(part)
        return self._file_or_none("/".join(resolved))

    def _dot_step(self, part: str, resolved: list[str]) -> bool:
        """Apply `..`, `.` or an empty part; False when it cannot lead to a file.

        `..` above the clone fails; `.` or an empty part (a trailing slash, a `//`)
        demands a folder, so after a file or link it never resolves to a regular file.
        """
        if part == "..":
            if not resolved:
                return False
            resolved.pop()
            return True
        return self.kind_of("/".join(resolved)) == "dir"

    def _link_parts(self, rel: str, hops: int) -> list[str] | None:
        if hops > _LINK_HOPS:
            return None
        return _split_target(self.readlink(rel))

    def _file_or_none(self, rel: str) -> str | None:
        return rel if self.kind_of(rel) == "file" else None


def _blocks_walk(part: str, kind: str | None, todo: list[str]) -> bool:
    """A step that cannot lead to a regular file inside the clone."""
    if _is_git_name(part) or kind is None:
        return True
    return kind != "dir" and any(p not in ("", ".") for p in todo)


def _config_problem(key: str) -> str | None:
    if key.startswith(_BAD_CONFIG_KEYS):
        return "includes another config file"
    if key in ("extensions.partialclone", "core.worktree"):
        return f"sets {key}"
    if key.startswith("remote.") and key.endswith((".promisor", ".partialclonefilter")):
        return "is a partial clone"
    return None


def _check_git_metadata(clone_root: Path, deadline: _Deadline) -> None:
    """Refuse a clone whose git metadata could send git outside the clone.

    The `.git` entry must be a real folder (a gitfile or link can name another
    repository), with no alternates, no replace refs, no promisor setup, no shared
    `commondir` and no linked core entries.
    """
    gitdir = clone_root / ".git"
    if not stat.S_ISDIR(os.lstat(gitdir).st_mode):
        raise CopyError(f"{gitdir} is not a real folder (a link or gitfile)")
    _check_git_entries(gitdir)
    _check_packed_state(gitdir)
    listing = _git_out(
        clone_root, ("config", "--local", "--list", "-z", "--no-includes"), deadline
    )
    for record in listing.split(b"\0"):
        key = record.split(b"\n", 1)[0].decode("utf-8", "replace").lower()
        problem = _config_problem(key)
        if problem:
            raise CopyError(f"{gitdir / 'config'} {problem} ({key})")


def _check_git_entries(gitdir: Path) -> None:
    linkable = ("HEAD", "config", "objects", "refs", "packed-refs", "shallow", "info")
    for name in (*linkable, "objects/info", "objects/pack"):
        if os.path.islink(gitdir / name):
            raise CopyError(f"{gitdir / name} is a link")
    borrowed = ("objects/info/alternates", "objects/info/http-alternates", "commondir")
    for name in borrowed:
        if os.path.lexists(gitdir / name):
            raise CopyError(
                f"{gitdir / name} exists: the clone borrows objects elsewhere"
            )
    if os.path.lexists(gitdir / "refs" / "replace"):
        raise CopyError(
            f"{gitdir / 'refs' / 'replace'} exists: replace refs are refused"
        )


def _check_packed_state(gitdir: Path) -> None:
    pack = gitdir / "objects" / "pack"
    if os.path.isdir(pack) and any(n.endswith(".promisor") for n in os.listdir(pack)):
        raise CopyError(f"{pack} holds a promisor pack: a partial clone is refused")
    try:
        fd = os.open(gitdir / "packed-refs", os.O_RDONLY | _O_NOFOLLOW | _O_BINARY)
    except FileNotFoundError:
        return
    try:
        data = os.read(fd, 16 * 1024 * 1024)
    finally:
        os.close(fd)
    if b"refs/replace/" in data:
        raise CopyError(f"{gitdir / 'packed-refs'} holds replace refs")


def _resolve_commit(clone_root: Path, commit: str | None, deadline: _Deadline) -> str:
    """The full id of `commit` (default HEAD); a value starting with `-` is refused."""
    if commit is None:
        spec = "HEAD^{commit}"
    else:
        if commit.startswith("-") or not commit or any(ord(c) < 33 for c in commit):
            raise CopyError(f"refusing the commit {commit!r}")
        spec = f"{commit}^{{commit}}"
    out = _git_out(clone_root, ("rev-parse", "--verify", "--quiet", spec), deadline)
    sha = out.decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        raise CopyError(f"git gave no commit id for {commit or 'HEAD'}")
    return sha


def _git_entry(mode: str, size: str, sha: str) -> _TreeEntry:
    fmt = stat.S_IFMT(int(mode, 8))
    if fmt == stat.S_IFREG:
        return _TreeEntry("file", bool(int(mode, 8) & 0o111), int(size), sha)
    if fmt == stat.S_IFLNK:
        return _TreeEntry("link", False, int(size), sha)
    return _TreeEntry("odd", False, 0, sha)


class _GitSnapshot(_Snapshot):
    """The committed tree of a clone, read with git plumbing and never checked out."""

    def __init__(self, root: Path, commit: str, deadline: _Deadline) -> None:
        super().__init__(root)
        self.commit = commit
        self._deadline = deadline
        self._cat: subprocess.Popen[bytes] | None = None
        self._load()

    def _load(self) -> None:
        """Stream `git ls-tree`, checking every record against the ceilings."""
        args = ("ls-tree", "-r", "-t", "-z", "-l", "--full-tree", self.commit)
        proc = _git_popen(
            self.root, args, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        self._deadline.watch(proc)
        assert proc.stdout is not None and proc.stderr is not None
        try:
            pending = b""
            while chunk := os.read(proc.stdout.fileno(), 65536):
                *records, pending = (pending + chunk).split(b"\0")
                for record in records:
                    self._parse(record)
                if len(pending) > COPY_MAX_PATH + 200:
                    raise CopyError("a tree entry is unreasonably long")
            if pending:
                self._parse(pending)
            err = proc.stderr.read(300)
            proc.wait()
        except BaseException:
            _kill(proc)
            proc.wait()
            raise
        finally:
            proc.stdout.close()
            proc.stderr.close()
        self._deadline.check()
        if proc.returncode != 0:
            detail = err.decode("utf-8", "replace").strip()
            raise CopyError(f"git ls-tree failed in {self.root}: {detail}")

    def _parse(self, record: bytes) -> None:
        meta, _, name = record.partition(b"\t")
        fields = meta.split()
        if len(fields) != 4:
            raise CopyError("git ls-tree gave an entry skillm cannot read")
        mode, kind, sha, size = fields
        if kind == b"tree":
            self._index(os.fsdecode(name), None)
            return
        size_text = size.decode() if size != b"-" else "0"
        entry = _git_entry(mode.decode(), size_text, sha.decode())
        self._index(os.fsdecode(name), entry)

    def _blob(self, sha: str, size: int, sink: Callable[[bytes], None]) -> None:
        if self._cat is None:
            self._cat = _git_popen(
                self.root,
                ("cat-file", "--batch"),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            self._deadline.watch(self._cat)
        proc = self._cat
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(sha.encode() + b"\n")
            proc.stdin.flush()
            header = proc.stdout.readline().split()
        except OSError:
            header = []
        if len(header) != 3 or header[1] != b"blob" or int(header[2]) != size:
            self._deadline.check()
            raise CopyError(f"git returned an unexpected object for {sha}")
        remaining = size
        while remaining:
            chunk = proc.stdout.read(min(_CHUNK, remaining))
            if not chunk:
                self._deadline.check()
                raise CopyError(f"git ended early while reading {sha}")
            sink(chunk)
            remaining -= len(chunk)
        proc.stdout.read(1)

    def _read_target(self, rel: str) -> str:
        found = self._entries[rel]
        parts: list[bytes] = []
        self._blob(found.sha, found.size, parts.append)
        return os.fsdecode(b"".join(parts))

    def copy_file(self, rel: str, sink: Callable[[bytes], None]) -> None:
        found = self._entries[rel]
        self._blob(found.sha, found.size, sink)

    def close(self) -> None:
        if self._cat is not None:
            if self._cat.stdin is not None:
                self._cat.stdin.close()
            _kill(self._cat)
            self._cat.wait()
            if self._cat.stdout is not None:
                self._cat.stdout.close()
            self._cat = None


class _PlainSnapshot(_Snapshot):
    """The current files of a downloaded skill's folder, read through folder
    descriptors so no link, not even one swapped in during the walk, is followed."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self._top = _Dir.open_root(root)
        try:
            self._walk(self._top, "")
        except BaseException:
            self._top.close()
            raise

    def _walk(self, folder: _Dir, prefix: str) -> None:
        for name in folder.names():
            path = f"{prefix}/{name}" if prefix else name
            st = folder.stat(name)
            if stat.S_ISDIR(st.st_mode):
                if self._index(path, None):
                    with folder.sub(name) as child:
                        self._walk(child, path)
            elif stat.S_ISLNK(st.st_mode):
                target = folder.readlink(name)
                if len(target) > _LINK_TEXT_MAX:
                    raise CopyError(f"the link {path} has an unreasonably long target")
                self.budget.reserve(len(target))
                self._index(path, _TreeEntry("link", size=len(target), target=target))
                self._targets[path] = target
            else:
                kind = "file" if stat.S_ISREG(st.st_mode) else "odd"
                self._index(
                    path, _TreeEntry(kind, bool(st.st_mode & 0o100), st.st_size)
                )

    def _read_target(self, rel: str) -> str:
        return self._entries[rel].target

    def copy_file(self, rel: str, sink: Callable[[bytes], None]) -> None:
        *folders, name = rel.split("/")
        opened: list[_Dir] = []
        try:
            current = self._top
            for part in folders:
                current = current.sub(part)
                opened.append(current)
            fd = current.open_read(name)
            try:
                while chunk := os.read(fd, _CHUNK):
                    sink(chunk)
            finally:
                os.close(fd)
        finally:
            for folder in opened:
                folder.close()

    def close(self) -> None:
        self._top.close()


@dataclass
class ScannedCopy:
    """A private, read-only copy of one library skill's files, ready for the scans (R34).

    The copy never holds a link. A link it resolves inside the clone became a copy of
    its file; every other link is left out of the tree and recorded in `links` as
    (path, target text), and the caller marks the result `incomplete` with the reason
    `symlink_outside` whenever `links` is not empty (R10f, `scan_forced_incomplete`).
    """

    path: Path  # the skill's folder inside `root`, named like the source folder
    root: Path  # the private temporary folder; cleanup() removes it
    commit: str | None  # the commit the files come from; None for a downloaded skill
    links: list[tuple[str, str]] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # left out, with the reason
    file_count: int = 0
    tree_hash: str = ""  # hash_folder() of `path`, taken right after it was built
    fingerprint: str = ""  # scan_fingerprint(tree_hash, links)

    def cleanup(self) -> None:
        _remove_tree(self.root, ignore_errors=True)

    def __enter__(self) -> "ScannedCopy":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.cleanup()


def scan_forced_incomplete(copy: ScannedCopy) -> str | None:
    """The `incomplete_reason` skillm must give a result whatever the judge said.

    A scanned copy that lost links gives `symlink_outside` (R10f); None otherwise.
    """
    return "symlink_outside" if copy.links else None


def _locate_clone(skill_dir: Path, clone_root: Path | None) -> tuple[Path, str]:
    """The clone folder and the skill's path inside it (posix, "" for the root)."""
    if clone_root is None:
        library = Path(os.path.abspath(get_paths().library))
        try:
            parts = skill_dir.relative_to(library).parts
        except ValueError:
            raise CopyError(
                f"{skill_dir} is not inside the library {library}; pass clone_root"
            ) from None
        if not parts:
            raise CopyError(f"{skill_dir} is the library itself, not a skill")
        clone_root = library / parts[0]
    else:
        clone_root = Path(os.path.abspath(clone_root))
    try:
        rel = skill_dir.relative_to(clone_root).as_posix()
    except ValueError:
        raise CopyError(f"{skill_dir} is not inside the clone {clone_root}") from None
    return clone_root, "" if rel == "." else rel


def _open_snapshot(
    clone_root: Path, commit: str | None, deadline: _Deadline
) -> tuple[_Snapshot, str | None]:
    try:
        st = os.lstat(clone_root)
    except FileNotFoundError:
        raise CopyError(f"the clone folder {clone_root} does not exist") from None
    if not stat.S_ISDIR(st.st_mode):
        raise CopyError(f"the clone {clone_root} must be a plain folder, not a link")
    if not os.path.lexists(clone_root / ".git"):
        if commit is not None:
            raise CopyError(f"{clone_root} has no git history to read {commit!r} from")
        return _PlainSnapshot(clone_root), None
    _check_git_metadata(clone_root, deadline)
    sha = _resolve_commit(clone_root, commit, deadline)
    return _GitSnapshot(clone_root, sha, deadline), sha
