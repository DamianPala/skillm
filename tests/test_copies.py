"""R34, R35, R10f, R10g, R9a: scanned copies and vetted copies."""

import inspect
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from seam import skillm
from skillm.backend import copies, fsutil, paths, snapshot
from skillm.backend import git as skillm_git
from skillm.backend import lock as skillm_lock
from skillm.backend import vetted as skillm_vetted
from skillm.backend.copies import inspect_scanned_copy
from skillm.backend.scan import rule

NOT_ROOT = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores file modes"
)
NEEDS_LINKS = pytest.mark.skipif(not hasattr(os, "symlink"), reason="no symlinks")
POSIX = pytest.mark.skipif(os.name != "posix", reason="POSIX folder descriptors")
COPY_NAMES = frozenset(
    {
        "CopyError",
        "_write_all",
        "_drop_ignorable",
        "_is_git_name",
        "_portable_problem",
        "_check_component",
        "_check_name",
        "_check_relpath",
        "_writable",
        "_Dir",
        "_remove_at",
        "_remove_tree",
        "_make_read_only_dir",
        "_make_read_only",
        "hash_folder",
        "_hash_dir",
        "_hash_file",
        "scan_fingerprint",
        "_TreeEntry",
        "_split_target",
        "_Budget",
        "_Snapshot",
        "_blocks_walk",
        "_Deadline",
        "_kill",
        "_git_env",
        "_git_exe",
        "_git_args",
        "_git_popen",
        "_git_out",
        "_config_problem",
        "_check_git_metadata",
        "_check_git_entries",
        "_check_packed_state",
        "_resolve_commit",
        "_git_entry",
        "_GitSnapshot",
        "_PlainSnapshot",
        "ScannedCopy",
        "scan_forced_incomplete",
        "_locate_clone",
        "_open_snapshot",
        "_require_real_dir",
        "_DirTree",
        "_copy_one",
        "_fill_copy",
        "make_scanned_copy",
        "_FileLock",
        "_file_lock",
        "_lock_sidecar",
        "_writer_lock",
        "_fsync_dir",
        "vetted_path",
        "vetted_path_for_key",
        "VettedCopy",
        "_open_vetted_root",
        "_sub_or_make",
        "_copy_tree_into",
        "_copy_regular",
        "_renameat2_exchange",
        "_publish",
        "_move_into_place",
        "_read_meta",
        "_recover_tmp",
        "_restore_parked",
        "make_vetted_copy",
        "_check_alias",
        "check_key_free",
        "_build_and_publish",
        "_stage",
        "drop_vetted_copy",
        "check_vetted_copy",
        "LockFileError",
        "cap_scan_output",
        "_now",
        "_is_iso_time",
        "RuleScanRecord",
        "ModelScanRecord",
        "VettedRecord",
        "LockEntry",
        "Lock",
        "lock_key",
        "_bad",
        "_get",
        "_strict",
        "_arms_from_json",
        "_opt_str",
        "_rule_from_json",
        "model_record_problem",
        "_model_from_json",
        "_vetted_from_json",
        "_entry_from_json",
        "lock_from_json",
        "_no_duplicate_keys",
        "_read_lock_bytes",
        "load_lock",
        "save_lock",
        "locked_lock",
        "_normalize_arms",
        "incomplete_is_storable",
        "record_model_scan",
        "confirm_model_scan",
        "record_vetted",
        "clear_vetted",
        "rule_scan_reusable",
        "model_scan_reusable",
        "model_scan_cleared",
        "find_tool",
        "ToolRunError",
        "ToolRun",
        "_Capture",
        "_wait_for_tool",
        "_end_tool",
        "run_tool",
        "SkillHashError",
        "SkillHash",
        "skill_hash",
    }
)


def git(repo: Path, *args: str, text: str = "") -> str:
    done = subprocess.run(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-C",
            str(repo),
            *args,
        ],
        input=text,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def commit_all(repo: Path, message: str = "c") -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def put(path: Path, text: str = "x", executable: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if executable:
        path.chmod(0o755)
    return path


def files_of(root: Path) -> dict[str, str]:
    """Relative path to content for regular files, `-> target` for links."""
    found = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            found[rel] = "-> " + os.readlink(path)
        elif path.is_file():
            found[rel] = path.read_text(encoding="utf-8")
    return found


def make_writable(path: Path) -> None:
    """Test helper: undo a read-only tree so the test can tamper with it."""
    for dirpath, _dirnames, filenames in os.walk(path):
        os.chmod(dirpath, 0o755)
        for name in filenames:
            if not os.path.islink(Path(dirpath, name)):
                os.chmod(Path(dirpath, name), 0o644)


def blob(repo: Path, text: str) -> str:
    return git(repo, "hash-object", "-w", "--stdin", text=text)


def raw_tree(repo: Path, entries: list[tuple[str, str, str]]) -> str:
    """A tree object from (mode, name, object id) entries, in the given order.

    `git mktree` and `git add` refuse duplicate names and some odd paths, so the
    bytes are written with `hash-object --literally`.
    """
    data = b"".join(
        f"{mode} {name}".encode() + b"\0" + bytes.fromhex(sha) for mode, name, sha in entries
    )
    done = subprocess.run(
        ["git", "-C", str(repo), "hash-object", "-t", "tree", "-w", "--literally",
         "--stdin"],
        input=data,
        capture_output=True,
        check=True,
    )  # fmt: skip
    return done.stdout.decode().strip()


def commit_tree(repo: Path, tree: str) -> str:
    commit = git(repo, "commit-tree", tree, "-m", "crafted")
    git(repo, "update-ref", "HEAD", commit)
    return commit


def crafted_clone(repo: Path, skill_entries: list[tuple[str, str, str]]) -> Path:
    """A clone whose commit holds `skills/a/` made of the given raw entries."""
    skill = raw_tree(repo, skill_entries)
    skills = raw_tree(repo, [("40000", "a", skill)])
    commit_tree(repo, raw_tree(repo, [("40000", "skills", skills)]))
    return repo / "skills" / "a"


@pytest.fixture
def clone(bare_home):
    """A git clone `lib` in the library with one skill `a` under `skills/`."""
    repo = bare_home.library / "lib"
    repo.mkdir(parents=True)
    git(repo, "init", "-q")
    put(repo / "skills" / "a" / "SKILL.md", "---\nname: a\n---\n")
    put(repo / "skills" / "a" / "run.sh", "echo hi\n", executable=True)
    put(repo / "shared" / "lib.txt", "shared text\n")
    return repo


@pytest.fixture
def secret(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    put(outside / "secret.txt", "TOP-SECRET-MARKER")
    return outside / "secret.txt"


def scanned(skill_dir: Path, **kw) -> Any:
    return copies.make_scanned_copy(skill_dir, **kw)


def no_links(copy: Any) -> bool:
    return not any(p.is_symlink() for p in [copy.path, *copy.path.rglob("*")])


class TestScannedCopyFromGit:
    def test_copies_the_committed_files_not_the_working_tree(self, clone):
        commit = commit_all(clone)
        put(clone / "skills" / "a" / "SKILL.md", "EDITED AFTER THE COMMIT")
        put(clone / "skills" / "a" / "untracked.txt", "untracked")
        with scanned(clone / "skills" / "a") as copy:
            assert copy.commit == commit
            assert files_of(copy.path) == {
                "SKILL.md": "---\nname: a\n---\n",
                "run.sh": "echo hi\n",
            }
            assert copy.path.name == "a"

    @NOT_ROOT
    def test_is_private_read_only_and_keeps_the_executable_bit_item6(self, clone):
        commit_all(clone)
        with scanned(clone / "skills" / "a") as copy:
            assert copy.root.stat().st_mode & 0o777 == 0o700
            assert copy.root not in paths.get_paths().library.parents
            modes = {
                p.relative_to(copy.path).as_posix() or ".": stat.S_IMODE(p.stat().st_mode)
                for p in [copy.path, *copy.path.rglob("*")]
            }
            assert modes == {".": 0o555, "SKILL.md": 0o444, "run.sh": 0o555}
            with pytest.raises(PermissionError):
                (copy.path / "SKILL.md").write_text("a scanner wrote here")
            with pytest.raises(PermissionError):
                (copy.path / "new.txt").write_text("a scanner wrote here")

    def test_cleanup_removes_the_read_only_folder(self, clone):
        commit_all(clone)
        copy = scanned(clone / "skills" / "a")
        assert copy.root.is_dir()
        copy.cleanup()
        assert not copy.root.exists()

    def test_skill_at_the_clone_root(self, clone):
        solo = clone.parent / "solo"
        solo.mkdir()
        git(solo, "init", "-q")
        put(solo / "SKILL.md", "solo")
        commit_all(solo)
        with scanned(solo) as copy:
            assert files_of(copy.path) == {"SKILL.md": "solo"}

    def test_records_the_tree_hash_and_a_fingerprint_item6_item12(self, clone):
        commit_all(clone)
        with scanned(clone / "skills" / "a") as copy:
            assert copy.tree_hash == copies.hash_folder(copy.path)
            assert copy.fingerprint == copies.scan_fingerprint(copy.tree_hash, [])
            assert copy.file_count == 2

    def test_no_git_folder_reaches_the_copy_r10g(self, clone):
        commit_all(clone)
        with scanned(clone / "skills" / "a") as copy:
            assert not list(copy.root.rglob(".git"))
        with scanned(clone) as whole:
            assert not list(whole.root.rglob(".git"))
            assert "skills/a/SKILL.md" in files_of(whole.path)

    def test_a_git_named_path_in_the_tree_is_dropped_and_named(self, clone):
        skill_md = blob(clone, "---\nname: a\n---\n")
        evil = raw_tree(clone, [("100644", "config", blob(clone, "url=token@x\n"))])
        skill = crafted_clone(clone, [("40000", ".GIT", evil), ("100644", "SKILL.md", skill_md)])
        with scanned(skill) as copy:
            assert files_of(copy.path) == {"SKILL.md": "---\nname: a\n---\n"}
            assert copy.skipped == [".GIT: git folder left out"]

    def test_submodule_entry_is_left_out_and_named(self, clone):
        commit_all(clone)
        sha = git(clone, "rev-parse", "HEAD")
        git(
            clone,
            "update-index",
            "--add",
            "--cacheinfo",
            f"160000,{sha},skills/a/vendored",
        )
        git(clone, "commit", "-q", "-m", "gitlink")
        with scanned(clone / "skills" / "a") as copy:
            assert "vendored" not in files_of(copy.path)
            assert copy.skipped == ["vendored: not a regular file or link, left out"]

    def test_a_missing_skill_folder_fails(self, clone):
        commit_all(clone)
        with pytest.raises(fsutil.CopyError, match="not a plain folder"):
            scanned(clone / "skills" / "nope")

    def test_clone_without_commit_fails_clearly(self, clone):
        with pytest.raises(fsutil.CopyError, match="rev-parse failed"):
            scanned(clone / "skills" / "a")

    def test_folder_outside_the_library_needs_clone_root(self, tmp_path):
        with pytest.raises(fsutil.CopyError, match="not inside the library"):
            scanned(tmp_path)

    def test_inherited_git_variables_do_not_redirect_git(self, clone, monkeypatch, tmp_path):
        commit_all(clone)
        monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))
        monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path))
        with scanned(clone / "skills" / "a") as copy:
            assert "SKILL.md" in files_of(copy.path)


