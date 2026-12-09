"""The CLI through a subprocess, and the fixture's stubs."""

import json
import os
import stat
import subprocess
from pathlib import Path
from typing import ClassVar

import pytest
import send2trash.plat_other as freedesktop_trash

import seam
from conftest import write_skill
from seam import skillm
from skillm import app as app_module
from skillm.backend import trash as trash_module


class TestSpecHomeFixture:
    def test_layout(self, spec_home):
        home = spec_home.home
        assert (home / ".claude").is_dir()
        for rel in ("own/alpha", "own/beta", "gamma"):
            assert (spec_home.sources / rel / "SKILL.md").is_file()
        lib = spec_home.library / "lib"
        for name in ("beta", "delta", "epsilon"):
            assert (lib / name / "SKILL.md").is_file()
        assert (lib / ".git").is_dir()
        log = subprocess.run(
            ["git", "-C", str(lib), "log", "--oneline"], capture_output=True, text=True
        )
        assert len(log.stdout.splitlines()) == 1

    def test_transcript_and_codex_session_exist(self, spec_home):
        transcripts = list((spec_home.home / ".claude" / "projects").rglob("*.jsonl"))
        assert len(transcripts) == 1
        assert '"alpha"' in transcripts[0].read_text()
        sessions = list((spec_home.home / ".codex" / "sessions").rglob("*.zst"))
        assert len(sessions) == 1
        assert sessions[0].stat().st_size > 0

    def test_env_is_cleared(self, bare_home, monkeypatch):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/elsewhere")
        monkeypatch.setenv("CODEX_HOME", "/elsewhere")
        assert "CLAUDE_CONFIG_DIR" not in bare_home.env
        assert "CODEX_HOME" not in bare_home.env
        assert bare_home.env["HOME"] == str(bare_home.home)
        assert bare_home.env["PATH"].startswith(str(bare_home.bin_dir))


class TestStubTools:
    def _run(self, spec_home, *argv):
        return subprocess.run(list(argv), env=spec_home.env, capture_output=True, text=True)

    def test_uvx_refuses_delta_only(self, spec_home):
        lib = spec_home.library / "lib"
        refused = self._run(spec_home, "uvx", "--from", "x", "y", "scan", str(lib / "delta"))
        passed = self._run(spec_home, "uvx", "--from", "x", "y", "scan", str(lib / "epsilon"))
        assert refused.returncode == 1
        assert passed.returncode == 0

    @pytest.mark.parametrize(
        ("name", "code", "verdict"),
        [("beta", 2, "block"), ("epsilon", 3, "incomplete"), ("delta", 0, "pass")],
    )
    def test_skilljudge_scan_verdicts(self, spec_home, name, code, verdict):
        folder = spec_home.library / "lib" / name
        result = self._run(spec_home, "skilljudge", "scan", str(folder), "--json")
        assert result.returncode == code
        data = json.loads(result.stdout)
        assert data["verdict"] == verdict
        assert set(data) >= {"verdict", "skill_sha256", "prompt_hash", "arms"}
        assert set(data["arms"]["stub"]) == {
            "verdict",
            "findings",
            "notes",
            "incomplete_reason",
        }

    def test_skilljudge_hash_tracks_file_contents(self, spec_home):
        folder = spec_home.library / "lib" / "delta"
        first = json.loads(self._run(spec_home, "skilljudge", "hash", str(folder)).stdout)
        assert first["version"] == "0.3.0"
        assert first["prompt_hash"]
        (folder / "extra.txt").write_text("x")
        second = json.loads(self._run(spec_home, "skilljudge", "hash", str(folder)).stdout)
        assert second["skill_sha256"] != first["skill_sha256"]
        assert second["prompt_hash"] == first["prompt_hash"]

    def test_skilljudge_bad_input_exits_4(self, spec_home):
        assert self._run(spec_home, "skilljudge", "scan", "/no/such").returncode == 4

    def test_skilljudge_hash_without_skill_md_exits_4(self, spec_home, tmp_path):
        assert self._run(spec_home, "skilljudge", "hash", "/no/such").returncode == 4
        empty = tmp_path / "no-skill-md"
        empty.mkdir()
        assert self._run(spec_home, "skilljudge", "hash", str(empty)).returncode == 4


