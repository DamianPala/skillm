"""R34, R35, R10f, R10g, R9a: scanned copies and vetted copies."""

import os
import stat
import subprocess
import tempfile
from pathlib import Path

import pytest

import skillm

NOT_ROOT = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores file modes"
)
NEEDS_LINKS = pytest.mark.skipif(not hasattr(os, "symlink"), reason="no symlinks")


def git(repo: Path, *args: str) -> str:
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


def scanned(skill_dir: Path, **kw) -> skillm.ScannedCopy:
    return skillm.make_scanned_copy(skill_dir, **kw)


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

    def test_keeps_the_executable_bit_and_is_private(self, clone):
        commit_all(clone)
        with scanned(clone / "skills" / "a") as copy:
            assert copy.root.stat().st_mode & 0o777 == 0o700
            assert (copy.path / "run.sh").stat().st_mode & 0o111
            assert not (copy.path / "SKILL.md").stat().st_mode & 0o077
            assert copy.root not in skillm.get_paths().library.parents

    def test_cleanup_removes_the_folder(self, clone):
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

    def test_no_git_folder_reaches_the_copy_r10g(self, clone):
        commit_all(clone)
        with scanned(clone / "skills" / "a") as copy:
            assert not list(copy.root.rglob(".git"))
        with scanned(clone) as whole:
            assert not list(whole.root.rglob(".git"))
            assert "skills/a/SKILL.md" in files_of(whole.path)

    def test_a_git_named_path_in_the_tree_is_dropped_and_named(self, clone):
        # `git add` refuses a `.git` path, so build the tree objects by hand.
        def run(*args: str, text: str = "") -> str:
            return subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=test",
                    "-c",
                    "user.email=t@example.invalid",
                    "-c",
                    "commit.gpgsign=false",
                    "-C",
                    str(clone),
                    *args,
                ],
                input=text,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()

        blob = run(
            "hash-object", "-w", "--stdin", text="url=https://token@example.invalid\n"
        )
        skill_md = run("hash-object", "-w", "--stdin", text="---\nname: a\n---\n")
        evil = run("mktree", text=f"100644 blob {blob}\tconfig\n")
        skill = run(
            "mktree",
            text=f"040000 tree {evil}\t.GIT\n100644 blob {skill_md}\tSKILL.md\n",
        )
        top = run("mktree", text=f"040000 tree {skill}\ta\n")
        root = run("mktree", text=f"040000 tree {top}\tskills\n")
        commit = run("commit-tree", root, "-m", "evil")
        run("update-ref", "HEAD", commit)
        with scanned(clone / "skills" / "a") as copy:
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
        with pytest.raises(skillm.CopyError, match="not a plain folder"):
            scanned(clone / "skills" / "nope")

    def test_clone_without_commit_fails_clearly(self, clone):
        with pytest.raises(skillm.CopyError, match="rev-parse failed"):
            scanned(clone / "skills" / "a")

    def test_folder_outside_the_library_needs_clone_root(self, tmp_path):
        with pytest.raises(skillm.CopyError, match="not inside the library"):
            scanned(tmp_path)