class TestCommitArgument:
    """16b: read a given commit instead of HEAD (R44a reinstall, R31c)."""

    @pytest.fixture
    def history(self, clone):
        put(clone / "skills" / "a" / "SKILL.md", "version one")
        first = commit_all(clone, "one")
        put(clone / "skills" / "a" / "SKILL.md", "version two")
        second = commit_all(clone, "two")
        return clone, first, second

    def test_reads_the_given_commit(self, history):
        clone, first, second = history
        with scanned(clone / "skills" / "a", commit=first) as old:
            assert old.commit == first
            assert files_of(old.path)["SKILL.md"] == "version one"
        with scanned(clone / "skills" / "a") as new:
            assert new.commit == second
            assert files_of(new.path)["SKILL.md"] == "version two"

    def test_a_short_id_or_a_ref_resolves_to_the_full_id(self, history):
        clone, first, _ = history
        with scanned(clone / "skills" / "a", commit=first[:10]) as copy:
            assert copy.commit == first
        with scanned(clone / "skills" / "a", commit="HEAD~1") as copy:
            assert copy.commit == first

    @pytest.mark.parametrize("bad", ["--help", "-x", "--output=/tmp/x", "", "a b"])
    def test_a_value_that_could_be_an_option_is_refused(self, history, bad):
        clone, _, _ = history
        with pytest.raises(fsutil.CopyError, match="refusing the commit"):
            scanned(clone / "skills" / "a", commit=bad)

    def test_an_unknown_commit_fails(self, history):
        clone, _, _ = history
        with pytest.raises(fsutil.CopyError, match="rev-parse failed"):
            scanned(clone / "skills" / "a", commit="0" * 40)
        tree = git(clone, "rev-parse", "HEAD^{tree}")
        with pytest.raises(fsutil.CopyError):
            scanned(clone / "skills" / "a", commit=tree)  # not a commit

    def test_a_downloaded_skill_has_no_history(self, bare_home):
        folder = bare_home.library / "dl"
        put(folder / "SKILL.md", "x")
        with pytest.raises(fsutil.CopyError, match="no git history"):
            scanned(folder, commit="abc")


@NEEDS_LINKS
class TestLinksFromGit:
    def test_read_only_inspection_hashes_the_same_sanitized_tree(self, clone, monkeypatch):
        """R4b, R10f, R34: no preview file is needed to fingerprint the scan input."""
        skill = clone / "skills" / "a"
        (skill / "links").mkdir()
        (skill / "links" / "inner").symlink_to("../../../shared/lib.txt")
        (skill / "links" / "outer").symlink_to("/outside")
        commit_all(clone)
        with scanned(skill) as copy:
            expected = copy.tree_hash, copy.fingerprint

        def no_temporary_directory(*args, **kwargs):
            pytest.fail("inspection tried to materialize the tree")

        monkeypatch.setattr(tempfile, "mkdtemp", no_temporary_directory)
        assert inspect_scanned_copy(skill) == expected

    def test_relative_link_to_a_file_in_the_clone_becomes_a_copy(self, clone):
        skill = clone / "skills" / "a"
        os.symlink("../../shared/lib.txt", skill / "lib.txt")
        os.symlink("lib.txt", skill / "chain.txt")
        os.symlink("../../shared", skill / "shared-dir")
        commit_all(clone)
        with scanned(skill) as copy:
            found = files_of(copy.path)
            assert found["lib.txt"] == "shared text\n"
            assert found["chain.txt"] == "shared text\n"
            # a link to a folder is left out and recorded (R34, item 4)
            assert "shared-dir" not in found
            assert copy.links == [("shared-dir", "../../shared")]
            assert no_links(copy)

    def test_link_through_a_linked_folder_resolves_inside_the_clone(self, clone):
        skill = clone / "skills" / "a"
        os.symlink("../../shared", skill / "dirlink")
        os.symlink("dirlink/lib.txt", skill / "via.txt")
        commit_all(clone)
        with scanned(skill) as copy:
            assert files_of(copy.path)["via.txt"] == "shared text\n"
            assert [p for p, _ in copy.links] == ["dirlink"]

    def test_link_target_is_read_from_the_commit_not_the_working_tree(self, clone):
        skill = clone / "skills" / "a"
        os.symlink("../../shared/lib.txt", skill / "lib.txt")
        commit_all(clone)
        put(clone / "shared" / "lib.txt", "CHANGED AFTER COMMIT")
        with scanned(skill) as copy:
            assert files_of(copy.path)["lib.txt"] == "shared text\n"

    def test_links_that_leave_the_clone_are_recorded_and_never_read(self, clone, secret):
        skill = clone / "skills" / "a"
        os.symlink(str(secret), skill / "abs.txt")
        os.symlink("../../../../../../" + str(secret).lstrip("/"), skill / "up.txt")
        os.symlink("../../..", skill / "root-up")
        os.symlink("../../../" + secret.parent.name, skill / "outside-dir")
        commit_all(clone)
        with scanned(skill) as copy:
            found = files_of(copy.path)
            assert sorted(p for p, _ in copy.links) == [
                "abs.txt",
                "outside-dir",
                "root-up",
                "up.txt",
            ]
            assert dict(copy.links)["abs.txt"] == str(secret)
            assert "TOP-SECRET-MARKER" not in "".join(found.values())
            assert no_links(copy)
            assert snapshot.scan_forced_incomplete(copy) == "symlink_outside"

    def test_dangling_looping_and_git_links_are_recorded(self, clone):
        skill = clone / "skills" / "a"
        os.symlink("missing.txt", skill / "dangling")
        os.symlink("loop-b", skill / "loop-a")
        os.symlink("loop-a", skill / "loop-b")
        os.symlink("..", skill / "dots")
        os.symlink("../../.git/config", skill / "gitconf")
        os.symlink("SKILL.md/../SKILL.md", skill / "through-file")
        commit_all(clone)
        with scanned(skill) as copy:
            assert sorted(p for p, _ in copy.links) == [
                "dangling",
                "dots",
                "gitconf",
                "loop-a",
                "loop-b",
                "through-file",
            ]
            assert "[core]" not in "".join(files_of(copy.path).values())

    def test_a_link_that_leaves_the_clone_and_comes_back_is_recorded(self, clone):
        skill = clone / "skills" / "a"
        # `lib` is the clone's own folder name: the path is real, but it leaves the clone.
        put(clone / "lib" / "skills" / "a" / "SKILL.md", "inside the clone")
        os.symlink("../../../lib/skills/a/SKILL.md", skill / "back.md")
        commit_all(clone)
        with scanned(skill) as copy:
            assert copy.links == [("back.md", "../../../lib/skills/a/SKILL.md")]

    def test_a_clean_skill_has_no_forced_incomplete_reason(self, clone):
        commit_all(clone)
        with scanned(clone / "skills" / "a") as copy:
            assert copy.links == []
            assert snapshot.scan_forced_incomplete(copy) is None

    def test_the_fingerprint_changes_with_the_recorded_links(self, clone):
        skill = clone / "skills" / "a"
        os.symlink("../../shared", skill / "dirlink")
        first = commit_all(clone)
        os.unlink(skill / "dirlink")
        os.symlink("../../elsewhere", skill / "dirlink")
        second = commit_all(clone)
        with (
            scanned(skill, commit=first) as one,
            scanned(skill, commit=second) as two,
        ):
            assert one.tree_hash == two.tree_hash
            assert one.fingerprint != two.fingerprint

    def test_a_scanner_that_follows_links_finds_nothing_item4(self, clone, secret):
        skill = clone / "skills" / "a"
        os.symlink(str(secret), skill / "notes.md")
        commit_all(clone)
        with scanned(skill) as copy:
            assert not (copy.path / "notes.md").exists()
            # the stub `skilljudge hash` follows links with rglob; there is none to follow
            before = rule.skill_hash(copy.path).skill_sha256
        secret.write_text("A DIFFERENT SECRET")
        with scanned(skill) as copy:
            assert rule.skill_hash(copy.path).skill_sha256 == before

    def test_no_symlink_call_remains_in_the_scanned_copy_code_item4(self):
        assert "make_scanned_copy" in COPY_NAMES
        code = "\n".join(inspect.getsource(getattr(skillm, name)) for name in COPY_NAMES)
        code = re.sub(r'""".*?"""|#[^\n]*', "", code, flags=re.S)
        assert "symlink(" not in code
        assert "rmtree" not in code  # item 8: removal goes through folder descriptors

    def test_a_link_never_writes_through_another_link(self, clone, secret):
        skill = clone / "skills" / "a"
        os.symlink(str(secret.parent), skill / "sub")
        os.symlink("../../shared/lib.txt", skill / "other.txt")
        commit_all(clone)
        before = secret.read_text()
        with scanned(skill):
            pass
        assert secret.read_text() == before


class TestPortableNames:
    """Item 3: every component, of tree paths, clone and skill names, link targets."""

    @pytest.mark.parametrize(
        "part",
        [
            "",
            ".",
            "..",
            "a/b",
            "a\\b",
            "..\\..\\marker",
            "C:",
            "C:x",
            "x:y",
            "a\0b",
            "a\x01b",
            "a\x7fb",
            "trailing.",
            "trailing ",
            "con",
            "CON",
            "nul.txt",
            "Com1",
            "lpt9.md",
            "aux",
            "prn",
        ],
    )
    def test_bad_components_are_refused(self, part):
        with pytest.raises(fsutil.CopyError):
            fsutil._check_component(part, "path component")

    @pytest.mark.parametrize(
        "part", ["SKILL.md", ".github", ".env", "a b", "a.b.c", "console", "com10", "é"]
    )
    def test_ordinary_components_pass(self, part):
        assert fsutil._check_component(part, "path component") == part

    @pytest.mark.parametrize("name", [".tmp", ".hidden", ".git", "C:x", "a:b", "con"])
    def test_names_of_clones_and_skills_have_no_leading_dot_or_colon(self, name):
        with pytest.raises(fsutil.CopyError):
            skillm_vetted.vetted_path(name, "a")
        with pytest.raises(fsutil.CopyError):
            skillm_vetted.vetted_path("lib", name)
        with pytest.raises(fsutil.CopyError):
            fsutil.lock_key(name, "a")

    @pytest.mark.parametrize(
        "target, parts",
        [
            ("a/b", ["a", "b"]),
            ("../x/./y", ["..", "x", ".", "y"]),
            ("a//b", ["a", "", "b"]),
        ],
    )
    def test_link_targets_with_plain_parts_split(self, target, parts):
        assert snapshot._split_target(target) == parts

    @pytest.mark.parametrize(
        "target",
        ["", "/abs", "\\abs", "C:x", "..\\x", "a/b:c/d", "dir/aux/x", "a/b./c", "a\0b",
         "x/con.txt"],
    )  # fmt: skip
    def test_link_targets_with_a_bad_part_do_not_resolve(self, target):
        assert snapshot._split_target(target) is None

    @NEEDS_LINKS
    def test_a_link_to_a_reserved_name_stays_recorded(self, clone):
        skill = clone / "skills" / "a"
        os.symlink("../../shared/lib.txt", skill / "ok.txt")
        os.symlink("../../shared/con.txt", skill / "bad.txt")
        put(clone / "shared" / "con.txt", "reserved on Windows")
        commit_all(clone)
        with scanned(skill) as copy:
            assert files_of(copy.path)["ok.txt"] == "shared text\n"
            assert [p for p, _ in copy.links] == ["bad.txt"]

    @pytest.mark.parametrize("name", ["..\\..\\marker", "con.txt", "x:y", "tail."])
    def test_a_tree_entry_with_a_bad_name_fails_the_copy(self, clone, tmp_path, name):
        skill = crafted_clone(
            clone,
            [
                ("100644", "SKILL.md", blob(clone, "x")),
                ("100644", name, blob(clone, "y")),
            ],
        )
        with pytest.raises(fsutil.CopyError, match="refusing the path component"):
            scanned(skill)
        assert not (tmp_path / "marker").exists()

    def test_check_inside_catches_a_path_that_resolves_outside(self, tmp_path, secret):
        root = tmp_path / "root"
        root.mkdir()
        os.symlink(str(secret.parent), root / "x")
        with fsutil._Dir.open_root(root) as top:
            tree = copies._DirTree(top)
            tree.check_inside("plain/file")
            with pytest.raises(fsutil.CopyError, match="outside the copy"):
                tree.check_inside("x/file")


