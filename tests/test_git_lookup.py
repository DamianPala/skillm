"""Slice 12a: every `git` call resolves the program with `find_tool` (never a bare
name, so a `git` in the current directory or a relative PATH entry never runs)."""

import os
import sys
from pathlib import Path

import pytest

from seam import skillm
from conftest import HomeEnv


class TestGitIsFoundInAbsolutePathEntriesOnly:
    """Every git call resolves `git` with `find_tool`, never a bare name."""

    @pytest.fixture
    def only_relative_path(self, bare_home: HomeEnv, monkeypatch, tmp_path):
        planted = tmp_path / "cwd"
        planted.mkdir()
        marker = tmp_path / "ran"
        stub = planted / "git"
        # absolute interpreter: with only relative PATH entries a `touch` is not found
        stub.write_text(f"#!{sys.executable}\nopen({str(marker)!r}, 'w').close()\n")
        stub.chmod(0o755)
        monkeypatch.chdir(planted)
        monkeypatch.setenv("PATH", os.pathsep.join([".", "", "relative-bin"]))
        return marker

    def test_git_args_name_the_absolute_path(self, bare_home, monkeypatch):
        stub = bare_home.bin_dir / "git"
        stub.write_text("#!/bin/sh\n")
        stub.chmod(0o755)
        assert skillm._git_args(Path("/x"), "ls-tree")[0] == str(stub)

    def test_git_args_without_git_fail_clearly(self, only_relative_path):
        with pytest.raises(skillm.CopyError, match="git was not found"):
            skillm._git_args(Path("/x"), "ls-tree")
        assert not only_relative_path.exists()

    def test_the_clone_does_not_run_a_git_from_the_current_directory(
        self, only_relative_path, tmp_path
    ):
        ok, error = skillm.fetch_git_clone(
            "https://host.example/o/r.git", tmp_path / "t"
        )
        assert not ok and "git was not found" in error
        assert not only_relative_path.exists()

    def test_the_remote_url_lookup_does_not_run_it_either(
        self, only_relative_path, bare_home
    ):
        (bare_home.library / "lib" / ".git").mkdir(parents=True)  # reach the git call
        skill = skillm.Skill(
            name="x", path=bare_home.library / "lib" / "x", description="d"
        )
        assert skillm._repo_url(skill) is None
        assert not only_relative_path.exists()
