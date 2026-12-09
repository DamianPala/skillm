"""Slice 19: programs by absolute path (repo rule 4).

Every program but the stubs is taken off PATH. No test reaches the network or touches
the real home.
"""

from pathlib import Path

import pytest

from conftest import HomeEnv
from seam import skillm

# --- Repo rule 4: programs by absolute path ---


@pytest.fixture
def no_tools(bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch) -> HomeEnv:
    """PATH holds the stub folder only: no git."""
    monkeypatch.setenv("PATH", str(bare_home.bin_dir))
    assert skillm.find_tool("git") is None
    return bare_home


class TestToolsByAbsolutePath:
    def test_a_missing_git_is_an_error_not_a_crash(self, no_tools: HomeEnv, tmp_path: Path) -> None:
        ok, error = skillm.fetch_git_clone("https://example.com/r.git", tmp_path / "t")
        assert not ok and error == "git was not found in PATH"
        ok, error = skillm.fetch_git_update(tmp_path)
        assert not ok and error == "git was not found in PATH"
        with pytest.raises(skillm.CopyError, match="git was not found"):
            skillm._git_args(tmp_path, "status")