@NEEDS_LINKS
class TestLinksFromGit:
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
            assert not (copy.path / "lib.txt").is_symlink()
            assert not (copy.path / "chain.txt").is_symlink()
            # a link to a folder stays a link (R34)
            assert found["shared-dir"] == "-> ../../shared"
            assert copy.links == ["shared-dir"]

    def test_link_through_a_linked_folder_resolves_inside_the_clone(self, clone):
        skill = clone / "skills" / "a"
        os.symlink("../../shared", skill / "dirlink")
        os.symlink("dirlink/lib.txt", skill / "via.txt")
        commit_all(clone)
        with scanned(skill) as copy:
            assert files_of(copy.path)["via.txt"] == "shared text\n"

    def test_link_target_is_read_from_the_commit_not_the_working_tree(self, clone):
        skill = clone / "skills" / "a"
        os.symlink("../../shared/lib.txt", skill / "lib.txt")
        commit_all(clone)
        put(clone / "shared" / "lib.txt", "CHANGED AFTER COMMIT")
        with scanned(skill) as copy:
            assert files_of(copy.path)["lib.txt"] == "shared text\n"

    def test_links_that_leave_the_clone_stay_links_and_are_never_read(
        self, clone, secret
    ):
        skill = clone / "skills" / "a"
        os.symlink(str(secret), skill / "abs.txt")
        os.symlink("../../../../../../" + str(secret).lstrip("/"), skill / "up.txt")
        os.symlink("../../..", skill / "root-up")
        os.symlink("../../../" + secret.parent.name, skill / "outside-dir")
        commit_all(clone)
        with scanned(skill) as copy:
            found = files_of(copy.path)
            assert sorted(copy.links) == ["abs.txt", "outside-dir", "root-up", "up.txt"]
            assert found["abs.txt"] == f"-> {secret}"
            assert "TOP-SECRET-MARKER" not in "".join(found.values())
            for name in copy.links:
                assert (copy.path / name).is_symlink()

    def test_dangling_looping_and_git_links_stay_links(self, clone):
        skill = clone / "skills" / "a"
        os.symlink("missing.txt", skill / "dangling")
        os.symlink("loop-b", skill / "loop-a")
        os.symlink("loop-a", skill / "loop-b")
        os.symlink("..", skill / "dots")
        os.symlink("../../.git/config", skill / "gitconf")
        os.symlink("SKILL.md/../SKILL.md", skill / "through-file")
        commit_all(clone)
        git(clone, "config", "user.email", "x@example.invalid")
        with scanned(skill) as copy:
            assert sorted(copy.links) == [
                "dangling", "dots", "gitconf", "loop-a", "loop-b", "through-file",
            ]  # fmt: skip
            assert "[core]" not in "".join(files_of(copy.path).values())

    def test_link_to_a_git_named_file_inside_the_tree_stays_a_link(self, clone):
        skill = clone / "skills" / "a"
        put(
            clone / "shared" / ".git" / "config", "[remote]"
        )  # untracked: not in the commit
        os.symlink("../../shared/lib.txt", skill / "ok.txt")
        commit_all(clone)
        with scanned(skill) as copy:
            assert files_of(copy.path)["ok.txt"] == "shared text\n"

    def test_a_link_that_leaves_the_clone_and_comes_back_stays_a_link(self, clone):
        skill = clone / "skills" / "a"
        # `lib` is the clone's own folder name: the path is real, but it leaves the clone.
        put(clone / "lib" / "skills" / "a" / "SKILL.md", "inside the clone")
        os.symlink("../../../lib/skills/a/SKILL.md", skill / "back.md")
        commit_all(clone)
        with scanned(skill) as copy:
            assert copy.links == ["back.md"]
            assert files_of(copy.path)["back.md"] == "-> ../../../lib/skills/a/SKILL.md"

    def test_a_link_never_writes_through_another_link(self, clone, secret):
        skill = clone / "skills" / "a"
        os.symlink(str(secret.parent), skill / "sub")
        os.symlink("../../shared/lib.txt", skill / "other.txt")
        commit_all(clone)
        before = secret.read_text()
        with scanned(skill):
            pass
        assert secret.read_text() == before


class TestScannedCopyFromPlainFolder:
    """A downloaded skill has no git folder; its current files are copied (R34)."""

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
            assert not (copy.path / "inside.txt").is_symlink()
            assert sorted(copy.links) == ["abs.txt", "up.txt"]
            assert "TOP-SECRET-MARKER" not in "".join(found.values())

    @NEEDS_LINKS
    def test_a_link_into_a_nested_git_folder_stays_a_link_r10g(self, downloaded):
        put(downloaded / "vendor" / ".git" / "config", "token=SECRET")
        os.symlink("vendor/.git/config", downloaded / "cfg")
        with scanned(downloaded) as copy:
            assert copy.links == ["cfg"]
            assert "SECRET" not in "".join(files_of(copy.path).values())

    @NEEDS_LINKS
    def test_a_skill_folder_that_is_a_link_is_refused(self, bare_home, secret):
        clone_root = bare_home.library / "dl"
        clone_root.mkdir(parents=True)
        os.symlink(str(secret.parent), clone_root / "skill")
        with pytest.raises(skillm.CopyError, match="not a plain folder"):
            scanned(clone_root / "skill")

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no fifo")
    def test_a_fifo_is_left_out_without_blocking(self, downloaded):
        os.mkfifo(downloaded / "pipe")
        with scanned(downloaded) as copy:
            assert "pipe" not in files_of(copy.path)
            assert copy.skipped == ["pipe: not a regular file or link, left out"]