class TestGitNames:
    """Item 17: every spelling that macOS or Windows treats as `.git`."""

    @pytest.mark.parametrize(
        "part",
        [
            ".git",
            ".GIT",
            ".Git",
            ".git.",
            ".git..",
            ".git ",
            ".git. .",
            "git~1",
            "GIT~1",
            "git~1.",
            ".g‌it",  # zero width non-joiner
            "﻿.git",  # byte order mark
            ".gi­t",  # soft hyphen
            ".g⁠it",  # word joiner
            ".git️",  # variation selector
            "᠋.git",  # Mongolian free variation selector
            # These fullwidth variants exercise NFKC normalization.
            "．git",  # noqa: RUF001
            "．ＧＩＴ",  # noqa: RUF001
            "\U000e0001.git",  # tag character
        ],
    )
    def test_every_variant_is_a_git_name(self, part):
        assert fsutil._is_git_name(part)

    @pytest.mark.parametrize(
        "part",
        [".gitignore", ".gitattributes", "git", "git~2", ".github", "x.git", "", "."],
    )
    def test_other_names_are_not(self, part):
        assert not fsutil._is_git_name(part)

    def test_nfc_and_nfd_forms_of_the_same_name_agree(self):
        import unicodedata

        for name in ("é.git", ".gité", "é.git"):
            nfc = unicodedata.normalize("NFC", name)
            nfd = unicodedata.normalize("NFD", name)
            assert fsutil._is_git_name(nfc) == fsutil._is_git_name(nfd)

    @pytest.mark.parametrize("name", [".git.", ".git ", "git~1", ".g‌it", ".GIT"])
    def test_tree_paths_are_dropped_in_a_git_clone(self, clone, name):
        skill_md = blob(clone, "x")
        evil = raw_tree(clone, [("100644", "config", blob(clone, "token=SECRET"))])
        skill = crafted_clone(clone, [("100644", "SKILL.md", skill_md), ("40000", name, evil)])
        with scanned(skill) as copy:
            assert files_of(copy.path) == {"SKILL.md": "x"}
            assert copy.skipped == [f"{name}: git folder left out"]

    @pytest.mark.parametrize("name", [".git.", ".git ", "git~1", ".g‌it", ".GIT"])
    def test_tree_paths_are_dropped_in_a_plain_folder(self, bare_home, name):
        folder = bare_home.library / "dl"
        put(folder / "SKILL.md", "x")
        put(folder / "vendor" / name / "config", "token=SECRET")
        with scanned(folder) as copy:
            assert files_of(copy.path) == {"SKILL.md": "x"}
            assert copy.skipped == [f"vendor/{name}: git folder left out"]

    @NEEDS_LINKS
    @pytest.mark.parametrize("name", [".git.", "git~1", ".g‌it"])
    def test_a_link_into_such_a_folder_is_recorded_not_copied(self, bare_home, name):
        folder = bare_home.library / "dl"
        put(folder / "SKILL.md", "x")
        put(folder / name / "config", "token=SECRET")
        os.symlink(f"{name}/config", folder / "cfg")
        with scanned(folder) as copy:
            assert copy.links == [("cfg", f"{name}/config")]
            assert "SECRET" not in "".join(files_of(copy.path).values())

    @pytest.mark.parametrize("name", [".git.", "git~1", ".g‌it"])
    def test_a_vetted_source_with_such_a_folder_is_refused(self, tmp_path, name):
        source = tmp_path / "src"
        put(source / "SKILL.md", "x")
        put(source / name / "config", "x")
        with pytest.raises(fsutil.CopyError, match="git folder"):
            skillm_vetted.make_vetted_copy(source, "lib", "a")


class TestTreeConflicts:
    """Item 1: duplicates and leaf/folder conflicts are refused before any write."""

    def entry(self):
        return snapshot._TreeEntry("file")

    def test_duplicate_leaf(self):
        snap = snapshot._Snapshot(Path("."))
        snap._add("a", self.entry())
        with pytest.raises(fsutil.CopyError, match="twice"):
            snap._add("a", self.entry())

    def test_leaf_then_folder_below_it(self):
        snap = snapshot._Snapshot(Path("."))
        snap._add("a", snapshot._TreeEntry("link", target="x"))
        with pytest.raises(fsutil.CopyError, match="both a file or link and a folder"):
            snap._add("a/b", self.entry())

    def test_folder_below_it_then_leaf(self):
        snap = snapshot._Snapshot(Path("."))
        snap._add("a/b", self.entry())
        with pytest.raises(fsutil.CopyError, match="twice"):
            snap._add("a", self.entry())

    def test_every_ancestor_must_be_a_folder(self):
        snap = snapshot._Snapshot(Path("."))
        snap._add("x/y", self.entry())
        with pytest.raises(fsutil.CopyError):
            snap._add("x/y/z/w", self.entry())

    def test_a_crafted_tree_with_a_link_and_a_folder_of_one_name(self, clone, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        inner = raw_tree(clone, [("120000", "b", blob(clone, "../../../escaped"))])
        skill = crafted_clone(
            clone,
            [
                ("120000", "a", blob(clone, str(outside))),
                ("40000", "a", inner),
                ("100644", "SKILL.md", blob(clone, "x")),
            ],
        )
        with pytest.raises(fsutil.CopyError, match=r"appears twice|both a file or link"):
            scanned(skill)
        assert list(outside.iterdir()) == []

    def test_a_crafted_tree_with_one_name_twice(self, clone):
        skill = crafted_clone(
            clone,
            [
                ("100644", "SKILL.md", blob(clone, "x")),
                ("100644", "SKILL.md", blob(clone, "y")),
            ],
        )
        with pytest.raises(fsutil.CopyError, match="twice"):
            scanned(skill)

    def test_a_failed_copy_leaves_no_temp_folder(self, clone, monkeypatch, tmp_path):
        skill = crafted_clone(
            clone,
            [
                ("100644", "SKILL.md", blob(clone, "x")),
                ("100644", "SKILL.md", blob(clone, "y")),
            ],
        )
        scratch = tmp_path / "tmpdir"
        scratch.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(scratch))
        with pytest.raises(fsutil.CopyError):
            scanned(skill)
        assert list(scratch.iterdir()) == []


class TestGitMetadataIsNotTrusted:
    """Item 2: refuse a clone whose own git metadata could send git elsewhere."""

    @pytest.fixture
    def ready(self, clone):
        commit_all(clone)
        return clone

    def run(self, clone):
        return scanned(clone / "skills" / "a")

    @NEEDS_LINKS
    def test_a_git_folder_that_is_a_link(self, ready, tmp_path):
        real = tmp_path / "other-git"
        shutil.move(str(ready / ".git"), real)
        os.symlink(str(real), ready / ".git")
        with pytest.raises(fsutil.CopyError, match="not a real folder"):
            self.run(ready)

    def test_a_gitfile(self, ready, tmp_path):
        real = tmp_path / "other-git"
        shutil.move(str(ready / ".git"), real)
        (ready / ".git").write_text(f"gitdir: {real}\n")
        with pytest.raises(fsutil.CopyError, match="not a real folder"):
            self.run(ready)

    @pytest.mark.parametrize("name", ["alternates", "http-alternates"])
    def test_alternates(self, ready, tmp_path, name):
        info = ready / ".git" / "objects" / "info"
        info.mkdir(parents=True, exist_ok=True)
        (info / name).write_text(str(tmp_path / "objects") + "\n")
        with pytest.raises(fsutil.CopyError, match="borrows objects"):
            self.run(ready)

    def test_replace_refs(self, ready):
        head = git(ready, "rev-parse", "HEAD")
        git(ready, "update-ref", "refs/replace/" + head, head)
        with pytest.raises(fsutil.CopyError, match="replace refs"):
            self.run(ready)

    def test_replace_refs_packed(self, ready):
        head = git(ready, "rev-parse", "HEAD")
        (ready / ".git" / "packed-refs").write_text(f"{head} refs/replace/{head}\n")
        with pytest.raises(fsutil.CopyError, match="replace refs"):
            self.run(ready)

    @pytest.mark.parametrize(
        "key, value",
        [
            ("extensions.partialClone", "origin"),
            ("remote.origin.promisor", "true"),
            ("remote.origin.partialclonefilter", "blob:none"),
            ("include.path", "/tmp/other-config"),
            ("includeIf.gitdir:/x/.path", "/tmp/other-config"),
            ("core.worktree", "/tmp"),
        ],
    )
    def test_local_config_that_widens_what_git_reads(self, ready, key, value):
        git(ready, "config", "--local", key, value)
        with pytest.raises(fsutil.CopyError, match="config"):
            self.run(ready)

    def test_a_promisor_pack(self, ready):
        git(ready, "gc", "-q")
        pack = next((ready / ".git" / "objects" / "pack").glob("*.pack"))
        pack.with_suffix(".promisor").write_text("")
        with pytest.raises(fsutil.CopyError, match="promisor"):
            self.run(ready)

    def test_a_shared_commondir(self, ready):
        (ready / ".git" / "commondir").write_text("../elsewhere\n")
        with pytest.raises(fsutil.CopyError, match="borrows objects"):
            self.run(ready)

    @NEEDS_LINKS
    @pytest.mark.parametrize("name", ["objects", "refs", "HEAD", "config"])
    def test_core_entries_that_are_links(self, ready, tmp_path, name):
        target = ready / ".git" / name
        moved = tmp_path / ("moved-" + name)
        shutil.move(str(target), moved)
        os.symlink(str(moved), target)
        with pytest.raises(fsutil.CopyError, match="is a link"):
            self.run(ready)

    def test_git_runs_with_a_hardened_environment(self, monkeypatch):
        monkeypatch.setenv("GIT_DIR", "/nowhere")
        monkeypatch.setenv("GIT_ALTERNATE_OBJECT_DIRECTORIES", "/nowhere")
        env = skillm_git._git_env()
        assert "GIT_DIR" not in env
        assert "GIT_ALTERNATE_OBJECT_DIRECTORIES" not in env
        assert env["GIT_NO_REPLACE_OBJECTS"] == "1"
        assert env["GIT_NO_LAZY_FETCH"] == "1"
        assert env["GIT_CONFIG_NOSYSTEM"] == "1"
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull
        assert env["GIT_TERMINAL_PROMPT"] == "0"

    def test_git_runs_with_hardened_options(self):
        args = skillm_git._git_args(Path("/x"), "ls-tree")
        pairs = [args[i + 1] for i, a in enumerate(args) if a == "-c"]
        assert "protocol.allow=never" in pairs
        assert "core.fsmonitor=false" in pairs
        assert f"core.hooksPath={os.devnull}" in pairs

    def test_the_global_git_config_is_not_read(self, ready, bare_home):
        (bare_home.home / ".gitconfig").write_text(
            "[core]\n\tfsmonitor = /bin/false\n[alias]\n\tls-tree = !echo hacked\n"
        )
        with self.run(ready) as copy:
            assert "SKILL.md" in files_of(copy.path)

    @NEEDS_LINKS
    def test_a_clone_folder_that_is_a_link_is_refused(self, ready, tmp_path):
        link = paths.get_paths().library / "linked"
        os.symlink(str(ready), link)
        with pytest.raises(fsutil.CopyError, match="plain folder"):
            scanned(link / "skills" / "a", clone_root=link)


