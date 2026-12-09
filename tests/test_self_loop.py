"""Slice 19: a self-looping link in an install folder is skipped by the scans.

Python 3.12 raises on `Path.resolve()` of such a link and 3.14 does not, so one test runs
the installed CLI in a Python 3.12 environment prepared by uv. Set
SKILLM_TEST_PYTHON312 to select the interpreter explicitly.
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


@pytest.fixture(scope="session")
def python_312(tmp_path_factory: pytest.TempPathFactory) -> Path:
    uv = shutil.which("uv")
    assert uv is not None, "uv is required to prepare the Python 3.12 environment"
    offline_uv = [uv, "--offline", "--no-config", "--no-python-downloads"]
    interpreter = os.environ.get("SKILLM_TEST_PYTHON312")
    if interpreter is None:
        found = subprocess.run(
            [*offline_uv, "python", "find", "--no-project", "3.12"],
            capture_output=True,
            text=True,
            check=False,
        )
        if found.returncode and "No interpreter found" in found.stderr:
            pytest.skip("no Python 3.12 interpreter available offline")
        assert found.returncode == 0, found.stderr
        interpreter = found.stdout.strip()

    venv = tmp_path_factory.mktemp("python312") / "venv"
    subprocess.run(
        [*offline_uv, "venv", "--python", interpreter, str(venv)],
        check=True,
        capture_output=True,
    )
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    subprocess.run(
        [*offline_uv, "pip", "install", "--python", str(python), str(seam.ROOT)],
        check=True,
        capture_output=True,
    )
    return python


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
    def test_install_replaces_a_self_looping_destination(self, spec_home: HomeEnv) -> None:
        """R7/R8: replace a self-looping destination and retain the old-link note."""
        destination = loop_link(spec_home.home / ".claude" / "skills", "alpha")
        done = spec_home.run("install", "alpha")
        assert done.returncode == 0, done.stderr
        link = next(
            link
            for link in json.loads(done.stdout)["skills"][0]["links"]
            if link["folder"] == str(destination.parent)
        )
        assert link["status"] == "replaced"
        assert "was a link to" in link["message"]
        assert destination.is_dir()

    def test_the_scan_skips_a_self_looping_link(self, spec_home: HomeEnv) -> None:
        cli(spec_home, "install", "alpha")
        loop_link(spec_home.home / ".claude" / "skills", "spin")
        loop_link(spec_home.home / ".agents" / "skills", "spin2")
        loop_link(spec_home.home / ".codex" / "skills", "spin3")
        done = spec_home.run("dashboard", "--json")
        assert done.returncode == 0, done.stderr
        names = [r["name"] for r in json.loads(done.stdout)["rows"]]
        assert "alpha" in names and not [n for n in names if n.startswith("spin")]

    def test_the_server_rows_skip_it_too(self, served: Client, spec_home: HomeEnv) -> None:
        cli(spec_home, "install", "alpha")
        loop_link(spec_home.home / ".claude" / "skills", "spin")
        assert "alpha" in served.rows() and "spin" not in served.rows()

    def test_doctor_reports_it_as_a_broken_link(self, spec_home: HomeEnv) -> None:
        loop_link(spec_home.home / ".claude" / "skills", "spin")
        done = spec_home.run("doctor")
        assert done.returncode != 0
        assert "spin" in done.stdout + done.stderr

    def test_the_dashboard_json_runs_under_python_3_12(
        self, python_312: Path, spec_home: HomeEnv
    ) -> None:
        # 3.12 raises on `Path.resolve()` of such a link; 3.14 does not
        loop_link(spec_home.home / ".claude" / "skills", "spin")
        done = subprocess.run(
            [str(python_312), "-I", "-m", "skillm", "dashboard", "--json"],
            env=spec_home.env,
            cwd=spec_home.home,
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        assert json.loads(done.stdout)["rows"] == []
        version = subprocess.check_output([str(python_312), "--version"], text=True)
        assert version.startswith("Python 3.12.")

    def test_install_replaces_a_self_looping_link_under_python_3_12(
        self, python_312: Path, spec_home: HomeEnv
    ) -> None:
        """R7/R8: Python 3.12 handles a self-loop like the current interpreter."""
        destination = loop_link(spec_home.home / ".claude" / "skills", "alpha")
        done = subprocess.run(
            [str(python_312), "-I", "-m", "skillm", "install", "alpha"],
            env=spec_home.env,
            cwd=spec_home.home,
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        link = next(
            link
            for link in json.loads(done.stdout)["skills"][0]["links"]
            if link["folder"] == str(destination.parent)
        )
        assert link["status"] == "replaced"
        assert "was a link to" in link["message"]
        assert destination.is_dir()

    def test_a_loop_behind_a_linked_folder_names_its_real_path_under_python_3_12(
        self, python_312: Path, spec_home: HomeEnv
    ) -> None:
        """R7/R8: the note names the loop's real path, as Python 3.13+ resolves it."""
        dotfiles = spec_home.home / "dotfiles"
        (spec_home.home / ".claude").rename(dotfiles)
        (spec_home.home / ".claude").symlink_to(dotfiles)
        loop_link(dotfiles / "skills", "alpha")
        done = subprocess.run(
            [str(python_312), "-I", "-m", "skillm", "install", "alpha"],
            env=spec_home.env,
            cwd=spec_home.home,
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        messages = [link.get("message") for link in json.loads(done.stdout)["skills"][0]["links"]]
        assert "was a link to ~/dotfiles/skills/alpha" in messages