class TestScannedCopyLimits:
    def test_file_ceiling_fails_and_leaves_no_temp_folder(
        self, clone, monkeypatch, tmp_path
    ):
        for i in range(5):
            put(clone / "skills" / "a" / f"f{i}.txt")
        commit_all(clone)
        scratch = tmp_path / "tmpdir"
        scratch.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(scratch))
        monkeypatch.setattr(skillm, "COPY_MAX_FILES", 3)
        with pytest.raises(skillm.CopyError, match="more than 3 files"):
            scanned(clone / "skills" / "a")
        assert list(scratch.iterdir()) == []

    def test_size_ceiling_fails(self, clone, monkeypatch):
        put(clone / "skills" / "a" / "big.txt", "x" * 100)
        commit_all(clone)
        monkeypatch.setattr(skillm, "COPY_MAX_BYTES", 50)
        with pytest.raises(skillm.CopyError, match="larger than"):
            scanned(clone / "skills" / "a")

    def test_relpath_check_refuses_dot_dot_and_empty_parts(self):
        for bad in ("../x", "a//b", "a/./b", "a/\0b", ""):
            with pytest.raises(skillm.CopyError):
                skillm._check_relpath(bad)
        skillm._check_relpath("a/b.txt")


# --- Vetted copies ---


def make_source(base: Path, files: dict[str, str] | None = None) -> Path:
    source = base / "src"
    for rel, text in (files or {"SKILL.md": "skill", "sub/data.txt": "data"}).items():
        put(source / rel, text)
    return source


def vetted_files(clone="lib", skill="a"):
    return files_of(skillm.vetted_path(clone, skill))


def leftovers(clone="lib"):
    parent = skillm.get_paths().vetted / clone
    return sorted(p.name for p in parent.iterdir() if p.name.startswith("."))


class TestVettedCopy:
    def test_makes_a_read_only_copy_in_the_vetted_folder(self, tmp_path):
        source = make_source(tmp_path)
        put(source / "run.sh", "echo", executable=True)
        copy = skillm.make_vetted_copy(source, "lib", "a")
        assert copy.path == skillm.get_paths().vetted / "lib" / "a"
        assert vetted_files() == {
            "SKILL.md": "skill",
            "sub/data.txt": "data",
            "run.sh": "echo",
        }
        assert copy.sha256 == skillm.hash_folder(copy.path)
        assert copy.left_out == []
        assert leftovers() == []

    @NOT_ROOT
    def test_files_and_folders_are_read_only(self, tmp_path):
        source = make_source(tmp_path)
        put(source / "run.sh", "echo", executable=True)
        copy = skillm.make_vetted_copy(source, "lib", "a")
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
            (copy.path / "new.txt").write_text("tamper")
        with pytest.raises(PermissionError):
            (copy.path / "sub" / "new.txt").write_text("tamper")

    @NEEDS_LINKS
    def test_links_are_left_out_and_named_r10f(self, tmp_path, secret):
        source = make_source(tmp_path)
        os.symlink(str(secret), source / "abs.txt")
        os.symlink("SKILL.md", source / "sub" / "alias.md")
        copy = skillm.make_vetted_copy(source, "lib", "a")
        assert copy.left_out == ["abs.txt", "sub/alias.md"]
        assert vetted_files() == {"SKILL.md": "skill", "sub/data.txt": "data"}
        assert not [p for p in copy.path.rglob("*") if p.is_symlink()]

    def test_a_git_folder_in_the_source_is_refused(self, tmp_path):
        source = make_source(tmp_path)
        put(source / ".git" / "config", "x")
        with pytest.raises(skillm.CopyError, match="git folder"):
            skillm.make_vetted_copy(source, "lib", "a")
        assert not skillm.vetted_path("lib", "a").exists()
        assert leftovers() == []

    def test_replaces_an_earlier_copy_whole(self, tmp_path):
        first = skillm.make_vetted_copy(make_source(tmp_path, {"SKILL.md": "v1", "old.txt": "o"}),
                                        "lib", "a")  # fmt: skip
        newer = tmp_path / "newer"
        put(newer / "SKILL.md", "v2")
        second = skillm.make_vetted_copy(newer, "lib", "a")
        assert vetted_files() == {"SKILL.md": "v2"}
        assert first.sha256 != second.sha256
        assert leftovers() == []

    def test_a_failure_while_copying_keeps_the_old_copy_and_no_temp(self, tmp_path):
        skillm.make_vetted_copy(make_source(tmp_path / "one"), "lib", "a")
        before = vetted_files()
        bad = make_source(tmp_path / "two", {"SKILL.md": "v2", "z-unreadable.txt": "z"})
        unreadable = bad / "z-unreadable.txt"
        unreadable.chmod(0)
        try:
            if os.access(unreadable, os.R_OK):
                pytest.skip("cannot make a file unreadable here")
            with pytest.raises(skillm.CopyError):
                skillm.make_vetted_copy(bad, "lib", "a")
        finally:
            unreadable.chmod(0o600)
        assert vetted_files() == before
        assert leftovers() == []

    def test_a_failed_rename_restores_the_old_copy(self, tmp_path, monkeypatch):
        skillm.make_vetted_copy(make_source(tmp_path / "one"), "lib", "a")
        before = vetted_files()
        real_rename = os.rename

        def failing(src, dst, *a, **kw):
            if ".new-" in str(src):
                raise OSError("simulated rename failure")
            return real_rename(src, dst, *a, **kw)

        newer = make_source(tmp_path / "two", {"SKILL.md": "v2"})
        with monkeypatch.context() as patch:
            patch.setattr(skillm.os, "rename", failing)
            with pytest.raises(skillm.CopyError, match="simulated"):
                skillm.make_vetted_copy(newer, "lib", "a")
        assert vetted_files() == before
        assert leftovers() == []

    def test_stale_temp_folders_of_an_interrupted_run_are_cleaned(self, tmp_path):
        skillm.make_vetted_copy(make_source(tmp_path / "one"), "lib", "a")
        parent = skillm.get_paths().vetted / "lib"
        (parent / ".a.new-deadbeef").mkdir()
        put(parent / ".a.old-cafebabe" / "SKILL.md", "stale")
        (parent / ".b.new-deadbeef").mkdir()  # another skill's: untouched
        skillm.make_vetted_copy(make_source(tmp_path / "two"), "lib", "a")
        assert leftovers() == [".b.new-deadbeef"]

    @pytest.mark.parametrize("bad", ["", ".", "..", "a/b", "a\\b", "x\0y", ".git"])
    def test_names_must_be_one_plain_folder_name(self, tmp_path, bad):
        source = make_source(tmp_path)
        with pytest.raises(skillm.CopyError, match="invalid"):
            skillm.make_vetted_copy(source, bad, "a")
        with pytest.raises(skillm.CopyError, match="invalid"):
            skillm.make_vetted_copy(source, "lib", bad)
        with pytest.raises(skillm.CopyError, match="invalid"):
            skillm.drop_vetted_copy("lib", bad)
        assert not skillm.get_paths().vetted.exists()

    @NEEDS_LINKS
    def test_a_linked_clone_folder_is_refused(self, tmp_path, secret):
        vetted = skillm.get_paths().vetted
        vetted.mkdir(parents=True)
        os.symlink(str(secret.parent), vetted / "lib")
        with pytest.raises(skillm.CopyError, match="plain folder"):
            skillm.make_vetted_copy(make_source(tmp_path), "lib", "a")
        assert sorted(p.name for p in secret.parent.iterdir()) == ["secret.txt"]

    def test_install_folders_see_the_replacement_through_a_link(self, tmp_path):
        skillm.make_vetted_copy(make_source(tmp_path / "one"), "lib", "a")
        link = tmp_path / "install-link"
        os.symlink(skillm.vetted_path("lib", "a"), link)
        skillm.make_vetted_copy(
            make_source(tmp_path / "two", {"SKILL.md": "v2"}), "lib", "a"
        )
        assert (link / "SKILL.md").read_text() == "v2"