class TestPlainFolderIsReadThroughDescriptors:
    """Item 5."""

    @pytest.fixture
    def downloaded(self, bare_home):
        folder = bare_home.library / "example.invalid-skill"
        put(folder / "SKILL.md", "downloaded")
        put(folder / "helper.py", "print(1)\n", executable=True)
        return folder

    def test_copies_current_files(self, downloaded):
        with scanned(downloaded) as copy:
            assert copy.commit is None
            assert files_of(copy.path) == {
                "SKILL.md": "downloaded",
                "helper.py": "print(1)\n",
            }

    def test_nested_git_folder_is_left_out_and_named(self, downloaded):
        put(downloaded / "vendor" / ".git" / "config", "token=SECRET")
        put(downloaded / "vendor" / "code.py", "code")
        with scanned(downloaded) as copy:
            found = files_of(copy.path)
            assert "vendor/code.py" in found
            assert "SECRET" not in "".join(found.values())
            assert copy.skipped == ["vendor/.git: git folder left out"]

    @NEEDS_LINKS
    def test_links_follow_the_same_rules(self, downloaded, secret):
        put(downloaded / "real.txt", "real")
        os.symlink("real.txt", downloaded / "inside.txt")
        os.symlink(str(secret), downloaded / "abs.txt")
        os.symlink("../../../x", downloaded / "up.txt")
        with scanned(downloaded) as copy:
            found = files_of(copy.path)
            assert found["inside.txt"] == "real"
            assert sorted(p for p, _ in copy.links) == ["abs.txt", "up.txt"]
            assert "TOP-SECRET-MARKER" not in "".join(found.values())
            assert no_links(copy)

    @NEEDS_LINKS
    def test_a_link_into_a_nested_git_folder_is_recorded_r10g(self, downloaded):
        put(downloaded / "vendor" / ".git" / "config", "token=SECRET")
        os.symlink("vendor/.git/config", downloaded / "cfg")
        with scanned(downloaded) as copy:
            assert [p for p, _ in copy.links] == ["cfg"]
            assert "SECRET" not in "".join(files_of(copy.path).values())

    @NEEDS_LINKS
    def test_a_root_that_is_a_link_is_refused(self, bare_home, secret):
        bare_home.library.mkdir(parents=True, exist_ok=True)
        os.symlink(str(secret.parent), bare_home.library / "dl")
        with pytest.raises(fsutil.CopyError, match="plain folder"):
            scanned(bare_home.library / "dl")

    @NEEDS_LINKS
    def test_a_skill_folder_that_is_a_link_is_refused(self, bare_home, secret):
        clone_root = bare_home.library / "dl"
        clone_root.mkdir(parents=True)
        os.symlink(str(secret.parent), clone_root / "skill")
        with pytest.raises(fsutil.CopyError, match="not a plain folder"):
            scanned(clone_root / "skill")

    @POSIX
    @NEEDS_LINKS
    def test_a_folder_swapped_for_a_link_after_the_listing_is_not_followed(
        self, downloaded, secret
    ):
        put(downloaded / "data" / "file", "inside")
        outside = secret.parent / "data"
        put(outside / "file", "OUTSIDE-CONTENT")
        snap = snapshot._PlainSnapshot(downloaded)
        try:
            shutil.rmtree(downloaded / "data")
            os.symlink(str(outside), downloaded / "data")
            got: list[bytes] = []
            with pytest.raises(fsutil.CopyError, match="plain folder"):
                snap.copy_file("data/file", got.append)
            assert got == []
        finally:
            snap.close()

    @POSIX
    @NEEDS_LINKS
    def test_a_file_swapped_for_a_link_after_the_listing_is_not_followed(self, downloaded, secret):
        snap = snapshot._PlainSnapshot(downloaded)
        try:
            (downloaded / "helper.py").unlink()
            os.symlink(str(secret), downloaded / "helper.py")
            got: list[bytes] = []
            with pytest.raises(OSError):
                snap.copy_file("helper.py", got.append)
            assert got == []
        finally:
            snap.close()

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no fifo")
    def test_a_fifo_is_left_out_without_blocking(self, downloaded):
        os.mkfifo(downloaded / "pipe")
        with scanned(downloaded) as copy:
            assert "pipe" not in files_of(copy.path)
            assert copy.skipped == ["pipe: not a regular file or link, left out"]


class TestScannedCopyLimits:
    def test_file_ceiling_fails_and_leaves_no_temp_folder(self, clone, monkeypatch, tmp_path):
        for i in range(5):
            put(clone / "skills" / "a" / f"f{i}.txt")
        commit_all(clone)
        scratch = tmp_path / "tmpdir"
        scratch.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(scratch))
        monkeypatch.setattr(skillm, "COPY_MAX_FILES", 3)
        with pytest.raises(fsutil.CopyError, match="more than 3 files"):
            scanned(clone / "skills" / "a")
        assert list(scratch.iterdir()) == []

    def test_size_ceiling_fails(self, clone, monkeypatch):
        put(clone / "skills" / "a" / "big.txt", "x" * 100)
        commit_all(clone)
        monkeypatch.setattr(skillm, "COPY_MAX_BYTES", 50)
        with pytest.raises(fsutil.CopyError, match="larger than"):
            scanned(clone / "skills" / "a")

    @NEEDS_LINKS
    def test_entry_ceiling_counts_links_and_other_entries_item7(self, clone, monkeypatch):
        skill = clone / "skills" / "a"
        for i in range(8):
            os.symlink("/nowhere", skill / f"link{i}")  # none of them is copied
        commit_all(clone)
        monkeypatch.setattr(skillm, "COPY_MAX_ENTRIES", 6)
        with pytest.raises(fsutil.CopyError, match="more than 6 entries"):
            scanned(skill)

    def test_entry_ceiling_counts_entries_outside_the_skill_item7(self, clone, monkeypatch):
        for i in range(10):
            put(clone / "elsewhere" / f"f{i}.txt")
        commit_all(clone)
        monkeypatch.setattr(skillm, "COPY_MAX_ENTRIES", 8)
        with pytest.raises(fsutil.CopyError, match="more than 8 entries"):
            scanned(clone / "skills" / "a")

    def test_entry_ceiling_in_a_plain_folder(self, bare_home, monkeypatch):
        folder = bare_home.library / "dl"
        for i in range(6):
            put(folder / "d" / f"f{i}.txt")
        monkeypatch.setattr(skillm, "COPY_MAX_ENTRIES", 4)
        with pytest.raises(fsutil.CopyError, match="more than 4 entries"):
            scanned(folder)

    def test_path_length_ceiling(self, clone, monkeypatch):
        put(clone / "skills" / "a" / ("n" * 40) / "f.txt")
        commit_all(clone)
        monkeypatch.setattr(skillm, "COPY_MAX_PATH", 40)
        with pytest.raises(fsutil.CopyError, match="too long or too deep"):
            scanned(clone / "skills" / "a")

    def test_depth_ceiling(self, clone, monkeypatch):
        put(clone / "skills" / "a" / "d1" / "d2" / "d3" / "d4" / "f.txt")
        commit_all(clone)
        monkeypatch.setattr(skillm, "COPY_MAX_DEPTH", 5)
        with pytest.raises(fsutil.CopyError, match="too long or too deep"):
            scanned(clone / "skills" / "a")

    def test_a_slow_git_is_killed_at_the_deadline_item7(
        self, clone, monkeypatch, bare_home, tmp_path
    ):
        commit_all(clone)
        marker = tmp_path / "git-started"
        fake = bare_home.bin_dir / "git"
        fake.write_text(
            f"#!{sys.executable}\nimport pathlib, time\n"
            f"pathlib.Path({str(marker)!r}).write_text('x')\ntime.sleep(60)\n"
        )
        fake.chmod(0o755)
        monkeypatch.setattr(skillm, "GIT_DEADLINE_SECONDS", 0.5)
        started = time.monotonic()
        with pytest.raises(fsutil.CopyError, match=r"did not finish within 0.5 seconds"):
            scanned(clone / "skills" / "a")
        assert time.monotonic() - started < 20
        assert marker.exists()

    def test_relpath_check_refuses_dot_dot_and_empty_parts(self):
        for bad in ("../x", "a//b", "a/./b", "a/\0b", ""):
            with pytest.raises(fsutil.CopyError):
                fsutil._check_relpath(bad)
        fsutil._check_relpath("a/b.txt")


# --- Vetted copies ---


def make_source(base: Path, files: dict[str, str] | None = None) -> Path:
    source = base / "src"
    for rel, text in (files or {"SKILL.md": "skill", "sub/data.txt": "data"}).items():
        put(source / rel, text)
    return source


def vetted_files(clone="lib", skill="a"):
    return files_of(skillm_vetted.vetted_path(clone, skill))


def work_folders():
    """What is left under vetted/.tmp (nothing, after a clean run)."""
    tmp = paths.get_paths().vetted / ".tmp"
    return sorted(p.name for p in tmp.iterdir()) if tmp.is_dir() else []


def clone_entries(clone="lib"):
    return sorted(p.name for p in (paths.get_paths().vetted / clone).iterdir())


