"""Slice 19: a self-looping link in an install folder is skipped by the scans.

Python 3.12 raises on `Path.resolve()` of such a link and 3.14 does not, so one test runs
the dashboard under 3.12 when an interpreter is at hand (`python3.12` on PATH, or the one
named by SKILLM_TEST_PYTHON312). No test touches the real home.
"""

import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
import seam
from conftest import HomeEnv
from test_dashboard import Client, cli, running

PYTHON_312 = os.environ.get("SKILLM_TEST_PYTHON312") or shutil.which("python3.12")


@pytest.fixture
def served(spec_home: HomeEnv) -> Iterator[Client]:
    with running() as client:
        yield client


# --- A self-looping link in an install folder ---


def loop_link(folder: Path, name: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    link = folder / name
    link.symlink_to(name)  # a link to itself
    return link


class TestSelfLoopingLink:
    def test_the_scan_skips_a_self_looping_link(self, spec_home: HomeEnv) -> None:
        cli(spec_home, "install", "alpha")
        loop_link(spec_home.home / ".claude" / "skills", "spin")
        loop_link(spec_home.home / ".agents" / "skills", "spin2")
        loop_link(spec_home.home / ".codex" / "skills", "spin3")
        done = spec_home.run("dashboard", "--json")
        assert done.returncode == 0, done.stderr
        names = [r["name"] for r in json.loads(done.stdout)["rows"]]
        assert "alpha" in names and not [n for n in names if n.startswith("spin")]

    def test_the_server_rows_skip_it_too(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        cli(spec_home, "install", "alpha")
        loop_link(spec_home.home / ".claude" / "skills", "spin")
        assert "alpha" in served.rows() and "spin" not in served.rows()

    def test_doctor_reports_it_as_a_broken_link(self, spec_home: HomeEnv) -> None:
        loop_link(spec_home.home / ".claude" / "skills", "spin")
        done = spec_home.run("doctor")
        assert done.returncode != 0
        assert "spin" in done.stdout + done.stderr

    @pytest.mark.skipif(PYTHON_312 is None, reason="no Python 3.12 to run it under")
    def test_the_dashboard_json_runs_under_python_3_12(
        self, spec_home: HomeEnv
    ) -> None:
        # 3.12 raises on `Path.resolve()` of such a link; 3.14 does not
        loop_link(spec_home.home / ".claude" / "skills", "spin")
        done = subprocess.run(
            [str(PYTHON_312), *seam.CLI[1:], "dashboard", "--json"],
            env=spec_home.env,
            cwd=spec_home.home,
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        assert json.loads(done.stdout)["rows"] == []
