"""Slice 19: programs by absolute path (repo rule 4).

Every program but the stubs is taken off PATH. No test reaches the network or touches
the real home.
"""

from pathlib import Path

import pytest

from conftest import HomeEnv
from skillm.backend import fsutil as fsutil_api
from skillm.backend import git as git_api
from skillm.backend import tools as tools_api
from skillm.backend import update as update_api

# --- Repo rule 4: programs by absolute path ---


@pytest.fixture
def no_tools(bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch) -> HomeEnv:
    """PATH holds the stub folder only: no git."""
    monkeypatch.setenv("PATH", str(bare_home.bin_dir))
    assert tools_api.find_tool("git") is None
    return bare_home


class TestToolsByAbsolutePath:
    def test_a_missing_git_is_an_error_not_a_crash(self, no_tools: HomeEnv, tmp_path: Path) -> None:
        ok, error = git_api.fetch_git_clone("https://example.com/r.git", tmp_path / "t")
        assert not ok and error == "git was not found in PATH"
        ok, error = update_api.fetch_git_update(tmp_path)
        assert not ok and error == "git was not found in PATH"
        with pytest.raises(fsutil_api.CopyError, match="git was not found"):
            git_api._git_args(tmp_path, "status")