class TestVettedCopy:
    def test_makes_a_read_only_copy_in_the_vetted_folder(self, tmp_path):
        source = make_source(tmp_path)
        put(source / "run.sh", "echo", executable=True)
        copy = skillm_vetted.make_vetted_copy(source, "lib", "a")
        assert copy.path == paths.get_paths().vetted / "lib" / "a"
        assert vetted_files() == {
            "SKILL.md": "skill",
            "sub/data.txt": "data",
            "run.sh": "echo",
        }
        assert copy.sha256 == copies.hash_folder(copy.path)
        assert copy.left_out == []
        assert work_folders() == []
        assert clone_entries() == ["a"]

    @NOT_ROOT
    def test_files_and_folders_are_read_only(self, tmp_path):
        source = make_source(tmp_path)
        put(source / "run.sh", "echo", executable=True)
        copy = skillm_vetted.make_vetted_copy(source, "lib", "a")
        modes = {
            p.relative_to(copy.path).as_posix() or ".": stat.S_IMODE(p.lstat().st_mode)
            for p in [copy.path, *copy.path.rglob("*")]
        }
        assert modes == {
            ".": 0o555,
            "SKILL.md": 0o444,
            "sub": 0o555,
            "sub/data.txt": 0o444,
            "run.sh": 0o555,
        }
        with pytest.raises(PermissionError):
            (copy.path / "SKILL.md").write_text("tamper")
        with pytest.raises(PermissionError):
            (copy.path / "sub" / "new.txt").write_text("tamper")

    def test_from_a_scanned_copy_checks_its_recorded_hash_item6(self, clone):
        commit_all(clone)
        with scanned(clone / "skills" / "a") as copy:
            vetted = skillm_vetted.make_vetted_copy(copy, "lib", "a")
            assert vetted.sha256 == copy.tree_hash
            assert vetted_files() == {
                "SKILL.md": "---\nname: a\n---\n",
                "run.sh": "echo hi\n",
            }

    @NEEDS_LINKS
    def test_a_scanner_that_changed_the_copy_blocks_the_vetted_copy_item6(self, clone):
        commit_all(clone)
        with scanned(clone / "skills" / "a") as copy:
            make_writable(copy.path)
            (copy.path / "SKILL.md").write_text("rewritten by a scanner")
            with pytest.raises(fsutil.CopyError, match="changed after it was built"):
                skillm_vetted.make_vetted_copy(copy, "lib", "a")
        assert not skillm_vetted.vetted_path("lib", "a").exists()
        assert work_folders() == []

    def test_an_added_file_blocks_it_too(self, clone):
        commit_all(clone)
        with scanned(clone / "skills" / "a") as copy:
            make_writable(copy.path)
            put(copy.path / "extra.txt", "dropped by a scanner")
            with pytest.raises(fsutil.CopyError, match="changed after it was built"):
                skillm_vetted.make_vetted_copy(copy, "lib", "a")

    def test_an_explicit_expected_hash_is_checked_for_a_plain_source(self, tmp_path):
        source = make_source(tmp_path)
        good = copies.hash_folder(source)
        skillm_vetted.make_vetted_copy(source, "lib", "a", expected_hash=good)
        with pytest.raises(fsutil.CopyError, match="changed after it was built"):
            skillm_vetted.make_vetted_copy(source, "lib", "b", expected_hash="0" * 64)
        assert not skillm_vetted.vetted_path("lib", "b").exists()

    @NEEDS_LINKS
    def test_links_are_left_out_and_named_r10f(self, tmp_path, secret):
        source = make_source(tmp_path)
        os.symlink(str(secret), source / "abs.txt")
        os.symlink("SKILL.md", source / "sub" / "alias.md")
        copy = skillm_vetted.make_vetted_copy(source, "lib", "a")
        assert copy.left_out == ["abs.txt", "sub/alias.md"]
        assert vetted_files() == {"SKILL.md": "skill", "sub/data.txt": "data"}
        assert not [p for p in copy.path.rglob("*") if p.is_symlink()]

    def test_the_links_a_scanned_copy_lost_are_named_in_left_out(self, clone):
        skill = clone / "skills" / "a"
        os.symlink("../../shared", skill / "dirlink")
        commit_all(clone)
        with scanned(skill) as copy:
            vetted = skillm_vetted.make_vetted_copy(copy, "lib", "a")
        assert vetted.left_out == ["dirlink"]

    def test_a_git_folder_in_the_source_is_refused(self, tmp_path):
        source = make_source(tmp_path)
        put(source / ".git" / "config", "x")
        with pytest.raises(fsutil.CopyError, match="git folder"):
            skillm_vetted.make_vetted_copy(source, "lib", "a")
        assert not skillm_vetted.vetted_path("lib", "a").exists()
        assert work_folders() == []

    def test_replaces_an_earlier_copy_whole(self, tmp_path):
        first = skillm_vetted.make_vetted_copy(
            make_source(tmp_path, {"SKILL.md": "v1", "old.txt": "o"}), "lib", "a"
        )
        newer = tmp_path / "newer"
        put(newer / "SKILL.md", "v2")
        second = skillm_vetted.make_vetted_copy(newer, "lib", "a")
        assert vetted_files() == {"SKILL.md": "v2"}
        assert first.sha256 != second.sha256
        assert work_folders() == []
        assert clone_entries() == ["a"]

    @NOT_ROOT
    def test_a_failure_while_copying_keeps_the_old_copy_and_no_temp(self, tmp_path):
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "one"), "lib", "a")
        before = vetted_files()
        bad = make_source(tmp_path / "two", {"SKILL.md": "v2", "z-unreadable.txt": "z"})
        unreadable = bad / "z-unreadable.txt"
        unreadable.chmod(0)
        try:
            with pytest.raises(fsutil.CopyError):
                skillm_vetted.make_vetted_copy(bad, "lib", "a")
        finally:
            unreadable.chmod(0o600)
        assert vetted_files() == before
        assert work_folders() == []

    def test_work_folders_live_in_a_dedicated_tmp_folder_item9(self, tmp_path, monkeypatch):
        seen = []
        real = skillm_vetted._publish

        def spy(txn, clone_dir, skill):
            seen.append((txn.path, clone_dir.path))
            return real(txn, clone_dir, skill)

        monkeypatch.setattr(skillm, "_publish", spy)
        skillm_vetted.make_vetted_copy(make_source(tmp_path), "lib", "a")
        vetted = paths.get_paths().vetted
        assert seen and seen[0][0].parent == vetted / ".tmp"
        assert seen[0][1] == vetted / "lib"

    @POSIX
    def test_the_exchange_is_atomic_when_the_platform_has_it_item10(self, tmp_path):
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "one"), "lib", "a")
        probe = Path(tempfile.mkdtemp(dir=paths.get_paths().vetted))
        try:
            with fsutil._Dir.open_root(probe) as a, fsutil._Dir.open_root(probe) as b:
                if not skillm_vetted._renameat2_exchange(a, "none", b, "none") and (
                    sys.platform == "linux"
                ):
                    pytest.skip("no renameat2 here")
        except OSError:
            pass  # ENOENT for the probe names: the call exists
        finally:
            shutil.rmtree(probe, ignore_errors=True)
        if sys.platform != "linux":
            pytest.skip("RENAME_EXCHANGE is Linux only")
        link = skillm_vetted.vetted_path("lib", "a") / "SKILL.md"
        missing: list[int] = []
        stop = threading.Event()

        def watch():
            while not stop.is_set():
                if not link.exists():
                    missing.append(1)

        reader = threading.Thread(target=watch)
        reader.start()
        try:
            for i in range(40):
                skillm_vetted.make_vetted_copy(
                    make_source(tmp_path / f"n{i}", {"SKILL.md": f"v{i}"}), "lib", "a"
                )
        finally:
            stop.set()
            reader.join()
        assert missing == []
        assert vetted_files() == {"SKILL.md": "v39"}

    def test_the_exchange_is_used_for_a_replacement(self, tmp_path, monkeypatch):
        calls = []
        real = skillm_vetted._renameat2_exchange

        def spy(*args):
            calls.append(real(*args))
            return calls[-1]

        monkeypatch.setattr(skillm, "_renameat2_exchange", spy)
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "one"), "lib", "a")
        assert calls == []  # nothing to exchange the first time
        skillm_vetted.make_vetted_copy(
            make_source(tmp_path / "two", {"SKILL.md": "v2"}), "lib", "a"
        )
        assert len(calls) == 1
        if sys.platform == "linux":
            assert calls == [True]
        assert vetted_files() == {"SKILL.md": "v2"}

    def test_without_the_exchange_two_renames_park_the_old_copy_item10(self, tmp_path, monkeypatch):
        monkeypatch.setattr(skillm, "_renameat2_exchange", lambda *a: False)
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "one"), "lib", "a")
        skillm_vetted.make_vetted_copy(
            make_source(tmp_path / "two", {"SKILL.md": "v2"}), "lib", "a"
        )
        assert vetted_files() == {"SKILL.md": "v2"}
        assert work_folders() == []

    def test_a_failed_exchange_keeps_the_old_copy(self, tmp_path, monkeypatch):
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "one"), "lib", "a")
        before = vetted_files()

        def boom(*_args):
            raise OSError("simulated exchange failure")

        monkeypatch.setattr(skillm, "_renameat2_exchange", boom)
        newer = make_source(tmp_path / "two", {"SKILL.md": "v2"})
        with pytest.raises(fsutil.CopyError, match="simulated"):
            skillm_vetted.make_vetted_copy(newer, "lib", "a")
        assert vetted_files() == before
        assert work_folders() == []

    def test_a_failed_second_rename_puts_the_old_copy_back(self, tmp_path, monkeypatch):
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "one"), "lib", "a")
        before = vetted_files()
        real_rename = fsutil._Dir.rename

        def failing(self, name, dest, new_name):
            if name == "new":
                raise OSError("simulated rename failure")
            return real_rename(self, name, dest, new_name)

        newer = make_source(tmp_path / "two", {"SKILL.md": "v2"})
        with monkeypatch.context() as patched:
            patched.setattr(skillm, "_renameat2_exchange", lambda *a: False)
            patched.setattr(fsutil._Dir, "rename", failing)
            with pytest.raises(fsutil.CopyError, match="simulated"):
                skillm_vetted.make_vetted_copy(newer, "lib", "a")
        assert vetted_files() == before
        assert work_folders() == []

    def park(self, token, clone, skill, text="the old copy", meta=None):
        """A work folder as an interrupted fallback publish leaves it."""
        tmp = paths.get_paths().vetted / ".tmp" / token
        put(tmp / "old" / "SKILL.md", text)
        meta = json.dumps({"clone": clone, "skill": skill}) if meta is None else meta
        put(tmp / "meta", meta)
        put(tmp / "new" / "SKILL.md", "half written")
        (tmp / "old").chmod(0o755)  # as the fallback leaves the parked folder
        return tmp

    def test_an_interrupted_run_is_recovered_under_the_lock_item9_item10(self, tmp_path):
        skillm_vetted.make_vetted_copy(
            make_source(tmp_path / "x", {"SKILL.md": "other"}), "lib", "b"
        )
        self.park("deadbeefdeadbeef", "lib", "a")  # died before the new one was in place
        assert not skillm_vetted.vetted_path("lib", "a").exists()
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "two", {"SKILL.md": "z"}), "lib", "b")
        assert vetted_files() == {"SKILL.md": "the old copy"}
        assert work_folders() == []

    @NOT_ROOT
    def test_a_recovered_copy_is_read_only_again_item9(self, tmp_path):
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "x"), "lib", "b")
        self.park("deadbeefdeadbeef", "lib", "a")
        skillm_vetted.drop_vetted_copy("lib", "zzz")
        path = skillm_vetted.vetted_path("lib", "a")
        assert stat.S_IMODE(path.stat().st_mode) == 0o555
        with pytest.raises(PermissionError):
            (path / "new.txt").write_text("tamper")

    def test_the_recovered_name_is_exactly_the_recorded_one_item9(self, tmp_path):
        # " demo" is a legal name; it must not come back as "demo"
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "x"), "lib", "b")
        self.park("deadbeefdeadbeef", "lib", " demo")
        skillm_vetted.drop_vetted_copy("lib", "zzz")
        assert clone_entries() == [" demo", "b"]
        assert vetted_files(skill=" demo") == {"SKILL.md": "the old copy"}

    def test_stale_work_folders_with_a_published_copy_are_just_removed(self, tmp_path):
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "one"), "lib", "a")
        self.park("0123456789abcdef", "lib", "a", text="stale")
        before = vetted_files()
        skillm_vetted.drop_vetted_copy("lib", "zzz")
        assert vetted_files() == before
        assert work_folders() == []

    @pytest.mark.parametrize(
        "meta",
        [
            "lib\na\n",  # the old, ambiguous format
            '{"clone": "../../etc", "skill": "passwd"}',
            '{"clone": "lib"}',
            '{"clone": "lib", "skill": "a", "extra": 1}',
            '{"clone": "lib", "clone": "x", "skill": "a"}',
            '{"clone": 1, "skill": "a"}',
            "not json",
        ],
    )
    def test_a_bad_meta_record_keeps_the_parked_copy_item9(self, tmp_path, meta):
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "one"), "lib", "a")
        before = vetted_files()
        self.park("0123456789abcdef", "lib", "a", text="maybe the only copy", meta=meta)
        skillm_vetted.drop_vetted_copy("lib", "zzz")
        assert vetted_files() == before
        assert work_folders() == ["0123456789abcdef"]  # not deleted
        assert not (paths.get_paths().skillm / "etc").exists()

    def test_a_parked_copy_without_a_meta_record_is_kept_item9(self, tmp_path):
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "x"), "lib", "b")
        tmp = self.park("deadbeefdeadbeef", "lib", "a")
        (tmp / "meta").unlink()
        skillm_vetted.drop_vetted_copy("lib", "zzz")
        assert work_folders() == ["deadbeefdeadbeef"]
        assert (tmp / "old" / "SKILL.md").read_text() == "the old copy"

    def test_a_failed_restore_keeps_the_parked_copy_item9(self, tmp_path, monkeypatch):
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "x"), "lib", "b")
        self.park("deadbeefdeadbeef", "lib", "a")
        real = fsutil._Dir.rename

        def failing(self, name, dest, new_name):
            if name == "old":
                raise OSError("simulated restore failure")
            return real(self, name, dest, new_name)

        with monkeypatch.context() as patched:
            patched.setattr(fsutil._Dir, "rename", failing)
            skillm_vetted.drop_vetted_copy("lib", "zzz")
        assert work_folders() == ["deadbeefdeadbeef"]
        assert not skillm_vetted.vetted_path("lib", "a").exists()
        skillm_vetted.drop_vetted_copy("lib", "zzz")  # the next run restores it
        assert vetted_files() == {"SKILL.md": "the old copy"}
        assert work_folders() == []

    def test_a_skill_with_a_temp_like_name_is_never_swept_item9(self, tmp_path):
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "one"), "lib", "demo.new-1234abcd")
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "two"), "lib", "demo")
        skillm_vetted.drop_vetted_copy("lib", "demo")
        assert clone_entries() == ["demo.new-1234abcd"]
        assert vetted_files(skill="demo.new-1234abcd")["SKILL.md"] == "skill"

    @pytest.mark.parametrize("bad", ["", ".", "..", "a/b", "a\\b", "x\0y", ".git", ".tmp"])
    def test_names_must_be_one_plain_folder_name(self, tmp_path, bad):
        source = make_source(tmp_path)
        with pytest.raises(fsutil.CopyError):
            skillm_vetted.make_vetted_copy(source, bad, "a")
        with pytest.raises(fsutil.CopyError):
            skillm_vetted.make_vetted_copy(source, "lib", bad)
        with pytest.raises(fsutil.CopyError):
            skillm_vetted.drop_vetted_copy("lib", bad)
        assert not paths.get_paths().vetted.exists()

    @NEEDS_LINKS
    def test_a_linked_clone_folder_is_refused(self, tmp_path, secret):
        vetted = paths.get_paths().vetted
        vetted.mkdir(parents=True)
        os.symlink(str(secret.parent), vetted / "lib")
        with pytest.raises(fsutil.CopyError, match="plain folder"):
            skillm_vetted.make_vetted_copy(make_source(tmp_path), "lib", "a")
        assert sorted(p.name for p in secret.parent.iterdir()) == ["secret.txt"]

    @NEEDS_LINKS
    def test_a_linked_vetted_folder_is_refused(self, tmp_path, secret):
        paths.get_paths().skillm.mkdir(parents=True)
        os.symlink(str(secret.parent), paths.get_paths().vetted)
        with pytest.raises(fsutil.CopyError, match="plain folder"):
            skillm_vetted.make_vetted_copy(make_source(tmp_path), "lib", "a")
        assert sorted(p.name for p in secret.parent.iterdir()) == ["secret.txt"]

    @NEEDS_LINKS
    def test_a_linked_tmp_folder_is_refused(self, tmp_path, secret):
        vetted = paths.get_paths().vetted
        vetted.mkdir(parents=True)
        os.symlink(str(secret.parent), vetted / ".tmp")
        with pytest.raises(fsutil.CopyError, match="plain folder"):
            skillm_vetted.make_vetted_copy(make_source(tmp_path), "lib", "a")
        assert sorted(p.name for p in secret.parent.iterdir()) == ["secret.txt"]

    def test_install_folders_see_the_replacement_through_a_link(self, tmp_path):
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "one"), "lib", "a")
        link = tmp_path / "install-link"
        os.symlink(skillm_vetted.vetted_path("lib", "a"), link)
        skillm_vetted.make_vetted_copy(
            make_source(tmp_path / "two", {"SKILL.md": "v2"}), "lib", "a"
        )
        assert (link / "SKILL.md").read_text() == "v2"


