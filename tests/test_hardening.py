"""Slice 19: programs by absolute path and the shebang (repo rule 4).

Every program but the stubs is taken off PATH. No test reaches the network or touches
the real home.
"""

import os
import subprocess
from pathlib import Path

import pytest
import skillm
from conftest import SKILLM, HomeEnv


# --- Repo rule 4: programs by absolute path ---


@pytest.fixture
def no_tools(bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch) -> HomeEnv:
    """PATH holds the stub folder only: no curl and no git."""
    monkeypatch.setenv("PATH", str(bare_home.bin_dir))
    assert skillm.find_tool("curl") is None and skillm.find_tool("git") is None
    return bare_home


class TestToolsByAbsolutePath:
    def test_a_missing_curl_is_an_error_not_a_crash(
        self, no_tools: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            skillm, "check_download_host", lambda url: (["93.1.2.3"], "")
        )
        text, error = skillm.fetch_url_text("https://example.com/a.md")
        assert text is None and error == "curl was not found in PATH"
        assert skillm._add_url("https://example.com/a.md") == 1

    def test_curl_runs_by_its_absolute_path(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub = bare_home.bin_dir / "curl"
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
        monkeypatch.setattr(
            skillm, "check_download_host", lambda url: (["93.1.2.3"], "")
        )
        seen: list[list[str]] = []

        def fake_run(
            cmd: list[str], **kw: object
        ) -> subprocess.CompletedProcess[bytes]:
            seen.append(cmd)
            return subprocess.CompletedProcess(
                cmd, 0, b"---\nname: s\n---\n", b"\nSKILLM-STATUS 200 \n"
            )

        monkeypatch.setattr(subprocess, "run", fake_run)
        assert skillm.fetch_url_text("https://example.com/a.md")[1] == ""
        assert seen[0][0] == str(stub) and os.path.isabs(seen[0][0])

    def test_a_missing_git_is_an_error_not_a_crash(
        self, no_tools: HomeEnv, tmp_path: Path
    ) -> None:
        ok, error = skillm.fetch_git_clone("https://example.com/r.git", tmp_path / "t")
        assert not ok and error == "git was not found in PATH"
        ok, error = skillm.fetch_git_update(tmp_path)
        assert not ok and error == "git was not found in PATH"
        with pytest.raises(skillm.CopyError, match="git was not found"):
            skillm._git_args(tmp_path, "status")


# --- The shebang ---


def test_the_shebang_names_python3() -> None:
    first = Path(SKILLM).read_text(encoding="utf-8").splitlines()[0]
    assert first == "#!/usr/bin/env python3"
