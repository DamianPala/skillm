"""Slice 3 security fixes: migration paths, remove checks, downloads, git, names."""

import argparse
import json
import logging
import os
import shutil
import socket
import stat
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from seam import skillm
from conftest import HomeEnv, write_skill


@pytest.fixture(autouse=True)
def _cwd_in_home(bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(bare_home.home)


def _link(link: Path, target: Path | str) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target, target_is_directory=True)


def _remove(name: str) -> int:
    return skillm.cmd_remove(argparse.Namespace(name=name))


def _readonly_vetted(env: HomeEnv, clone: str, skill: str) -> Path:
    folder = write_skill(env.skillm_dir / "vetted" / clone / skill, skill, "vetted")
    for path in (folder / "SKILL.md", folder, folder.parent):
        path.chmod(path.stat().st_mode & ~0o222)
    return folder


def _old_library(env: HomeEnv) -> Path:
    old = env.home / ".agents" / "_library"
    write_skill(old / "lib" / "delta", "delta", "old")
    return old


# --- F1: migration refuses to write through links ---


class TestMigrationLinks:
    def test_old_library_that_is_a_link_is_refused(
        self, bare_home: HomeEnv, caplog: pytest.LogCaptureFixture
    ):
        victim = bare_home.home / "victim"
        victim.mkdir()
        (bare_home.home / ".agents").mkdir()
        (bare_home.home / ".agents" / "_library").symlink_to(victim)
        with caplog.at_level(logging.ERROR):
            assert skillm.migrate_old_layout() == 1
        assert (bare_home.home / ".agents" / "_library").is_symlink()
        assert not bare_home.skillm_dir.exists()
        assert "_library is a link" in caplog.text

    def test_linked_install_folder_is_not_repointed_through(
        self, bare_home: HomeEnv, caplog: pytest.LogCaptureFixture
    ):
        old = _old_library(bare_home)
        victim = bare_home.home / "victim"
        _link(victim / "delta", old / "lib" / "delta")
        (bare_home.home / ".claude").mkdir()
        (bare_home.home / ".claude" / "skills").symlink_to(victim)
        with caplog.at_level(logging.ERROR):
            assert skillm.migrate_old_layout() == 1
        assert os.readlink(victim / "delta") == str(old / "lib" / "delta")
        assert (old / "lib" / "delta").is_dir()
        assert "skills is a link" in caplog.text

    def test_linked_skillm_folder_is_refused(self, bare_home: HomeEnv):
        _old_library(bare_home)
        victim = bare_home.home / "victim"
        victim.mkdir()
        bare_home.skillm_dir.symlink_to(victim)
        assert skillm.migrate_old_layout() == 1
        assert list(victim.iterdir()) == []

    def test_a_link_above_the_skillm_folder_is_refused(self, bare_home: HomeEnv):
        real = bare_home.home / "real-agents"
        write_skill(real / "_library" / "lib" / "delta", "delta", "old")
        (bare_home.home / ".agents").symlink_to(real)
        assert skillm.migrate_old_layout() == 1
        assert (real / "_library").is_dir()

    def test_linked_install_folder_without_work_is_left_alone(self, bare_home: HomeEnv):
        """A dotfiles setup with a linked skills folder keeps working."""
        dotfiles = bare_home.home / "dotfiles-skills"
        dotfiles.mkdir()
        (bare_home.home / ".claude").mkdir()
        (bare_home.home / ".claude" / "skills").symlink_to(dotfiles)
        assert skillm.migrate_old_layout() == 0


# --- F2: an interrupted migration is finished ---