class TestDropVettedCopy:
    def test_removes_a_read_only_copy(self, tmp_path):
        skillm_vetted.make_vetted_copy(make_source(tmp_path), "lib", "a")
        assert skillm_vetted.drop_vetted_copy("lib", "a") is True
        assert not skillm_vetted.vetted_path("lib", "a").exists()
        assert skillm_vetted.drop_vetted_copy("lib", "a") is False

    def test_nothing_to_drop_creates_nothing(self):
        assert skillm_vetted.drop_vetted_copy("lib", "a") is False
        assert not paths.get_paths().vetted.exists()

    def test_other_skills_of_the_clone_stay(self, tmp_path):
        skillm_vetted.make_vetted_copy(make_source(tmp_path), "lib", "a")
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "x"), "lib", "b")
        skillm_vetted.drop_vetted_copy("lib", "a")
        assert vetted_files(skill="b") == {"SKILL.md": "skill", "sub/data.txt": "data"}

    def test_sweeps_stale_work_folders(self, tmp_path):
        skillm_vetted.make_vetted_copy(make_source(tmp_path), "lib", "a")
        stale = paths.get_paths().vetted / ".tmp" / "00000000"
        put(stale / "new" / "x", "x")
        skillm_vetted.drop_vetted_copy("lib", "a")
        assert work_folders() == []

    @NEEDS_LINKS
    def test_a_linked_clone_folder_is_refused_and_nothing_outside_is_removed_item8(
        self, tmp_path, secret
    ):
        keep = secret.parent / "demo"
        put(keep / "SKILL.md", "must survive")
        vetted = paths.get_paths().vetted
        vetted.mkdir(parents=True)
        os.symlink(str(secret.parent), vetted / "lib")
        with pytest.raises(fsutil.CopyError, match="plain folder"):
            skillm_vetted.drop_vetted_copy("lib", "demo")
        assert (keep / "SKILL.md").read_text() == "must survive"

    @NEEDS_LINKS
    def test_a_linked_vetted_folder_is_refused_item8(self, tmp_path, secret):
        keep = secret.parent / "lib" / "demo"
        put(keep / "SKILL.md", "must survive")
        paths.get_paths().skillm.mkdir(parents=True)
        os.symlink(str(secret.parent), paths.get_paths().vetted)
        with pytest.raises(fsutil.CopyError, match="plain folder"):
            skillm_vetted.drop_vetted_copy("lib", "demo")
        assert (keep / "SKILL.md").read_text() == "must survive"

    @NEEDS_LINKS
    def test_a_linked_tmp_folder_is_not_swept_item8(self, tmp_path, secret):
        put(secret.parent / "victim" / "file", "must survive")
        vetted = paths.get_paths().vetted
        (vetted / "lib").mkdir(parents=True)
        os.symlink(str(secret.parent), vetted / ".tmp")
        with pytest.raises(fsutil.CopyError, match="plain folder"):
            skillm_vetted.drop_vetted_copy("lib", "demo")
        assert (secret.parent / "victim" / "file").read_text() == "must survive"

    @NEEDS_LINKS
    @NOT_ROOT
    def test_a_link_planted_in_the_copy_is_not_followed(self, tmp_path, secret):
        copy = skillm_vetted.make_vetted_copy(make_source(tmp_path), "lib", "a")
        outside = secret.parent / "keep"
        outside.mkdir()
        put(outside / "file.txt", "keep")
        outside.chmod(0o500)
        (outside / "file.txt").chmod(0o400)
        copy.path.chmod(0o755)
        os.symlink(str(outside), copy.path / "evil")
        try:
            assert skillm_vetted.drop_vetted_copy("lib", "a") is True
            assert (outside / "file.txt").read_text() == "keep"
            assert stat.S_IMODE(outside.stat().st_mode) == 0o500
            assert stat.S_IMODE((outside / "file.txt").stat().st_mode) == 0o400
        finally:
            outside.chmod(0o700)
            (outside / "file.txt").chmod(0o600)

    @NEEDS_LINKS
    def test_a_link_in_place_of_the_copy_is_unlinked_only(self, tmp_path, secret):
        parent = paths.get_paths().vetted / "lib"
        parent.mkdir(parents=True)
        os.symlink(str(secret.parent), parent / "a")
        assert skillm_vetted.drop_vetted_copy("lib", "a") is True
        assert secret.read_text() == "TOP-SECRET-MARKER"

    @POSIX
    def test_a_folder_swapped_for_a_link_during_the_removal_is_not_followed(
        self, tmp_path, secret, monkeypatch
    ):
        copy = skillm_vetted.make_vetted_copy(make_source(tmp_path), "lib", "a")
        outside = secret.parent / "bystander"
        put(outside / "file.txt", "keep")
        outside.chmod(0o500)
        real = fsutil._Dir.sub
        swapped = []

        def racing(self, name):
            if name == "sub" and not swapped:  # between the stat and the open
                swapped.append(1)
                os.chmod(self.path, 0o755)
                shutil.rmtree(self.path / "sub")
                os.symlink(str(outside), self.path / "sub")
            return real(self, name)

        try:
            with monkeypatch.context() as patched:
                patched.setattr(fsutil._Dir, "sub", racing)
                with pytest.raises(fsutil.CopyError):
                    skillm_vetted.drop_vetted_copy("lib", "a")
        finally:
            outside.chmod(0o700)
        assert (outside / "file.txt").read_text() == "keep"
        assert copy.path.exists()


