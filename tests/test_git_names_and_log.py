"""Integration of slices 3 and 5: `.git` spellings in discovery, one action log reader."""

import json

import pytest

from conftest import HomeEnv, write_skill
from skillm.backend import discovery as discovery_api
from skillm.backend import library as library_api
from skillm.backend import links as links_api
from skillm.backend import paths as paths_api
from skillm.commands import actions as commands_actions_api

GIT_SPELLINGS = [".git", ".git.", "git~1", "GIT~1", ".g\u200bit", "g\u200bit~1"]


@pytest.fixture(autouse=True)
def _cwd_in_home(bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(bare_home.home)


class TestGitNamesInDiscovery:
    @pytest.mark.parametrize("spelling", GIT_SPELLINGS)
    def test_a_skill_in_a_git_folder_of_a_clone_is_not_found(
        self, bare_home: HomeEnv, spelling: str
    ):
        clone = bare_home.library / "lib"
        write_skill(clone / "real", "real", "kept")
        write_skill(clone / spelling, "direct", "a skill in the git folder")
        write_skill(clone / spelling / "inner", "nested", "below the git folder")
        assert [s.name for s in discovery_api.scan_tree(bare_home.library)] == ["real"]
        assert discovery_api.find_skill(clone / spelling) is None
        assert library_api.skills_in_folder(clone / spelling) == []

    @pytest.mark.parametrize("spelling", GIT_SPELLINGS)
    def test_a_git_folder_below_the_clone_is_skipped_by_scan_tree(
        self, bare_home: HomeEnv, spelling: str
    ):
        clone = bare_home.library / "lib"
        write_skill(clone / "real", "real", "kept")
        write_skill(clone / "group" / spelling, "hidden", "in a git folder")
        found = discovery_api.scan_tree(clone, max_depth=2)
        assert [s.name for s in found] == ["real"]

    def test_a_folder_that_only_looks_like_git_is_still_found(self, bare_home: HomeEnv):
        write_skill(bare_home.library / "lib" / "gitx", "gitx", "d")
        write_skill(bare_home.library / "lib" / "git~2", "tilde", "d")
        names = {s.name for s in discovery_api.scan_tree(bare_home.library)}
        assert names == {"gitx", "tilde"}

    @pytest.mark.parametrize("spelling", ["git~1", "GIT~1", "g\u200bit~1"])
    def test_remove_does_not_take_a_git_name(self, bare_home: HomeEnv, spelling: str):
        write_skill(bare_home.library / spelling / "delta", "delta", "d")
        assert commands_actions_api.cmd_remove(name=spelling) == 1
        assert (bare_home.library / spelling / "delta").is_dir()


class TestActionLogReader:
    def _log(self, env: HomeEnv):
        env.skillm_dir.mkdir(parents=True, exist_ok=True)
        return env.skillm_dir / "actions.jsonl"

    def test_a_missing_log_is_empty(self, bare_home: HomeEnv):
        assert paths_api.read_action_log() == []

    def test_malformed_lines_and_non_objects_are_skipped(self, bare_home: HomeEnv):
        good = json.dumps({"action": "install", "folder": "/x"})
        text = f'not json\n[1, 2]\n\n{good}\n"str"\n{{broken\n'
        self._log(bare_home).write_text(text)
        assert paths_api.read_action_log() == [{"action": "install", "folder": "/x"}]

    def test_a_log_with_invalid_utf8_is_still_read(self, bare_home: HomeEnv):
        good = json.dumps({"action": "install", "folder": "/x"}).encode()
        self._log(bare_home).write_bytes(b"\xff\xfe\n" + good + b"\n")
        assert paths_api.read_action_log() == [{"action": "install", "folder": "/x"}]

    def test_an_unreadable_log_raises(self, bare_home: HomeEnv):
        self._log(bare_home).mkdir()
        with pytest.raises(OSError):
            paths_api.read_action_log()

    def test_logged_install_folders_use_the_reader(self, bare_home: HomeEnv, tmp_path):
        paths_api.append_action_log("install", "a", tmp_path / "p", "t")
        paths_api.append_action_log("remove", "a", tmp_path / "q", "t")
        paths_api.append_action_log("install", "b", "relative", "t")
        with self._log(bare_home).open("a") as handle:
            handle.write("garbage\n")
        folders, problems = links_api._logged_install_folders()
        assert (folders, problems) == ([tmp_path / "p"], [])
