"""Lazy path computation: every location comes from get_paths() at call time."""

import os
import sys
from pathlib import Path

import skillm


def _real_home() -> Path:
    """The real home as the OS names it, taken before any fixture changes HOME."""
    if sys.platform == "win32":
        return Path.home()
    import pwd  # POSIX only

    return Path(pwd.getpwuid(os.getuid()).pw_dir)


REAL_HOME = _real_home()


def _signature(path: Path) -> tuple[int, int] | None:
    """Identity of one folder without reading its contents (None when absent)."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return (st.st_ino, st.st_mtime_ns)


class TestGetPaths:
    def test_derived_from_home(self, bare_home):
        paths = skillm.get_paths()
        home = bare_home.home
        assert paths.home == home
        assert paths.sources == home / ".agents" / "sources"
        assert paths.skillm == home / ".agents" / "_skillm"
        assert paths.library == paths.skillm / "library"
        assert paths.vetted == paths.skillm / "vetted"
        assert paths.rescued == paths.skillm / "rescued"
        assert paths.shelf_links == paths.skillm / "shelf"
        assert paths.shared_skills == home / ".agents" / "skills"
        assert paths.claude_skills == home / ".claude" / "skills"
        assert paths.codex_home == home / ".codex"
        for part in (paths.lock_file, paths.shelf_state, paths.action_log, paths.notes):
            assert part.parent == paths.skillm

    def test_follows_home_changes_at_call_time(self, tmp_path, monkeypatch):
        first = skillm.get_paths()
        monkeypatch.setenv("HOME", str(tmp_path / "other"))
        second = skillm.get_paths()
        assert second.home == tmp_path / "other"
        assert second.skillm == tmp_path / "other" / ".agents" / "_skillm"
        assert first.home != second.home

    def test_claude_config_dir_moves_the_claude_folder(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cc"))
        paths = skillm.get_paths()
        assert paths.claude_skills == tmp_path / "cc" / "skills"
        assert paths.claude_config == tmp_path / "cc"

    def test_codex_home_moves_codex(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "cx"))
        assert skillm.get_paths().codex_home == tmp_path / "cx"

    def test_skills_dir_override_moves_only_sources(self, tmp_path, monkeypatch):
        monkeypatch.setattr(skillm, "_sources_override", None)
        skillm.set_sources_dir(tmp_path / "elsewhere")
        paths = skillm.get_paths()
        assert paths.sources == tmp_path / "elsewhere"
        assert paths.skillm == paths.home / ".agents" / "_skillm"
        assert paths.library == paths.skillm / "library"

    def test_old_layout_places(self, bare_home):
        paths = skillm.get_paths()
        assert paths.old_library == bare_home.home / ".agents" / "_library"
        assert paths.old_shelf == bare_home.home / ".agents" / "shelf"


class TestAgentDirsUsePaths:
    def test_detect_agents_honours_claude_config_dir(self, tmp_path, monkeypatch):
        config = tmp_path / "cc"
        config.mkdir()
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
        agents = skillm.detect_agents(skillm.get_paths().home)
        assert agents["claude-code"] == config / "skills"

    def test_detect_agents_honours_codex_home(self, tmp_path, monkeypatch):
        codex = tmp_path / "cx"
        codex.mkdir()
        monkeypatch.setenv("CODEX_HOME", str(codex))
        agents = skillm.detect_agents(skillm.get_paths().home)
        assert agents["codex"] == codex / "skills"

    def test_windsurf_follows_the_fake_home(self, bare_home):
        (bare_home.home / ".codeium" / "windsurf").mkdir(parents=True)
        agents = skillm.detect_agents(bare_home.home)
        assert agents["windsurf"] == bare_home.home / ".codeium" / "windsurf" / "skills"


class TestRealHomeUntouched:
    def test_nothing_appears_in_the_real_skillm_folder(self, spec_home, tmp_path):
        """Fails if a test run creates or changes the real ~/.agents/_skillm.

        Only that one path is stat'ed, never listed or read.
        """
        real = REAL_HOME / ".agents" / "_skillm"
        assert skillm.get_paths().skillm != real
        before = _signature(real)

        skillm.append_action_log("install", "alpha", tmp_path, tmp_path)
        extra = tmp_path / "extra"
        extra.mkdir()
        for args in (("list",), ("doctor",), ("add", str(extra)), ("remove", "extra")):
            spec_home.run(*args)

        assert _signature(real) == before
        assert skillm.get_paths().action_log.is_file()

    def test_signature_sees_a_new_folder(self, tmp_path):
        folder = tmp_path / "x"
        before = _signature(folder)
        folder.mkdir()
        assert _signature(folder) != before