class TestHashAndCheck:
    def test_depends_on_content_names_kinds_and_executable_bit(self, tmp_path):
        base = make_source(tmp_path / "base", {"a.txt": "1", "d/b.txt": "2"})
        digest = copies.hash_folder(base)
        assert copies.hash_folder(base) == digest

        def variant(name, mutate):
            copy = tmp_path / name
            shutil.copytree(base, copy)
            mutate(copy)
            return copies.hash_folder(copy)

        changed = {
            "edit": variant("v1", lambda p: put(p / "a.txt", "changed")),
            "add": variant("v2", lambda p: put(p / "new.txt", "")),
            "remove": variant("v3", lambda p: (p / "a.txt").unlink()),
            "rename": variant("v4", lambda p: (p / "a.txt").rename(p / "c.txt")),
            "exec": variant("v5", lambda p: (p / "a.txt").chmod(0o755)),
            "empty dir": variant("v6", lambda p: (p / "empty").mkdir()),
            "moved": variant("v7", lambda p: (p / "a.txt").rename(p / "d" / "a.txt")),
        }
        assert len(set(changed.values()) | {digest}) == len(changed) + 1

    def test_framing_separates_names_from_content(self, tmp_path):
        one = make_source(tmp_path / "one", {"ab": "c"})
        two = make_source(tmp_path / "two", {"a": "bc"})
        assert copies.hash_folder(one) != copies.hash_folder(two)

    def test_ignores_timestamps_and_write_permission(self, tmp_path):
        source = make_source(tmp_path)
        digest = copies.hash_folder(source)
        os.utime(source / "SKILL.md", (1, 1))
        (source / "SKILL.md").chmod(0o444)
        assert copies.hash_folder(source) == digest

    @NEEDS_LINKS
    def test_links_count_by_target_text_and_are_not_followed(self, tmp_path, secret):
        source = make_source(tmp_path)
        before = copies.hash_folder(source)
        os.symlink(str(secret), source / "l")
        with_link = copies.hash_folder(source)
        assert with_link != before
        (source / "l").unlink()
        os.symlink(str(secret.parent), source / "l")
        assert copies.hash_folder(source) != with_link

    def test_a_file_is_not_a_folder(self, tmp_path):
        with pytest.raises(fsutil.CopyError):
            copies.hash_folder(put(tmp_path / "f"))

    def test_fingerprint_frames_its_parts(self):
        assert copies.scan_fingerprint("ab", [("c", "d")]) != copies.scan_fingerprint(
            "a", [("bc", "d")]
        )
        assert copies.scan_fingerprint("t", [("a", "bc")]) != copies.scan_fingerprint(
            "t", [("ab", "c")]
        )
        assert copies.scan_fingerprint("t", []) != copies.scan_fingerprint("t", [("", "")])
        one = copies.scan_fingerprint("t", [("a", "1"), ("b", "2")])
        assert one == copies.scan_fingerprint("t", [("b", "2"), ("a", "1")])

    def test_check_reports_ok_changed_and_missing_r32a(self, tmp_path):
        copy = skillm_vetted.make_vetted_copy(make_source(tmp_path), "lib", "a")
        assert skillm_vetted.check_vetted_copy(copy.path, copy.sha256) == "ok"
        assert skillm_vetted.check_vetted_copy(copy.path, "0" * 64) == "changed"
        assert skillm_vetted.check_vetted_copy(tmp_path / "gone", copy.sha256) == "missing"
        make_writable(copy.path)
        put(copy.path / "SKILL.md", "tampered")
        assert skillm_vetted.check_vetted_copy(copy.path, copy.sha256) == "changed"

    @NOT_ROOT
    def test_check_fails_when_a_file_or_folder_became_writable_item11(self, tmp_path):
        copy = skillm_vetted.make_vetted_copy(make_source(tmp_path), "lib", "a")
        assert skillm_vetted.check_vetted_copy(copy.path, copy.sha256) == "ok"
        (copy.path / "SKILL.md").chmod(0o666)  # same bytes, wrong mode
        assert skillm_vetted.check_vetted_copy(copy.path, copy.sha256) == "changed"
        (copy.path / "SKILL.md").chmod(0o444)
        assert skillm_vetted.check_vetted_copy(copy.path, copy.sha256) == "ok"
        (copy.path / "sub").chmod(0o755)
        assert skillm_vetted.check_vetted_copy(copy.path, copy.sha256) == "changed"
        (copy.path / "sub").chmod(0o555)
        copy.path.chmod(0o755)
        assert skillm_vetted.check_vetted_copy(copy.path, copy.sha256) == "changed"
        copy.path.chmod(0o555)
        assert skillm_vetted.check_vetted_copy(copy.path, copy.sha256) == "ok"

    def test_check_sees_added_removed_and_linked_files(self, tmp_path):
        copy = skillm_vetted.make_vetted_copy(make_source(tmp_path), "lib", "a")
        make_writable(copy.path)
        put(copy.path / "extra.txt", "")
        assert skillm_vetted.check_vetted_copy(copy.path, copy.sha256) == "changed"
        (copy.path / "extra.txt").unlink()
        for p in (copy.path / "sub" / "data.txt", copy.path / "SKILL.md"):
            p.chmod(0o444)
        for d in (copy.path, copy.path / "sub"):
            d.chmod(0o555)
        assert skillm_vetted.check_vetted_copy(copy.path, copy.sha256) == "ok"
        if hasattr(os, "symlink"):
            copy.path.chmod(0o755)
            os.symlink("SKILL.md", copy.path / "alias")
            assert skillm_vetted.check_vetted_copy(copy.path, copy.sha256) == "changed"

    def test_check_treats_a_file_in_place_of_the_folder_as_changed(self, tmp_path):
        assert skillm_vetted.check_vetted_copy(put(tmp_path / "f"), "x") == "changed"

    @NEEDS_LINKS
    def test_check_treats_a_link_in_place_of_the_folder_as_changed(self, tmp_path):
        copy = skillm_vetted.make_vetted_copy(make_source(tmp_path), "lib", "a")
        link = tmp_path / "linked"
        os.symlink(str(copy.path), link)
        assert skillm_vetted.check_vetted_copy(link, copy.sha256) == "changed"


class TestWriterLock:
    @POSIX
    def test_vetted_changes_wait_for_the_lock_file_writer_item15(self, tmp_path):
        import fcntl

        sidecar = paths.get_paths().skillm / "lock.json.flock"
        source = make_source(tmp_path)
        done = threading.Event()

        def publish():
            skillm_vetted.make_vetted_copy(source, "lib", "a")
            done.set()

        paths.get_paths().skillm.mkdir(parents=True)
        fd = os.open(sidecar, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)  # another process holds the writer lock
            worker = threading.Thread(target=publish)
            worker.start()
            assert not done.wait(0.5)
            assert not skillm_vetted.vetted_path("lib", "a").exists()
        finally:
            os.close(fd)
        worker.join(10)
        assert done.is_set()
        assert vetted_files() == {"SKILL.md": "skill", "sub/data.txt": "data"}

    def test_publish_and_record_happen_in_one_locked_step_item15(self, tmp_path):
        source = make_source(tmp_path)
        with skillm_lock.locked_lock() as lock:
            copy = skillm_vetted.make_vetted_copy(source, "lib", "a")  # reentrant: no deadlock
            entry = lock.skills.setdefault("lib/a", skillm_lock.LockEntry())
            skillm_lock.record_vetted(entry, copy)
        loaded = skillm_lock.load_lock().skills["lib/a"]
        assert loaded.vetted is not None
        assert loaded.vetted.sha256 == copy.sha256
        assert skillm_vetted.check_vetted_copy(copy.path, loaded.vetted.sha256) == "ok"

    def test_two_threads_publishing_one_skill_leave_one_whole_copy(self, tmp_path):
        errors: list[BaseException] = []

        def publish(i: int) -> None:
            try:
                for n in range(5):
                    src = make_source(tmp_path / f"t{i}-{n}", {"SKILL.md": f"{i}-{n}"})
                    skillm_vetted.make_vetted_copy(src, "lib", "a")
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=publish, args=(i,)) for i in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        assert list(vetted_files()) == ["SKILL.md"]
        assert work_folders() == []
        assert clone_entries() == ["a"]


# --- Round 2 (second-family re-check) ---


class TestListingsUseAFreshDescriptor:
    """Fix 1: on Btrfs a descriptor opened before a write lists the old state."""

    @POSIX
    def test_names_never_lists_through_the_stored_descriptor(self, tmp_path, monkeypatch):
        listed: list[object] = []
        real = os.listdir
        monkeypatch.setattr(os, "listdir", lambda arg: (listed.append(arg), real(arg))[1])
        folder = tmp_path / "f"
        folder.mkdir()
        with fsutil._Dir.open_root(folder) as top:
            put(folder / "late.txt")
            assert top.names() == ["late.txt"]
            assert listed and listed[-1] != top.fd
            assert isinstance(listed[-1], int)

    @POSIX
    def test_a_file_created_after_the_folder_was_opened_is_made_read_only(self, tmp_path):
        folder = tmp_path / "f"
        folder.mkdir()
        with fsutil._Dir.open_root(folder) as top:
            fd = top.create("SKILL.md", 0o600)
            os.close(fd)
            fsutil._make_read_only_dir(top)
        assert stat.S_IMODE((folder / "SKILL.md").stat().st_mode) == 0o444
        folder.chmod(0o755)