class TestDropVettedCopy:
    def test_removes_a_read_only_copy(self, tmp_path):
        skillm.make_vetted_copy(make_source(tmp_path), "lib", "a")
        assert skillm.drop_vetted_copy("lib", "a") is True
        assert not skillm.vetted_path("lib", "a").exists()
        assert skillm.drop_vetted_copy("lib", "a") is False

    def test_nothing_to_drop_creates_nothing(self):
        assert skillm.drop_vetted_copy("lib", "a") is False
        assert not skillm.get_paths().vetted.exists()

    def test_other_skills_of_the_clone_stay(self, tmp_path):
        skillm.make_vetted_copy(make_source(tmp_path), "lib", "a")
        skillm.make_vetted_copy(make_source(tmp_path / "x"), "lib", "b")
        skillm.drop_vetted_copy("lib", "a")
        assert vetted_files(skill="b") == {"SKILL.md": "skill", "sub/data.txt": "data"}

    def test_sweeps_stale_temp_folders(self, tmp_path):
        skillm.make_vetted_copy(make_source(tmp_path), "lib", "a")
        (skillm.get_paths().vetted / "lib" / ".a.new-00000000").mkdir()
        skillm.drop_vetted_copy("lib", "a")
        assert leftovers() == []

    @NEEDS_LINKS
    @NOT_ROOT
    def test_a_link_planted_in_the_copy_is_not_followed(self, tmp_path, secret):
        copy = skillm.make_vetted_copy(make_source(tmp_path), "lib", "a")
        outside = secret.parent / "keep"
        outside.mkdir()
        put(outside / "file.txt", "keep")
        outside.chmod(0o500)
        (outside / "file.txt").chmod(0o400)
        copy.path.chmod(0o755)
        os.symlink(str(outside), copy.path / "evil")
        try:
            assert skillm.drop_vetted_copy("lib", "a") is True
            assert (outside / "file.txt").read_text() == "keep"
            assert stat.S_IMODE(outside.stat().st_mode) == 0o500
            assert stat.S_IMODE((outside / "file.txt").stat().st_mode) == 0o400
        finally:
            outside.chmod(0o700)
            (outside / "file.txt").chmod(0o600)

    @NEEDS_LINKS
    def test_a_link_in_place_of_the_copy_is_unlinked_only(self, tmp_path, secret):
        parent = skillm.get_paths().vetted / "lib"
        parent.mkdir(parents=True)
        os.symlink(str(secret.parent), parent / "a")
        assert skillm.drop_vetted_copy("lib", "a") is True
        assert secret.read_text() == "TOP-SECRET-MARKER"

    @NEEDS_LINKS
    def test_a_linked_clone_folder_is_refused_and_nothing_outside_goes(self, secret):
        victim = secret.parent / "a"
        put(victim / "keep.txt", "keep")
        put(secret.parent / ".a.new-00000000" / "keep.txt", "keep")
        vetted = skillm.get_paths().vetted
        vetted.mkdir(parents=True)
        os.symlink(str(secret.parent), vetted / "lib")
        with pytest.raises(skillm.CopyError, match="plain folder"):
            skillm.drop_vetted_copy("lib", "a")
        assert (victim / "keep.txt").read_text() == "keep"
        assert (secret.parent / ".a.new-00000000" / "keep.txt").exists()