class TestTrash:
    def test_send2trash_moves_a_folder_into_the_fake_system_trash(self, spec_home):
        """R27b: the package moves a folder and writes its trash metadata."""
        victim = spec_home.sources / "gamma"
        assert trash_module.trash_path(victim)
        assert not victim.exists()
        trashed = spec_home.trashed_file(victim)
        assert trashed is not None
        assert (trashed / "SKILL.md").is_file()
        assert (spec_home.trash_info / f"{trashed.name}.trashinfo").is_file()

    def test_the_guard_stops_a_trash_outside_the_test_root(self, spec_home, monkeypatch):
        """R27b: a stale cached trash or another filesystem never reaches a real trash."""
        victim = spec_home.sources / "gamma"
        real_trash = freedesktop_trash.HOMETRASH_B
        monkeypatch.setattr(freedesktop_trash, "HOMETRASH_B", b"/nonexistent/.local/share/Trash")
        with pytest.raises(pytest.fail.Exception, match="the home trash is /nonexistent"):
            trash_module.trash_path(victim)
        monkeypatch.setattr(freedesktop_trash, "HOMETRASH_B", real_trash)
        real_lstat = os.lstat

        def other_device(path, *args, **kwargs):
            st = real_lstat(path, *args, **kwargs)
            if os.fspath(path) == str(victim):
                return os.stat_result((*st[:2], st.st_dev + 1, *st[3:]))
            return st

        monkeypatch.setattr(os, "lstat", other_device)
        with pytest.raises(pytest.fail.Exception, match="another filesystem"):
            trash_module.trash_path(victim)
        assert (victim / "SKILL.md").is_file()
        assert spec_home.trashed_sources() == []

    def test_a_link_to_a_read_only_folder_is_removed_without_touching_its_target_r27b(
        self, spec_home
    ):
        target = write_skill(spec_home.home / "vetted" / "gamma", "gamma", "Vetted")
        original_mode = stat.S_IMODE(target.stat().st_mode)
        target.chmod(0o555)
        files = {
            path.relative_to(target): (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
            for path in target.rglob("*")
            if path.is_file()
        }
        link = spec_home.sources / "gamma-link"
        link.symlink_to(target, target_is_directory=True)

        try:
            assert trash_module.trash_path(link)

            assert not os.path.lexists(link)
            assert stat.S_IMODE(target.stat().st_mode) == 0o555
            assert {
                path.relative_to(target): (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
                for path in target.rglob("*")
                if path.is_file()
            } == files
            assert spec_home.trashed_sources() == []
        finally:
            target.chmod(original_mode)

    def test_a_dangling_link_is_removed_r27b(self, spec_home):
        link = spec_home.sources / "dangling"
        link.symlink_to(spec_home.home / "missing", target_is_directory=True)

        assert trash_module.trash_path(link)

        assert not os.path.lexists(link)
        assert spec_home.trashed_sources() == []


class TestRunner:
    def test_runs_the_file_next_to_the_tests(self, spec_home):
        result = spec_home.run("--version")
        assert result.returncode == 0
        assert result.stdout.startswith("skillm")
        probe = subprocess.run(
            [
                seam.CLI[0],
                "-c",
                "import skillm; print(skillm.__file__)",
            ],
            env=spec_home.env,
            cwd=spec_home.home,
            capture_output=True,
            text=True,
            check=True,
        )
        assert Path(probe.stdout.strip()).resolve() == seam.SRC / "skillm/__init__.py"

    def test_list_sees_the_spec_home(self, spec_home):
        result = spec_home.run("list")
        assert result.returncode == 0
        for name in ("alpha", "beta", "gamma", "delta", "epsilon"):
            assert name in result.stdout

    def test_skills_dir_moves_sources_not_the_library(self, spec_home, tmp_path):
        other = tmp_path / "other-sources"
        (other / "solo").mkdir(parents=True)
        (other / "solo" / "SKILL.md").write_text("---\nname: solo\n---\n")
        result = spec_home.run("--skills-dir", str(other), "list")
        assert result.returncode == 0
        assert "solo" in result.stdout
        assert "delta" in result.stdout  # library stays home-derived
        assert "alpha" not in result.stdout

    def test_no_command_prints_help(self, spec_home):
        result = spec_home.run()
        assert result.returncode == 0
        assert "Usage:" in result.stdout


class TestParserRegistry:
    EXPECTED: ClassVar[set[str]] = {
        "path", "list", "info", "install", "uninstall", "confirm", "shelve", "unshelve", "add",
        "remove", "update", "apply", "doctor", "schema", "dashboard",
    }  # fmt: skip

    def test_every_command_is_registered(self, spec_home):
        result = spec_home.run("schema")
        assert result.returncode == 0
        assert {c["name"] for c in json.loads(result.stdout)["commands"]} == self.EXPECTED - {
            "schema"
        }
        for name in self.EXPECTED:
            assert spec_home.run(name, "--help").returncode == 0

    def test_each_command_is_listed_once(self, spec_home):
        result = spec_home.run("schema")
        assert result.returncode == 0
        names = [c["name"] for c in json.loads(result.stdout)["commands"]]
        assert len(names) == len(set(names)) == 14  # schema is advertised separately
        assert spec_home.run("schema", "--help").returncode == 0

    def test_each_command_has_a_handler(self, monkeypatch):
        monkeypatch.setattr(skillm, "cmd_doctor", lambda: 37)
        assert app_module.main(["doctor"]) == 37


class TestRouterRemoved:
    """R20: no router command, no router symbols."""

    def test_router_is_not_a_command(self, spec_home):
        result = spec_home.run("router")
        assert result.returncode == 2
        assert "No such command 'router'" in result.stderr

    def test_help_does_not_mention_router(self, spec_home):
        assert "router" not in spec_home.run("--help").stdout.lower()

    def test_no_router_symbols(self):
        modules = seam.modules()
        assert not any(hasattr(module, "cmd_router") for module in modules)
        assert not [
            name for module in modules for name in vars(module) if name.startswith("ROUTER_")
        ]

    def test_main_takes_an_argv_in_process(self, spec_home, capsys):
        assert app_module.main(["list", "gamma"]) == 0
        assert "gamma" in capsys.readouterr().out


class TestDroppedCommands:
    """R51: `status`, `scan` and the aliases are gone and give a usage error."""

    @pytest.mark.parametrize("name", ["status", "st", "scan", "ls", "i", "un", "rm"])
    def test_dropped_name_is_a_usage_error(self, spec_home, name):
        result = spec_home.run(name)
        assert result.returncode == 2
        assert f"No such command {name!r}" in result.stderr


def test_d112_bash_completion(bare_home):
    env = dict(bare_home.env, COMP_WORDS="skillm li", COMP_CWORD="1")
    completed = subprocess.run(
        bare_home.argv(),
        env=dict(env, _SKILLM_COMPLETE="bash_complete"),
        cwd=bare_home.home,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "list" in completed.stdout
    source = subprocess.run(
        bare_home.argv(),
        env=dict(env, _SKILLM_COMPLETE="bash_source"),
        cwd=bare_home.home,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "_SKILLM_COMPLETE=bash_complete" in source.stdout
    assert "complete " in source.stdout