@NEEDS_LINKS
class TestLinksNeedingAFolder:
    """Fix 2: a target ending in `/` or `/.` never resolves to a regular file."""

    @pytest.mark.parametrize(
        "target",
        ["note.txt/", "note.txt/.", "./note.txt/./", "note.txt//", "../a/note.txt/"],
    )
    def test_a_file_with_a_folder_demanding_target_stays_a_recorded_link(self, clone, target):
        skill = clone / "skills" / "a"
        put(skill / "note.txt", "plain file")
        os.symlink(target, skill / "lnk")
        commit_all(clone)
        with scanned(skill) as copy:
            assert "lnk" not in files_of(copy.path)
            assert copy.links == [("lnk", target)]
            assert snapshot.scan_forced_incomplete(copy) == "symlink_outside"

    def test_the_same_in_a_plain_folder(self, bare_home):
        folder = bare_home.library / "dl"
        put(folder / "SKILL.md", "x")
        put(folder / "note.txt", "plain file")
        os.symlink("note.txt/.", folder / "lnk")
        os.symlink("note.txt", folder / "ok")
        with scanned(folder) as copy:
            assert files_of(copy.path)["ok"] == "plain file"
            assert copy.links == [("lnk", "note.txt/.")]

    def test_a_folder_demand_through_a_chain_is_kept(self, clone):
        skill = clone / "skills" / "a"
        put(skill / "note.txt", "plain file")
        os.symlink("note.txt", skill / "inner")
        os.symlink("inner/", skill / "outer")
        commit_all(clone)
        with scanned(skill) as copy:
            found = files_of(copy.path)
            assert found["inner"] == "plain file"
            assert "outer" not in found
            assert [p for p, _ in copy.links] == ["outer"]

    def test_the_fingerprint_differs_from_the_resolving_version(self, clone):
        skill = clone / "skills" / "a"
        put(skill / "note.txt", "plain file")
        os.symlink("note.txt", skill / "lnk")
        good = commit_all(clone)
        os.unlink(skill / "lnk")
        os.symlink("note.txt/", skill / "lnk")
        bad = commit_all(clone)
        with scanned(skill, commit=good) as one, scanned(skill, commit=bad) as two:
            assert one.links == [] and two.links != []
            assert one.fingerprint != two.fingerprint

    def test_dot_parts_inside_a_target_still_resolve(self, clone):
        skill = clone / "skills" / "a"
        put(skill / "sub" / "note.txt", "plain file")
        os.symlink("./sub/./note.txt", skill / "lnk")
        os.symlink("sub/../sub/note.txt", skill / "lnk2")
        commit_all(clone)
        with scanned(skill) as copy:
            assert files_of(copy.path)["lnk"] == "plain file"
            assert files_of(copy.path)["lnk2"] == "plain file"
            assert copy.links == []


class TestOneByteBudget:
    """Fix 3: link targets read and files written share one budget, reserved first."""

    @NEEDS_LINKS
    def test_many_small_links_to_one_target_run_out_of_budget(self, clone, monkeypatch):
        skill = clone / "skills" / "a"
        for i in range(20):
            os.symlink("/" + "x" * 29, skill / f"l{i}")  # 30 bytes each, none resolves
        commit_all(clone)
        monkeypatch.setattr(skillm, "COPY_MAX_BYTES", 300)
        with pytest.raises(fsutil.CopyError, match="larger than 300 bytes"):
            scanned(skill)

    @NEEDS_LINKS
    def test_files_and_link_targets_add_up(self, clone, monkeypatch):
        skill = clone / "skills" / "a"
        put(skill / "big.txt", "x" * 60)
        for i in range(4):
            os.symlink("/" + "x" * 19, skill / f"l{i}")  # 80 bytes of targets
        commit_all(clone)
        monkeypatch.setattr(skillm, "COPY_MAX_BYTES", 160)
        with pytest.raises(fsutil.CopyError, match="larger than 160 bytes"):
            scanned(skill)
        monkeypatch.setattr(skillm, "COPY_MAX_BYTES", 400)
        with scanned(skill) as copy:
            assert len(copy.links) == 4

    @NEEDS_LINKS
    def test_a_target_is_reserved_before_it_is_read(self, clone, monkeypatch):
        skill = clone / "skills" / "a"
        os.symlink("/" + "x" * 99, skill / "l")
        commit_all(clone)
        monkeypatch.setattr(skillm, "COPY_MAX_BYTES", 50)
        reads: list[str] = []
        real = snapshot._GitSnapshot._read_target
        monkeypatch.setattr(
            snapshot._GitSnapshot,
            "_read_target",
            lambda self, rel: (reads.append(rel), real(self, rel))[1],
        )
        with pytest.raises(fsutil.CopyError, match="larger than"):
            scanned(skill)
        assert reads == []

    @NEEDS_LINKS
    def test_the_same_link_is_read_and_counted_once(self, clone, monkeypatch):
        skill = clone / "skills" / "a"
        put(skill / "note.txt", "n")
        os.symlink("note.txt", skill / "a")
        for i in range(10):
            os.symlink("a", skill / f"b{i}")  # each hops through `a`
        commit_all(clone)
        monkeypatch.setattr(skillm, "COPY_MAX_BYTES", 60)
        with scanned(skill) as copy:
            assert copy.links == []

    @NEEDS_LINKS
    def test_a_plain_folders_link_targets_count_too(self, bare_home, monkeypatch):
        folder = bare_home.library / "dl"
        put(folder / "SKILL.md", "x")
        for i in range(10):
            os.symlink("/" + "x" * 29, folder / f"l{i}")
        monkeypatch.setattr(skillm, "COPY_MAX_BYTES", 100)
        with pytest.raises(fsutil.CopyError, match="larger than 100 bytes"):
            scanned(folder)

    def test_a_file_that_grows_past_its_reservation_is_counted(self, tmp_path):
        budget = snapshot._Budget()
        fd, name = tempfile.mkstemp(dir=tmp_path)
        try:
            sink = budget.sink(fd, 3)
            sink(b"abc")
            assert budget.size == 0
            sink(b"de")
            assert budget.size == 2
        finally:
            os.close(fd)
            os.unlink(name)


class TestEveryTreeEntryIsCounted:
    """Fix 4: limits hit before the `.git` filter; directory records are read."""

    def test_entries_under_a_git_named_folder_still_count(self, clone, monkeypatch):
        files = {f"f{i}": blob(clone, str(i)) for i in range(12)}
        evil = raw_tree(clone, [("100644", n, sha) for n, sha in sorted(files.items())])
        skill = crafted_clone(
            clone, [("100644", "SKILL.md", blob(clone, "x")), ("40000", ".GIT", evil)]
        )
        monkeypatch.setattr(skillm, "COPY_MAX_ENTRIES", 8)
        with pytest.raises(fsutil.CopyError, match="more than 8 entries"):
            scanned(skill)

    def test_a_long_or_deep_path_under_a_git_folder_still_counts(self, clone, monkeypatch):
        leaf = blob(clone, "x")
        deep = raw_tree(clone, [("100644", "f", leaf)])
        for name in ("d3", "d2", "d1"):
            deep = raw_tree(clone, [("40000", name, deep)])
        skill = crafted_clone(
            clone, [("100644", "SKILL.md", blob(clone, "x")), ("40000", ".git", deep)]
        )
        monkeypatch.setattr(skillm, "COPY_MAX_DEPTH", 3)
        with pytest.raises(fsutil.CopyError, match="too long or too deep"):
            scanned(skill)

    def test_an_empty_folder_beside_a_link_of_one_name_is_refused(self, clone):
        empty = raw_tree(clone, [])
        skill = crafted_clone(
            clone,
            [
                ("100644", "SKILL.md", blob(clone, "x")),
                ("120000", "a", blob(clone, "SKILL.md")),
                ("40000", "a", empty),
            ],
        )
        with pytest.raises(fsutil.CopyError, match="appears twice"):
            scanned(skill)

    def test_an_empty_folder_beside_a_file_of_one_name_is_refused(self, clone):
        empty = raw_tree(clone, [])
        skill = crafted_clone(
            clone,
            [
                ("40000", "a", empty),
                ("100644", "a", blob(clone, "x")),
                ("100644", "SKILL.md", blob(clone, "x")),
            ],
        )
        with pytest.raises(fsutil.CopyError, match="appears twice"):
            scanned(skill)

    def test_ls_tree_is_asked_for_the_folder_records(self, clone, monkeypatch):
        commit_all(clone)
        seen: list[tuple[str, ...]] = []
        real = skillm_git._git_popen
        monkeypatch.setattr(
            skillm,
            "_git_popen",
            lambda root, args, *a, **k: (
                seen.append(tuple(args)),
                real(root, args, *a, **k),
            )[1],
        )
        with scanned(clone / "skills" / "a"):
            pass
        assert any(a[:3] == ("ls-tree", "-r", "-t") for a in seen)

    def test_real_folders_still_copy(self, clone):
        put(clone / "skills" / "a" / "d1" / "d2" / "f.txt", "deep")
        commit_all(clone)
        with scanned(clone / "skills" / "a") as copy:
            assert files_of(copy.path)["d1/d2/f.txt"] == "deep"


class TestNoTwoKeysOnePlace:
    """Fix 6: under the writer lock, a key aliasing another key's folder is refused."""

    def test_a_name_that_differs_only_in_case_is_refused(self, tmp_path):
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "one"), "lib", "Demo")
        before = vetted_files(skill="Demo")
        with pytest.raises(fsutil.CopyError, match="share its folder"):
            skillm_vetted.make_vetted_copy(
                make_source(tmp_path / "two", {"SKILL.md": "other"}), "lib", "demo"
            )
        assert vetted_files(skill="Demo") == before
        assert clone_entries() == ["Demo"]
        assert work_folders() == []

    def test_a_clone_that_differs_only_in_case_is_refused(self, tmp_path):
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "one"), "Lib", "a")
        with pytest.raises(fsutil.CopyError, match="share its folder"):
            skillm_vetted.make_vetted_copy(make_source(tmp_path / "two"), "lib", "a")
        assert sorted(p.name for p in paths.get_paths().vetted.iterdir()) == [
            ".tmp",
            "Lib",
        ]

    def test_replacing_the_same_key_is_fine(self, tmp_path):
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "one"), "lib", "Demo")
        skillm_vetted.make_vetted_copy(
            make_source(tmp_path / "two", {"SKILL.md": "v2"}), "lib", "Demo"
        )
        assert vetted_files(skill="Demo") == {"SKILL.md": "v2"}

    def test_the_same_folder_under_two_names_is_refused(self, tmp_path, monkeypatch):
        skillm_vetted.make_vetted_copy(make_source(tmp_path / "one"), "lib", "alpha")
        vetted = paths.get_paths().vetted / "lib"
        real = fsutil._Dir.stat

        def aliased(self, name):  # as on a filesystem where two names are one folder
            return real(self, "alpha" if name == "beta" else name)

        (vetted / "beta").mkdir()
        with monkeypatch.context() as patched:
            patched.setattr(fsutil._Dir, "stat", aliased)
            with pytest.raises(fsutil.CopyError, match="share its folder"):
                skillm_vetted.make_vetted_copy(make_source(tmp_path / "two"), "lib", "alpha")

    def test_the_lock_refuses_two_keys_that_fold_together(self, bare_home):
        lock = skillm_lock.Lock(
            {"lib/Demo": skillm_lock.LockEntry(), "lib/demo": skillm_lock.LockEntry()}
        )
        with pytest.raises(skillm_lock.LockFileError, match="same vetted folder"):
            skillm_lock.save_lock(lock)
        assert not paths.get_paths().lock_file.exists()

    def test_a_lock_file_with_such_keys_is_refused_on_load(self, bare_home):
        path = paths.get_paths().lock_file
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps({"version": 1, "skills": {"lib/Demo": {}, "lib/demo": {}}}),
            encoding="utf-8",
        )
        with pytest.raises(skillm_lock.LockFileError, match="same vetted folder"):
            skillm_lock.load_lock()

    def test_check_key_free_names_the_other_key(self):
        lock = skillm_lock.Lock({"lib/Demo": skillm_lock.LockEntry()})
        assert skillm_vetted.check_key_free(lock, "lib", "Demo") == "lib/Demo"
        assert skillm_vetted.check_key_free(lock, "lib", "other") == "lib/other"
        with pytest.raises(fsutil.CopyError, match="collides with 'lib/Demo'"):
            skillm_vetted.check_key_free(lock, "LIB", "demo")