class TestMigrationPartial:
    def test_failed_second_rename_still_repoints_and_the_next_run_finishes(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        old = _old_library(bare_home)
        old_shelf = bare_home.home / ".agents" / "shelf"
        old_shelf.mkdir()
        _link(bare_home.home / ".agents" / "skills" / "delta", old / "lib" / "delta")
        real_rename = Path.rename

        def flaky(self: Path, target: Path | str) -> Path:
            if self == old_shelf:
                raise OSError("simulated failure")
            return real_rename(self, target)

        monkeypatch.setattr(Path, "rename", flaky)
        assert skillm.migrate_old_layout() == 1
        link = bare_home.home / ".agents" / "skills" / "delta"
        assert os.readlink(link) == str(bare_home.library / "lib" / "delta")
        assert old_shelf.is_dir()
        monkeypatch.setattr(Path, "rename", real_rename)
        assert skillm.migrate_old_layout() == 0
        assert (bare_home.skillm_dir / "shelf").is_dir()
        assert not old_shelf.exists()

    def test_a_conflict_rewrites_no_link_at_all(self, bare_home: HomeEnv):
        write_skill(bare_home.library / "lib" / "delta", "delta", "moved already")
        old_lib_path = bare_home.home / ".agents" / "_library" / "lib" / "delta"
        link = bare_home.home / ".agents" / "skills" / "delta"
        _link(link, old_lib_path)
        (bare_home.home / ".agents" / "shelf").mkdir()
        (bare_home.skillm_dir / "shelf").mkdir()
        assert skillm.migrate_old_layout() == 1
        assert os.readlink(link) == str(old_lib_path)
        assert (bare_home.home / ".agents" / "shelf").is_dir()


# --- F3, F4: remove looks at links, not at frontmatter names ---


class TestRemoveLinks:
    def test_a_renamed_frontmatter_does_not_hide_an_installed_link(
        self, bare_home: HomeEnv
    ):
        clone = bare_home.library / "evil"
        write_skill(clone / "hello", "hello", "d")
        _link(bare_home.home / ".agents" / "skills" / "hello", clone / "hello")
        write_skill(clone / "hello", "goodbye", "d")  # a later pull renames it
        assert _remove("evil") == 1
        assert (clone / "hello").is_dir()
        assert bare_home.trash_calls() == []

    @pytest.mark.parametrize("name", ["../hello", "hello/../../x", "a\nb", "skills"])
    def test_an_unsafe_frontmatter_name_does_not_hide_it_either(
        self, bare_home: HomeEnv, name: str
    ):
        clone = bare_home.library / "evil"
        write_skill(clone / "hello", "hello", "d")
        _link(bare_home.home / ".claude" / "skills" / "hello", clone / "hello")
        (clone / "hello" / "SKILL.md").write_text(
            f'---\nname: "{name}"\n---\n'.replace('\n"', '"').replace("a\nb", "a\\nb")
        )
        assert _remove("evil") == 1

    def test_a_relative_link_into_the_clone_blocks(self, bare_home: HomeEnv):
        write_skill(bare_home.library / "lib" / "delta", "delta", "d")
        folder = bare_home.home / ".agents" / "skills"
        _link(folder / "d", "../_skillm/library/lib/delta")
        assert _remove("lib") == 1

    def test_a_link_to_another_clone_does_not_block(self, bare_home: HomeEnv):
        write_skill(bare_home.library / "lib" / "delta", "delta", "d")
        write_skill(bare_home.library / "lib2" / "delta", "delta", "d")
        _link(
            bare_home.home / ".agents" / "skills" / "delta",
            bare_home.library / "lib2" / "delta",
        )
        assert _remove("lib") == 0

    def test_a_shelf_link_under_another_name_blocks(self, bare_home: HomeEnv):
        write_skill(bare_home.library / "lib" / "delta", "delta", "d")
        _link(
            bare_home.skillm_dir / "shelf" / "whatever",
            bare_home.library / "lib" / "delta",
        )
        assert _remove("lib") == 1

    def test_a_source_link_target_blocks_through_the_real_folder(
        self, bare_home: HomeEnv, tmp_path: Path
    ):
        repo = tmp_path / "mine"
        write_skill(repo / "sk", "sk", "d")
        _link(bare_home.sources / "mine", repo)
        _link(bare_home.home / ".claude" / "skills" / "other-name", repo / "sk")
        assert _remove("mine") == 1
        assert (bare_home.sources / "mine").is_symlink()

    def test_a_shelf_state_path_for_a_clone_skill_blocks(self, bare_home: HomeEnv):
        write_skill(bare_home.library / "lib" / "delta", "delta", "d")
        state = {"entries": [{"folder": str(bare_home.library / "lib" / "delta")}]}
        (bare_home.skillm_dir / "shelves.json").write_text(json.dumps(state))
        assert _remove("lib") == 1


class TestRemoveProjects:
    def _project_link(self, env: HomeEnv, tmp_path: Path) -> Path:
        project = tmp_path / "proj"
        (project / ".git").mkdir(parents=True)
        folder = project / ".claude" / "skills"
        _link(folder / "delta", env.library / "lib" / "delta")
        return folder

    def test_a_project_folder_from_the_action_log_blocks(
        self, bare_home: HomeEnv, tmp_path: Path
    ):
        write_skill(bare_home.library / "lib" / "delta", "delta", "d")
        folder = self._project_link(bare_home, tmp_path)
        skillm.append_action_log("install", "delta", folder, bare_home.library)
        assert _remove("lib") == 1
        assert (bare_home.library / "lib").is_dir()

    def test_without_a_log_entry_the_other_project_is_unknown(
        self, bare_home: HomeEnv, tmp_path: Path
    ):
        write_skill(bare_home.library / "lib" / "delta", "delta", "d")
        self._project_link(bare_home, tmp_path)
        assert _remove("lib") == 0

    def test_a_missing_logged_folder_is_skipped(
        self, bare_home: HomeEnv, tmp_path: Path
    ):
        write_skill(bare_home.library / "lib" / "delta", "delta", "d")
        skillm.append_action_log("install", "delta", tmp_path / "gone" / "skills", "x")
        (bare_home.skillm_dir / "actions.jsonl").open("a").write("not json\n")
        assert _remove("lib") == 0

    def test_the_current_project_blocks(
        self, bare_home: HomeEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        write_skill(bare_home.library / "lib" / "delta", "delta", "d")
        folder = self._project_link(bare_home, tmp_path)
        monkeypatch.chdir(folder.parent.parent)
        assert _remove("lib") == 1


# --- F5: lock entries ---


class TestRemoveLock:
    def _lock(self, env: HomeEnv) -> Path:
        return env.skillm_dir / "lock.json"

    def _write(self, env: HomeEnv, keys: list[str]) -> None:
        entry = {"repo_url": "https://example.invalid/x.git"}
        data = {"version": 1, "skills": {key: entry for key in keys}}
        self._lock(env).write_text(json.dumps(data))

    def test_only_the_clone_prefix_is_dropped(self, bare_home: HomeEnv):
        clone = bare_home.library / "lib"
        write_skill(clone / "skills", "skills", "named like the lock member")
        write_skill(clone / "beta", "beta", "d")
        self._write(
            bare_home, ["lib/skills", "lib/beta", "lib2/beta", "libb/skills", "beta/x"]
        )
        assert _remove("lib") == 0
        left = json.loads(self._lock(bare_home).read_text())
        assert sorted(left["skills"]) == ["beta/x", "lib2/beta", "libb/skills"]
        assert left["version"] == 1

    def test_the_lock_is_written_atomically_with_mode_0600(self, bare_home: HomeEnv):
        write_skill(bare_home.library / "lib" / "delta", "delta", "d")
        self._write(bare_home, ["lib/delta"])
        self._lock(bare_home).chmod(0o644)
        assert _remove("lib") == 0
        assert stat.S_IMODE(self._lock(bare_home).stat().st_mode) == 0o600
        assert not list(bare_home.skillm_dir.glob("*.tmp"))

    def test_a_corrupt_lock_refuses_and_changes_nothing(self, bare_home: HomeEnv):
        write_skill(bare_home.library / "lib" / "delta", "delta", "d")
        self._lock(bare_home).write_text("{broken")
        assert _remove("lib") == 1
        assert (bare_home.library / "lib").is_dir()
        assert self._lock(bare_home).read_text() == "{broken"

    def test_a_lock_in_the_old_free_form_refuses(self, bare_home: HomeEnv):
        write_skill(bare_home.library / "lib" / "delta", "delta", "d")
        self._lock(bare_home).write_text(json.dumps({"skills": {"lib/delta": {}}}))
        assert _remove("lib") == 1
        assert (bare_home.library / "lib").is_dir()

    def test_a_source_link_is_removed_whatever_the_lock_holds(
        self, bare_home: HomeEnv, tmp_path: Path
    ):
        own = tmp_path / "own"
        write_skill(own / "delta", "delta", "d")
        _link(bare_home.sources / "own", own)
        bare_home.skillm_dir.mkdir(parents=True, exist_ok=True)
        self._lock(bare_home).write_text("{broken")
        assert _remove("own") == 0
        assert self._lock(bare_home).read_text() == "{broken"


# --- F6: make_writable never touches anything outside the vetted tree ---


class TestMakeWritable:
    def test_a_linked_vetted_folder_is_refused(self, bare_home: HomeEnv):
        write_skill(bare_home.library / "lib" / "delta", "delta", "d")
        victim = bare_home.home / "Documents"
        victim.mkdir()
        (victim / "f.txt").write_text("x")
        (victim / "f.txt").chmod(0o444)
        victim.chmod(0o555)
        (bare_home.skillm_dir / "vetted").mkdir(parents=True)
        (bare_home.skillm_dir / "vetted" / "lib").symlink_to(victim)
        try:
            assert _remove("lib") == 1
            assert stat.S_IMODE(victim.stat().st_mode) == 0o555
            assert stat.S_IMODE((victim / "f.txt").stat().st_mode) == 0o444
        finally:
            victim.chmod(0o755)
        assert (bare_home.library / "lib").is_dir()

    def test_a_linked_ancestor_is_refused(self, bare_home: HomeEnv):
        real = bare_home.home / "real-vetted"
        write_skill(real / "lib" / "delta", "delta", "d")
        bare_home.skillm_dir.mkdir(parents=True)
        (bare_home.skillm_dir / "vetted").symlink_to(real)
        assert skillm.make_writable(bare_home.skillm_dir / "vetted" / "lib") is False

    def test_a_link_to_an_outside_file_keeps_its_mode(self, bare_home: HomeEnv):
        outside = bare_home.home / "outside.txt"
        outside.write_text("x")
        outside.chmod(0o444)
        folder = _readonly_vetted(bare_home, "lib", "delta")
        folder.parent.chmod(0o755)
        folder.chmod(0o755)
        (folder / "evil").symlink_to(outside)
        folder.chmod(0o555)
        folder.parent.chmod(0o555)
        assert skillm.make_writable(bare_home.skillm_dir / "vetted" / "lib") is True
        assert stat.S_IMODE(outside.stat().st_mode) == 0o444
        assert os.access(folder / "SKILL.md", os.W_OK)

    def test_it_restores_the_write_bit_on_the_tree(self, bare_home: HomeEnv):
        folder = _readonly_vetted(bare_home, "lib", "delta")
        assert not os.access(folder, os.W_OK)
        assert skillm.make_writable(folder.parent) is True
        assert os.access(folder, os.W_OK)
        assert os.access(folder / "SKILL.md", os.W_OK)


# --- F7: downloads ---


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/redirect.md":
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/x.md")
            self.end_headers()
            return
        body = b"---\nname: served\ndescription: d\n---\n"
        self.send_response(200 if self.path == "/ok.md" else 404)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def http_server():
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    thread.join()


def _resolving_to(monkeypatch: pytest.MonkeyPatch, *addresses: str) -> None:
    def fake(host: str, port: int, **kw: object) -> list[tuple]:
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in addresses
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake)


class TestDownloadHost:
    @pytest.mark.parametrize(
        "address",
        ["127.0.0.1", "10.1.2.3", "192.168.0.9", "169.254.169.254", "0.0.0.0"]
        + ["100.64.0.1", "224.0.0.1", "::1", "fe80::1", "fd00::1", "::ffff:127.0.0.1"],
    )
    def test_non_public_addresses_are_refused(
        self, monkeypatch: pytest.MonkeyPatch, address: str
    ):
        _resolving_to(monkeypatch, address)
        addresses, problem = skillm.check_download_host("https://example.com/a.md")
        assert addresses == []
        assert "not a public address" in problem

    def test_one_private_result_among_public_ones_refuses(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        _resolving_to(monkeypatch, "93.184.216.34", "10.0.0.1")
        assert skillm.check_download_host("https://example.com/a.md")[0] == []

    def test_public_addresses_pass(self, monkeypatch: pytest.MonkeyPatch):
        _resolving_to(monkeypatch, "93.184.216.34", "93.184.216.34")
        assert skillm.check_download_host("https://example.com/a.md") == (
            ["93.184.216.34"],
            "",
        )

    def test_unresolvable_host_is_refused(self, monkeypatch: pytest.MonkeyPatch):
        def boom(*a: object, **k: object) -> list:
            raise socket.gaierror("no such host")

        monkeypatch.setattr(socket, "getaddrinfo", boom)
        assert (
            "cannot resolve" in skillm.check_download_host("http://x.invalid/a.md")[1]
        )

    def test_add_url_refuses_a_loopback_host_before_curl(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        _resolving_to(monkeypatch, "127.0.0.1")
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("curl ran"))
        assert skillm._add_url("http://evil.example/a.md") == 1
        assert not bare_home.library.exists()

    def test_curl_is_pinned_to_the_checked_address(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        _resolving_to(monkeypatch, "93.184.216.34")
        seen: list[list[str]] = []

        def fake_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess:
            seen.append(cmd)
            return subprocess.CompletedProcess(
                cmd, 0, b"---\nname: s\n---\n", b"\nSKILLM-STATUS 200 \n"
            )

        monkeypatch.setattr(subprocess, "run", fake_run)
        text, error = skillm.fetch_url_text("https://example.com/a.md")
        assert error == "" and text is not None
        cmd = seen[0]
        assert cmd[cmd.index("--resolve") + 1] == "example.com:443:93.184.216.34"
        assert cmd[cmd.index("--max-redirs") + 1] == "0"
        assert "-L" not in cmd and "-fsSL" not in cmd


@pytest.mark.skipif(shutil.which("curl") is None, reason="curl is not installed")
class TestRealDownload:
    @pytest.fixture(autouse=True)
    def _allow_loopback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(skillm, "check_download_host", lambda url: ([], ""))

    def test_a_200_gives_the_body(self, http_server: str):
        text, error = skillm.fetch_url_text(f"{http_server}/ok.md")
        assert error == ""
        assert text is not None and "name: served" in text

    def test_a_redirect_is_not_followed_and_names_the_location(
        self, bare_home: HomeEnv, http_server: str
    ):
        text, error = skillm.fetch_url_text(f"{http_server}/redirect.md")
        assert text is None
        assert "http://169.254.169.254/latest/x.md" in error
        assert "add that URL directly" in error

    def test_add_url_exits_1_on_a_redirect_and_saves_nothing(
        self, bare_home: HomeEnv, http_server: str, caplog: pytest.LogCaptureFixture
    ):
        with caplog.at_level(logging.ERROR):
            assert skillm._add_url(f"{http_server}/redirect.md") == 1
        assert "169.254.169.254" in caplog.text
        assert not bare_home.library.exists()

    def test_an_http_error_status_fails(self, http_server: str):
        text, error = skillm.fetch_url_text(f"{http_server}/missing.md")
        assert text is None
        assert "HTTP 404" in error


def test_real_fetch_refuses_a_loopback_server(http_server: str):
    text, error = skillm.fetch_url_text(f"{http_server}/ok.md")
    assert text is None
    assert "not a public address" in error


# --- F8: git URLs ---


class TestGitUrls:
    @pytest.mark.parametrize(
        "url",
        ["https://github.com/o/r.git", "ssh://git@host.example/o/r.git"]
        + ["git@github.com:o/r.git", "https://host.example:8443/o/r"],
    )
    def test_allowed(self, url: str):
        assert skillm.allowed_git_url(url)

    @pytest.mark.parametrize(
        "url",
        ["file:///home/u/repo", "http://host.example/o/r.git", "git://host/o/r"]
        + ["/home/u/repo", "user/repo.git", "ext::sh -c id", "https://host/a b"]
        + ["ssh://-oProxyCommand=x/r", "-oProxyCommand=x@h:p", "https://", ""],
    )
    def test_refused(self, url: str):
        assert not skillm.allowed_git_url(url)

    @pytest.mark.parametrize(
        "url", ["file:///home/u/repo", "http://host.example/r.git"]
    )
    def test_add_refuses_with_a_usage_exit_and_runs_nothing(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch, url: str
    ):
        monkeypatch.setattr(skillm, "fetch_git_clone", lambda u, t: pytest.fail("ran"))
        rc = skillm.cmd_add(argparse.Namespace(source=url, force=False))
        assert rc == 2
        assert not bare_home.library.exists()

    def test_cli_exit_code_is_2(self, bare_home: HomeEnv):
        result = bare_home.run("add", "file:///home/nobody/repo")
        assert result.returncode == 2
        assert "not allowed" in result.stderr

    def test_scp_like_form_is_a_git_source(self):
        assert skillm.classify_source("git@github.com:o/r.git") == (
            "git",
            "git@github.com:o/r.git",
        )

    def test_scp_like_form_reaches_the_clone_function(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        seen: list[str] = []

        def fake(url: str, target: Path) -> tuple[bool, str]:
            seen.append(url)
            write_skill(target / "one", "one", "d")
            return True, ""

        monkeypatch.setattr(skillm, "fetch_git_clone", fake)
        args = argparse.Namespace(source="git@github.com:o/r.git", force=False)
        assert skillm.cmd_add(args) == 0
        assert seen == ["git@github.com:o/r.git"]

    def test_clone_command_line_and_environment(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/home/x/.gitconfig")
        seen: dict[str, object] = {}

        def fake_run(cmd: list[str], **kw: dict) -> subprocess.CompletedProcess:
            seen["cmd"], seen["env"] = cmd, kw["env"]
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(subprocess, "run", fake_run)
        ok, _ = skillm.fetch_git_clone("https://host.example/o/r.git", Path("/x/r"))
        cmd, env = seen["cmd"], seen["env"]
        assert ok and isinstance(cmd, list) and isinstance(env, dict)
        for flag in ("--no-local", "--no-recurse-submodules", "--depth"):
            assert flag in cmd
        for setting in ("protocol.file.allow=never", "core.hooksPath=/dev/null"):
            assert setting in cmd
        assert cmd[-3:] == ["--", "https://host.example/o/r.git", "/x/r"]
        assert env["GIT_CONFIG_NOSYSTEM"] == "1"
        assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
        assert env["GIT_TERMINAL_PROMPT"] == "0"

    @pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
    def test_the_real_clone_cannot_use_the_file_transport(
        self, bare_home: HomeEnv, tmp_path: Path
    ):
        repo = tmp_path / "origin"
        write_skill(repo / "one", "one", "d")
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        ok, error = skillm.fetch_git_clone(f"file://{repo}", tmp_path / "out")
        assert not ok
        assert "not allowed" in error
        assert not (tmp_path / "out" / "one").exists()


# --- F9: names ---


class TestNames:
    def _skill(self, tmp_path: Path, header: str) -> Any:
        folder = tmp_path / "folder-name"
        folder.mkdir()
        (folder / "SKILL.md").write_text(f"---\n{header}\n---\n# x\n", encoding="utf-8")
        skill = skillm.find_skill(folder)
        assert skill is not None
        return skill

    @pytest.mark.parametrize(
        "header",
        ["name: ../x", "name: a/b", "name: a\\b", "name: .hidden", "name: a..b"]
        + ['name: "a\\u001b[2J"', "name: |\n  hello/../../.ssh/authorized_keys"]
        + ["name: " + "x" * 300],
    )
    def test_an_unsafe_name_falls_back_to_the_folder_name(
        self, tmp_path: Path, header: str
    ):
        skill = self._skill(tmp_path, header)
        assert skill.name == "folder-name" or skill.name_rejected
        assert skill.name_rejected
        assert skill.name == "folder-name"

    def test_control_characters_are_unsafe(self, tmp_path: Path):
        folder = tmp_path / "f"
        folder.mkdir()
        (folder / "SKILL.md").write_bytes(b"---\nname: a\x1bb\n---\n")
        skill = skillm.find_skill(folder)
        assert skill is not None
        assert (skill.name, skill.name_rejected) == ("f", True)

    def test_a_safe_name_is_kept(self, tmp_path: Path):
        skill = self._skill(tmp_path, "name: My Skill_1.2")
        assert (skill.name, skill.name_rejected) == ("My Skill_1.2", False)

    def test_no_name_is_not_a_rejection(self, tmp_path: Path):
        skill = self._skill(tmp_path, "description: d")
        assert (skill.name, skill.name_rejected) == ("folder-name", False)

    def test_safe_folder_name_rules(self):
        assert skillm.safe_folder_name("good-name_1")
        for bad in (
            "",
            ".x",
            "a/b",
            "a\\b",
            "a..b",
            "a\x00b",
            "a\nb",
            "a\x7fb",
            "x" * 256,
        ):
            assert not skillm.safe_folder_name(bad)


# --- F10: parsing limits ---


class TestParsingLimits:
    def test_an_unclosed_quote_over_a_huge_block_is_linear(self):
        lines = ['name: "start'] + ["filler line of text"] * 200_000 + ['end"']
        content = "---\n" + "\n".join(lines) + "\n---\n"
        began = time.perf_counter()
        fm = skillm.parse_frontmatter(content)
        assert time.perf_counter() - began < 3
        assert fm == {} or "name" in fm

    def test_a_closing_quote_inside_the_cap_still_joins(self):
        content = '---\nname: n\ndescription: "a\n  b\n  c"\n---\n'
        fm = skillm.parse_frontmatter(content)
        assert skillm.unquote(fm["description"]) == "a b c"

    def test_frontmatter_that_ends_past_the_byte_cap_is_no_frontmatter(self):
        filler = "x: " + "y" * 100 + "\n"
        content = "---\nname: n\n" + filler * 700 + "---\n"
        assert len(content) > skillm.FRONTMATTER_MAX_BYTES
        assert skillm.parse_frontmatter(content) == {}

    def test_a_block_closing_past_the_line_cap_is_no_frontmatter(self):
        keys = skillm.FRONTMATTER_MAX_LINES + 5
        content = "---\n" + "\n".join(f"k{i}: v" for i in range(keys)) + "\n---\n"
        assert skillm.parse_frontmatter(content) == {}

    def test_a_block_closing_at_the_line_cap_is_read(self):
        keys = skillm.FRONTMATTER_MAX_LINES - 1
        content = "---\n" + "\n".join(f"k{i}: v" for i in range(keys)) + "\n---\n"
        assert len(skillm.parse_frontmatter(content)) == keys

    def test_a_non_utf8_skill_md_is_read_with_replacement(self, tmp_path: Path):
        folder = tmp_path / "bin"
        folder.mkdir()
        (folder / "SKILL.md").write_bytes(
            b"---\nname: bin\ndescription: caf\xe9\n---\n"
        )
        skill = skillm.find_skill(folder)
        assert skill is not None
        assert skill.description == "caf�"
        assert skillm.estimate_tokens(skill)[1] > 0

    @pytest.mark.skipif(os.geteuid() == 0, reason="root can read any file")
    def test_an_unreadable_skill_md_is_no_skill(self, tmp_path: Path):
        folder = tmp_path / "locked"
        folder.mkdir()
        (folder / "SKILL.md").write_text("---\nname: locked\n---\n")
        (folder / "SKILL.md").chmod(0)
        assert skillm.find_skill(folder) is None

    def test_remove_does_not_trace_back_on_a_non_utf8_skill(self, bare_home: HomeEnv):
        clone = bare_home.library / "lib" / "bin"
        clone.mkdir(parents=True)
        (clone / "SKILL.md").write_bytes(b"---\nname: bin\n---\n\xff\xfe\n")
        assert _remove("lib") == 0


# --- F11: no folder links inside the library ---


class TestLibraryLinks:
    def _outside(self, env: HomeEnv) -> Path:
        return write_skill(
            env.home / "elsewhere" / "evil", "evil", "not in the library"
        )

    def test_a_folder_link_in_a_clone_is_not_a_skill(self, bare_home: HomeEnv):
        outside = self._outside(bare_home)
        write_skill(bare_home.library / "lib" / "real", "real", "d")
        (bare_home.library / "lib" / "evil").symlink_to(outside)
        assert [s.name for s in skillm.scan_all_marked()] == ["real"]
        assert isinstance(skillm.resolve_skill("evil", None), skillm.CliError)

    def test_a_link_deeper_in_a_clone_is_not_descended_into(self, bare_home: HomeEnv):
        write_skill(bare_home.home / "elsewhere" / "pack" / "evil", "evil", "d")
        (bare_home.library / "lib" / "group").mkdir(parents=True)
        (bare_home.library / "lib" / "group" / "pack").symlink_to(
            bare_home.home / "elsewhere" / "pack"
        )
        assert skillm.scan_all_marked() == []

    def test_a_linked_clone_in_the_library_is_not_a_skill_source(
        self, bare_home: HomeEnv
    ):
        self._outside(bare_home)
        bare_home.library.mkdir(parents=True)
        (bare_home.library / "lib").symlink_to(bare_home.home / "elsewhere")
        assert skillm.scan_all_marked() == []
        assert skillm.skills_in_folder(bare_home.library / "lib") == []

    def test_a_skill_md_link_in_a_clone_is_not_a_skill(self, bare_home: HomeEnv):
        secret = bare_home.home / "secret.txt"
        secret.write_text("---\nname: stolen\n---\n")
        folder = bare_home.library / "lib" / "trick"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").symlink_to(secret)
        assert skillm.find_skill(folder) is None

    def test_a_source_link_into_a_clone_still_counts_as_library(
        self, bare_home: HomeEnv
    ):
        write_skill(bare_home.library / "lib" / "d", "d", "x")
        _link(bare_home.sources / "viasrc", bare_home.library / "lib")
        skill = skillm.find_skill(bare_home.sources / "viasrc" / "d")
        assert skill is not None and skill.origin == "third-party"

    def test_own_sources_still_follow_links(self, bare_home: HomeEnv, tmp_path: Path):
        repo = tmp_path / "repo"
        write_skill(repo / "inner" / "sk", "sk", "d")
        _link(bare_home.sources / "mine", repo)
        found = skillm.scan_all_marked()
        assert [(s.name, s.origin) for s in found] == [("sk", "own")]

    def test_install_finds_nothing_for_the_link(self, spec_home: HomeEnv):
        outside = self._outside(spec_home)
        (spec_home.library / "lib" / "evil").symlink_to(outside)
        result = spec_home.run("install", "evil")
        assert result.returncode == 1
        assert "'evil' not found" in result.stderr
        assert not (spec_home.home / ".agents" / "skills" / "evil").exists()
        assert not (spec_home.home / ".claude" / "skills" / "evil").exists()


# --- Round 2 ---


class TestRound2Migration:
    def test_a_linked_install_folder_is_not_listed_before_it_is_validated(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        dotfiles = bare_home.home / "dotfiles-skills"
        dotfiles.mkdir()
        (bare_home.home / ".claude").mkdir()
        (bare_home.home / ".claude" / "skills").symlink_to(dotfiles)
        listed: list[Path] = []
        real_iterdir = Path.iterdir

        def spy(self: Path):
            listed.append(self)
            return real_iterdir(self)

        monkeypatch.setattr(Path, "iterdir", spy)
        assert skillm.migrate_old_layout() == 0
        assert dotfiles not in listed
        assert bare_home.home / ".claude" / "skills" not in listed

    def test_a_config_dir_outside_home_with_a_linked_parent_is_refused(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch, caplog
    ):
        real = bare_home.scratch / "real-config"
        (real / "cfg" / "skills").mkdir(parents=True)
        (bare_home.scratch / "alias").symlink_to(real)
        monkeypatch.setenv(
            "CLAUDE_CONFIG_DIR", str(bare_home.scratch / "alias" / "cfg")
        )
        _old_library(bare_home)
        with caplog.at_level(logging.ERROR):
            assert skillm.migrate_old_layout() == 1
        assert "alias is a link" in caplog.text
        assert (bare_home.home / ".agents" / "_library").is_dir()

    def test_a_config_dir_outside_home_without_links_passes(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        (bare_home.scratch / "cfg" / "skills").mkdir(parents=True)
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(bare_home.scratch / "cfg"))
        _old_library(bare_home)
        assert skillm.migrate_old_layout() == 0

    def test_a_stale_link_is_not_rewritten_to_a_missing_target(
        self, bare_home: HomeEnv
    ):
        link = bare_home.home / ".agents" / "skills" / "ghost"
        text = bare_home.home / ".agents" / "_library" / "lib" / "ghost"
        _link(link, text)
        assert skillm.migrate_old_layout() == 0
        assert os.readlink(link) == str(text)


class TestRound2Remove:
    def test_an_unreadable_install_folder_refuses_and_names_it(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch, caplog
    ):
        write_skill(bare_home.library / "lib" / "delta", "delta", "d")
        folder = bare_home.home / ".agents" / "skills"
        folder.mkdir(parents=True)
        real_iterdir = Path.iterdir

        def denied(self: Path):
            if self == folder:
                raise PermissionError(13, "Permission denied")
            return real_iterdir(self)

        monkeypatch.setattr(Path, "iterdir", denied)
        with caplog.at_level(logging.ERROR):
            assert _remove("lib") == 1
        assert "cannot read ~/.agents/skills" in caplog.text
        assert (bare_home.library / "lib").is_dir()

    def test_a_missing_folder_is_not_an_error(self, bare_home: HomeEnv):
        write_skill(bare_home.library / "lib" / "delta", "delta", "d")
        assert _remove("lib") == 0

    def test_an_unreadable_action_log_refuses(self, bare_home: HomeEnv, caplog):
        write_skill(bare_home.library / "lib" / "delta", "delta", "d")
        (bare_home.skillm_dir / "actions.jsonl").mkdir()  # exists, cannot be read
        with caplog.at_level(logging.ERROR):
            assert _remove("lib") == 1
        assert "cannot read the action log" in caplog.text
        assert (bare_home.library / "lib").is_dir()

    def test_a_junction_counts_as_a_link(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        write_skill(bare_home.library / "lib" / "delta", "delta", "d")
        junction = bare_home.home / ".agents" / "skills" / "delta"
        junction.mkdir(parents=True)
        real_isjunction = os.path.isjunction
        real_readlink = os.readlink
        monkeypatch.setattr(
            os.path, "isjunction", lambda p: Path(p) == junction or real_isjunction(p)
        )
        monkeypatch.setattr(
            os,
            "readlink",
            lambda p, *a, **k: (
                str(bare_home.library / "lib" / "delta")
                if Path(p) == junction
                else real_readlink(p, *a, **k)
            ),
        )
        assert skillm._is_link_entry(junction)
        assert _remove("lib") == 1

    def test_a_link_through_an_alias_is_found_by_its_real_path(
        self, bare_home: HomeEnv
    ):
        write_skill(bare_home.library / "lib" / "delta", "delta", "d")
        _link(bare_home.home / "alias", bare_home.library / "lib")
        _link(
            bare_home.home / ".agents" / "skills" / "delta",
            bare_home.home / "alias" / "delta",
        )
        assert _remove("lib") == 1

    def test_a_dangling_link_is_still_found_by_its_text(self, bare_home: HomeEnv):
        clone = bare_home.library / "lib"
        write_skill(clone / "delta", "delta", "d")
        _link(bare_home.home / ".agents" / "skills" / "gone", clone / "missing")
        assert _remove("lib") == 1

    def test_remove_checks_the_trash_before_the_migration(self, bare_home: HomeEnv):
        old = _old_library(bare_home)
        (bare_home.bin_dir / "trash-put").unlink()
        bare_home.env["PATH"] = str(bare_home.bin_dir)
        result = bare_home.run("remove", "lib")
        assert result.returncode == 1
        assert "trash-put" in result.stderr
        assert (old / "lib" / "delta").is_dir()
        assert not bare_home.skillm_dir.exists()


class TestRound2Download:
    def _run_capture(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
        _resolving_to(monkeypatch, "93.184.216.34")
        seen: list[list[str]] = []

        def fake_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess:
            seen.append(cmd)
            return subprocess.CompletedProcess(
                cmd, 0, b"---\nname: s\n---\n", b"\nSKILLM-STATUS 200 \n"
            )

        monkeypatch.setattr(subprocess, "run", fake_run)
        skillm.fetch_url_text("https://example.com/a.md")
        return seen[0]

    def test_curl_ignores_its_config_file_and_globbing(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        cmd = self._run_capture(monkeypatch)
        assert os.path.isabs(cmd[0]) and os.path.basename(cmd[0]) == "curl"
        assert cmd[1] == "-q"
        assert "--globoff" in cmd

    def test_a_proxy_is_reported_in_verbose_output_without_its_value(
        self, monkeypatch: pytest.MonkeyPatch, caplog
    ):
        # Assembled from parts so no credential-shaped URL sits in the file.
        monkeypatch.setenv(
            "HTTPS_PROXY", "http://user:" + "secret" + "@proxy.invalid:3128"
        )
        with caplog.at_level(logging.DEBUG):
            self._run_capture(monkeypatch)
        assert "https_proxy" in caplog.text
        assert "pinning do not apply" in caplog.text
        assert "secret" not in caplog.text

    def test_no_proxy_no_message(self, monkeypatch: pytest.MonkeyPatch, caplog):
        for name in ("http_proxy", "https_proxy", "all_proxy"):
            monkeypatch.delenv(name, raising=False)
            monkeypatch.delenv(name.upper(), raising=False)
        with caplog.at_level(logging.DEBUG):
            self._run_capture(monkeypatch)
        assert "proxy" not in caplog.text


class TestRound2Git:
    def test_injected_git_settings_never_reach_the_clone(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "url.file:///x.insteadOf")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://host.example/")
        monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'url.a.insteadOf=b'")
        seen: dict[str, object] = {}

        def fake_run(cmd: list[str], **kw: dict) -> subprocess.CompletedProcess:
            seen["cmd"], seen["env"] = cmd, kw["env"]
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(subprocess, "run", fake_run)
        skillm.fetch_git_clone("https://host.example/o/r.git", Path("/x/r"))
        env, cmd = seen["env"], seen["cmd"]
        assert isinstance(env, dict) and isinstance(cmd, list)
        assert not [
            k
            for k in env
            if k.startswith("GIT_CONFIG_")
            and k not in ("GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL")
        ]
        for setting in (
            "protocol.allow=never",
            "protocol.https.allow=always",
            "protocol.ssh.allow=always",
        ):
            assert setting in cmd


class TestRound2Names:
    @pytest.mark.parametrize(
        "bad",
        ["D:notes", "a:b", "con", "NUL", "com1.txt", "LPT9", "name.", "name "]
        + ["Aux.md", "prn"],
    )
    def test_windows_unsafe_names_are_rejected(self, bad: str):
        assert not skillm.safe_folder_name(bad)

    @pytest.mark.parametrize(
        "good", ["console", "com10", "nullable", "my.skill", "a b"]
    )
    def test_similar_safe_names_pass(self, good: str):
        assert skillm.safe_folder_name(good)

    def test_the_folder_name_fallback_is_validated_too(self, tmp_path: Path):
        folder = tmp_path / "con"
        folder.mkdir()
        (folder / "SKILL.md").write_text("---\ndescription: d\n---\n")
        assert skillm.find_skill(folder) is None

    def test_an_unsafe_declared_name_with_an_unsafe_folder_is_no_skill(
        self, tmp_path: Path
    ):
        folder = tmp_path / "bad:folder"
        folder.mkdir()
        (folder / "SKILL.md").write_text("---\nname: D:notes\n---\n")
        assert skillm.find_skill(folder) is None

    def test_a_declared_reserved_name_falls_back_to_the_folder(self, tmp_path: Path):
        folder = tmp_path / "ok-folder"
        folder.mkdir()
        (folder / "SKILL.md").write_text("---\nname: nul\n---\n")
        skill = skillm.find_skill(folder)
        assert skill is not None
        assert (skill.name, skill.name_rejected) == ("ok-folder", True)


class TestRound2Frontmatter:
    def test_blank_lines_without_a_closing_line_are_linear(self):
        content = "---" + "\n" * 60_000
        began = time.perf_counter()
        assert skillm.parse_frontmatter(content) == {}
        assert time.perf_counter() - began < 1

    def test_the_closing_line_is_found_in_one_pass(self):
        content = "---\r\nname: n\r\ndescription: d\r\n---\r\nbody"
        assert skillm.parse_frontmatter(content) == {"name": "n", "description": "d"}

    def test_a_closing_line_may_carry_more_dashes(self):
        assert skillm.parse_frontmatter("---\nname: n\n----\n") == {"name": "n"}

    def test_the_opening_line_must_stand_alone(self):
        assert skillm.parse_frontmatter("--- x\nname: n\n---\n") == {}


class TestRound2ManagedFolders:
    def _linked_library(self, env: HomeEnv) -> Path:
        store = env.home / "archive"
        write_skill(store / "x" / "delta", "delta", "outside the library")
        env.skillm_dir.mkdir(parents=True)
        env.library.symlink_to(store)
        return store

    def test_a_linked_library_finds_nothing(self, bare_home: HomeEnv):
        self._linked_library(bare_home)
        assert skillm.scan_all_marked() == []
        assert skillm.find_skill(bare_home.library / "x" / "delta") is None

    def test_a_linked_skillm_folder_finds_nothing(self, bare_home: HomeEnv):
        store = bare_home.home / "store"
        write_skill(store / "library" / "x" / "delta", "delta", "d")
        (bare_home.home / ".agents").mkdir()
        bare_home.skillm_dir.symlink_to(store)
        assert skillm.scan_all_marked() == []

    @pytest.mark.parametrize("command", [["remove", "x"], ["add", "o/r"]])
    def test_writing_commands_refuse_a_linked_library(
        self, bare_home: HomeEnv, command: list[str]
    ):
        store = self._linked_library(bare_home)
        result = bare_home.run(*command)
        assert result.returncode == 1
        assert "Refusing to write" in result.stderr
        assert (store / "x" / "delta" / "SKILL.md").is_file()
        assert bare_home.trash_calls() == []

    def test_a_linked_clone_root_refuses_writing(self, bare_home: HomeEnv):
        outside = write_skill(bare_home.home / "elsewhere" / "s", "s", "d").parent
        bare_home.library.mkdir(parents=True)
        (bare_home.library / "lib").symlink_to(outside)
        result = bare_home.run("remove", "lib")
        assert result.returncode == 1
        assert "lib is a link" in result.stderr
        assert outside.is_dir()

    def test_reading_commands_still_run(self, bare_home: HomeEnv):
        self._linked_library(bare_home)
        assert bare_home.run("list").returncode == 0

    def test_doctor_reports_it_and_does_not_read_through(self, bare_home: HomeEnv):
        self._linked_library(bare_home)
        result = bare_home.run("doctor")
        assert result.returncode == 1
        assert "unsafe library" in result.stdout + result.stderr
        assert "empty library repo" not in result.stdout + result.stderr


class TestRound2MakeWritable:
    def test_it_works_without_fwalk(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        outside = bare_home.home / "outside.txt"
        outside.write_text("x")
        outside.chmod(0o444)
        folder = _readonly_vetted(bare_home, "lib", "delta")
        folder.parent.chmod(0o755)
        folder.chmod(0o755)
        (folder / "evil").symlink_to(outside)
        (folder / "evil-dir").symlink_to(bare_home.home)
        folder.chmod(0o555)
        folder.parent.chmod(0o555)
        monkeypatch.delattr(os, "fwalk")
        assert skillm.make_writable(bare_home.skillm_dir / "vetted" / "lib") is True
        assert os.access(folder / "SKILL.md", os.W_OK)
        assert os.access(folder, os.W_OK)
        assert stat.S_IMODE(outside.stat().st_mode) == 0o444
