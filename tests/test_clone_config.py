"""Slice 12a: the clone-config allowlist of `update` (R31) and the bare-git rule.

The allowlist is grounded in the config git writes for the clones `skillm` makes:
the first test makes them (shallow, full, fetched, with an upstream branch, other
object and ref formats) and lists their keys. Upstreams are local bare repositories;
no test reaches the network.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from conftest import HomeEnv, _git, write_skill
from seam import skillm
from skillm import app as app_api
from skillm.backend import git as git_api
from skillm.backend import update as update_api
from test_cli_standard import last_stderr_object

NEEDS_GIT = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

# The keys observed in the clones below, git 2.55.0; the test fails when one is added.
OBSERVED_KEYS = {
    "core.repositoryformatversion",
    "core.filemode",
    "core.bare",
    "core.logallrefupdates",
    "extensions.objectformat",
    "extensions.refstorage",
    "remote.origin.url",
    "remote.origin.fetch",
    "branch.main.remote",
    "branch.main.merge",
}


def config_keys(repo: Path) -> set[str]:
    out = subprocess.run(
        ["git", "-C", str(repo), "config", "--local", "--list", "-z", "--no-includes"],
        capture_output=True,
        check=True,
    ).stdout
    return {r.split(b"\n", 1)[0].decode() for r in out.split(b"\0") if r}


def git_clone(*args: str) -> None:
    subprocess.run(
        ["git", "-c", "protocol.file.allow=always", "clone", "-q", *args],
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
    )


@pytest.fixture
def upstream(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    write_skill(work / "one", "one", "d")
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "first")
    bare = tmp_path / "upstream.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True)
    return bare


@NEEDS_GIT
class TestTheAllowlistIsGrounded:
    def test_the_keys_of_the_real_clones_are_allowed(self, upstream, tmp_path):
        url = f"file://{upstream}"
        shallow, full = tmp_path / "shallow", tmp_path / "full"
        # `add` clones with these options (`fetch_git_clone`, the file transport aside)
        git_clone("--depth", "1", "--no-local", "--no-recurse-submodules", url, str(shallow))
        git_clone("--no-local", "--no-recurse-submodules", url, str(full))
        _git(shallow, "fetch", "-q", "--depth=1", "--no-tags")  # what `update` runs
        _git(full, "branch", "--set-upstream-to=origin/main")
        formats = {}
        for option, name in (
            ("--object-format=sha256", "sha"),
            ("--ref-format=reftable", "ref"),
        ):
            repo = tmp_path / name
            done = subprocess.run(["git", "init", "-q", option, str(repo)], capture_output=True)
            if done.returncode == 0:
                formats[name] = repo
        observed = config_keys(shallow) | config_keys(full)
        for repo in formats.values():
            observed |= config_keys(repo)
        assert observed <= OBSERVED_KEYS, observed - OBSERVED_KEYS
        assert {"remote.origin.url", "remote.origin.fetch"} <= observed
        assert {"branch.main.remote", "branch.main.merge"} <= observed
        for key in observed:
            assert update_api._update_config_allowed(key), key
        for repo in (shallow, full, *formats.values()):
            update_api._check_update_config(repo, git_api._Deadline(30.0))

    @pytest.mark.parametrize(
        "key",
        [
            "core.repositoryformatversion",
            "core.ignorecase",
            "core.precomposeunicode",
            "core.symlinks",
            "remote.origin.url",
            "remote.my.remote.fetch",
            "branch.feature/x.remote",
            "branch.a.b.merge",
        ],
    )
    def test_allowed(self, key):
        assert update_api._update_config_allowed(key)

    @pytest.mark.parametrize(
        "key",
        [
            "include.path",
            "includeif.gitdir:/x/.path",
            "core.alternaterefscommand",
            "core.fsmonitor",
            "core.worktree",
            "core.sshcommand",
            "core.hookspath",
            "core.pager",
            "filter.x.smudge",
            "submodule.x.url",
            "credential.helper",
            "url.x.insteadof",
            "protocol.http.allow",
            "http.proxy",
            "alias.ls-tree",
            "user.name",
            "extensions.partialclone",
            "extensions.worktreeconfig",
            "remote.origin.proxy",
            "remote.origin.uploadpack",
            "remote.origin.promisor",
            "remote.origin.pushurl",
            "remote.origin.url.extra",
            "branch.main.rebase",
            "gc.auto",
        ],
    )
    def test_refused(self, key):
        assert not update_api._update_config_allowed(key)


@NEEDS_GIT
class TestUpdateRefusesEverythingElse:
    @pytest.fixture
    def lib(self, spec_home: HomeEnv, monkeypatch) -> Path:
        monkeypatch.setattr(skillm, "fetch_git_update", lambda clone: pytest.fail("the fetch ran"))
        return spec_home.library / "lib"

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("include.path", "../elsewhere"),
            ("includeIf.gitdir:/x/.path", "../elsewhere"),
            ("core.alternateRefsCommand", "echo x"),
            ("core.fsmonitor", "/bin/true"),
            ("core.hooksPath", "/tmp/hooks"),
            ("alias.fetch", "!echo x"),
            ("remote.origin.uploadpack", "echo x"),
            ("user.name", "somebody"),
        ],
    )
    def test_a_clone_with_another_key_is_refused_by_name(self, lib, capsys, key, value):
        _git(lib, "config", key, value)
        code = app_api.main(["update", "lib"])
        err = capsys.readouterr().err
        assert code == 1
        assert key.lower() in err.lower()
        assert last_stderr_object(err)["error"]["kind"] != "usage_error"

    def test_a_clone_with_alternates_is_refused(self, lib, capsys):
        alternates = lib / ".git" / "objects" / "info" / "alternates"
        alternates.parent.mkdir(parents=True, exist_ok=True)
        alternates.write_text("/somewhere/else/objects\n")
        code = app_api.main(["update", "lib"])
        err = capsys.readouterr().err
        assert code == 1 and "alternates" in err

    def test_a_plain_clone_reaches_the_fetch(self, spec_home, monkeypatch, capsys):
        reached: list[Path] = []
        monkeypatch.setattr(
            skillm,
            "fetch_git_update",
            lambda c: (reached.append(c), (False, "stop"))[1],
        )
        app_api.main(["update", "lib"])
        capsys.readouterr()
        assert reached == [spec_home.library / "lib"]


@NEEDS_GIT
class TestEveryGitCallDisablesFsmonitor:
    def test_the_command_line_beats_a_fsmonitor_program_in_the_clone(self, spec_home):
        clone = spec_home.library / "lib"
        marker = spec_home.scratch / "fsmonitor-ran"
        hook = spec_home.scratch / "hook.sh"
        hook.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n")
        hook.chmod(0o755)
        _git(clone, "config", "core.fsmonitor", str(hook))
        deadline = git_api._Deadline(30.0)
        git_api._git_out(clone, ("status", "--porcelain"), deadline)
        deadline.cancel()
        assert not marker.exists()

    def test_the_clone_command_sets_it(self, monkeypatch):
        seen: dict[str, list[str]] = {}

        def fake_run(cmd, **kw):
            seen["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(subprocess, "run", fake_run)
        git_api.fetch_git_clone("https://host.example/o/r.git", Path("/x/r"))
        pairs = [seen["cmd"][i + 1] for i, a in enumerate(seen["cmd"]) if a == "-c"]
        assert "core.fsmonitor=false" in pairs


def test_the_error_of_a_refused_clone_is_one_json_object(spec_home, monkeypatch, capsys):
    monkeypatch.setattr(skillm, "fetch_git_update", lambda c: pytest.fail("fetched"))
    _git(spec_home.library / "lib", "config", "filter.x.smudge", "cat")
    app_api.main(["update", "lib", "--json"])
    err = capsys.readouterr().err
    assert "filter.x.smudge" in json.dumps(last_stderr_object(err))