class TestHashAndCheck:
    def test_depends_on_content_names_kinds_and_executable_bit(self, tmp_path):
        base = make_source(tmp_path / "base", {"a.txt": "1", "d/b.txt": "2"})
        digest = skillm.hash_folder(base)
        assert skillm.hash_folder(base) == digest

        def variant(name, mutate):
            copy = tmp_path / name
            import shutil

            shutil.copytree(base, copy)
            mutate(copy)
            return skillm.hash_folder(copy)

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
        assert skillm.hash_folder(one) != skillm.hash_folder(two)

    def test_ignores_timestamps_and_write_permission(self, tmp_path):
        source = make_source(tmp_path)
        digest = skillm.hash_folder(source)
        os.utime(source / "SKILL.md", (1, 1))
        (source / "SKILL.md").chmod(0o444)
        assert skillm.hash_folder(source) == digest

    @NEEDS_LINKS
    def test_links_count_by_target_text_and_are_not_followed(self, tmp_path, secret):
        source = make_source(tmp_path)
        before = skillm.hash_folder(source)
        os.symlink(str(secret), source / "l")
        with_link = skillm.hash_folder(source)
        assert with_link != before
        (source / "l").unlink()
        os.symlink(str(secret.parent), source / "l")
        assert skillm.hash_folder(source) != with_link

    def test_a_file_is_not_a_folder(self, tmp_path):
        with pytest.raises(skillm.CopyError):
            skillm.hash_folder(put(tmp_path / "f"))

    def test_check_reports_ok_changed_and_missing_r32a(self, tmp_path):
        copy = skillm.make_vetted_copy(make_source(tmp_path), "lib", "a")
        assert skillm.check_vetted_copy(copy.path, copy.sha256) == "ok"
        assert skillm.check_vetted_copy(copy.path, "0" * 64) == "changed"
        assert skillm.check_vetted_copy(tmp_path / "gone", copy.sha256) == "missing"
        skillm._make_writable(copy.path)
        put(copy.path / "SKILL.md", "tampered")
        assert skillm.check_vetted_copy(copy.path, copy.sha256) == "changed"

    def test_check_sees_added_removed_and_linked_files(self, tmp_path):
        copy = skillm.make_vetted_copy(make_source(tmp_path), "lib", "a")
        skillm._make_writable(copy.path)
        put(copy.path / "extra.txt", "")
        assert skillm.check_vetted_copy(copy.path, copy.sha256) == "changed"
        (copy.path / "extra.txt").unlink()
        assert skillm.check_vetted_copy(copy.path, copy.sha256) == "ok"
        if hasattr(os, "symlink"):
            os.symlink("SKILL.md", copy.path / "alias")
            assert skillm.check_vetted_copy(copy.path, copy.sha256) == "changed"

    def test_check_treats_a_file_in_place_of_the_folder_as_changed(self, tmp_path):
        assert skillm.check_vetted_copy(put(tmp_path / "f"), "x") == "changed"
