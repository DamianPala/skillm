"""Slice 17: an own skill linked from outside the sources folder stays known (R52, D108).

`customs` is linked into the install folders from a folder skillm has no link to.
`uninstall`, `apply` to `library` and the dashboard's move to `library` each link that
folder into the sources folder first; a name taken in the sources folder refuses all
three and changes nothing.
"""

import json
import os
from pathlib import Path
from typing import Any

import pytest
import skillm
from conftest import HomeEnv, write_skill
from test_dashboard import Client, running


@pytest.fixture
def served(spec_home: HomeEnv) -> Any:
    with running() as client:
        yield client


def elsewhere(env: HomeEnv, name: str = "customs") -> Path:
    """An own skill in a project folder, outside the sources folder."""
    return write_skill(env.home / "work" / name / "skill" / name, name, "Intake gate")


def link_in(env: HomeEnv, folder: Path, name: str = "customs") -> list[Path]:
    links = []
    for root in (env.home / ".claude" / "skills", env.home / ".agents" / "skills"):
        root.mkdir(parents=True, exist_ok=True)
        os.symlink(folder, root / name)
        links.append(root / name)
    return links


def sources_link(env: HomeEnv, name: str = "customs") -> Path:
    return env.sources / name


def action_lines(env: HomeEnv) -> list[dict[str, str]]:
    log_file = env.skillm_dir / "actions.jsonl"
    if not log_file.is_file():
        return []
    return [json.loads(line) for line in log_file.read_text().splitlines()]


def decisions_file(env: HomeEnv, tier: str) -> str:
    path = env.scratch / "decisions.json"
    path.write_text(json.dumps({"skills": {"customs": {"decision": tier}}}))
    return str(path)


def is_kept(env: HomeEnv, folder: Path) -> bool:
    link = sources_link(env)
    return link.is_symlink() and os.path.realpath(link) == os.path.realpath(folder)


class TestUninstall:
    def test_the_last_link_to_an_outside_own_skill_is_kept_in_sources_r52(
        self, spec_home: HomeEnv
    ) -> None:
        folder = elsewhere(spec_home)
        links = link_in(spec_home, folder)
        done = spec_home.run("uninstall", "customs")
        assert done.returncode == 0, done.stderr
        data = json.loads(done.stdout)["skills"][0]
        assert data["kept_links"] == [str(sources_link(spec_home))]
        assert "so skillm keeps the skill" in data["notes"][0]
        assert is_kept(spec_home, folder)
        assert not any(os.path.lexists(link) for link in links)
        listed = json.loads(spec_home.run("list").stdout)
        assert "customs" in json.dumps(listed)
        again = spec_home.run("install", "customs")  # it can be installed again
        assert again.returncode == 0, again.stderr
        assert all(os.path.lexists(link) for link in links)

    def test_a_name_taken_in_sources_refuses_and_changes_nothing_r52(
        self, spec_home: HomeEnv
    ) -> None:
        folder = elsewhere(spec_home)
        links = link_in(spec_home, folder)
        write_skill(sources_link(spec_home), "customs", "Another customs")
        done = spec_home.run("uninstall", "customs")
        assert done.returncode == 1
        assert "already exists" in done.stderr and "Nothing was changed" in done.stderr
        assert "--force" not in done.stderr  # uninstall has no --force
        assert all(os.path.lexists(link) for link in links)
        assert not sources_link(spec_home).is_symlink()
        assert [a for a in action_lines(spec_home) if a["action"] == "uninstall"] == []

    def test_a_skill_already_in_sources_is_left_alone_r52(
        self, spec_home: HomeEnv
    ) -> None:
        link_in(spec_home, spec_home.sources / "gamma", "gamma")
        done = spec_home.run("uninstall", "gamma")
        assert done.returncode == 0, done.stderr
        assert "kept_links" not in json.loads(done.stdout)["skills"][0]
        assert not (spec_home.sources / "gamma").is_symlink()

    def test_a_project_uninstall_leaves_the_global_link_and_keeps_nothing_r52(
        self, spec_home: HomeEnv
    ) -> None:
        folder = elsewhere(spec_home)
        links = link_in(spec_home, folder)
        project = spec_home.home / "proj"
        (project / ".git").mkdir(parents=True)
        (project / ".claude" / "skills").mkdir(parents=True)
        os.symlink(folder, project / ".claude" / "skills" / "customs")
        done = spec_home.run("uninstall", "customs", "--project", cwd=project)
        assert done.returncode == 0, done.stderr
        assert "kept_links" not in json.loads(done.stdout)["skills"][0]
        assert all(os.path.lexists(link) for link in links)  # a link stays
        assert not sources_link(spec_home).exists()

    def test_a_global_uninstall_keeps_nothing_while_a_project_link_stays_r52(
        self, spec_home: HomeEnv
    ) -> None:
        folder = elsewhere(spec_home)
        links = link_in(spec_home, folder)
        project = spec_home.home / "proj"
        (project / ".git").mkdir(parents=True)
        (project / ".claude" / "skills").mkdir(parents=True)
        stays = project / ".claude" / "skills" / "customs"
        os.symlink(folder, stays)
        done = spec_home.run("uninstall", "customs", cwd=project)
        assert done.returncode == 0, done.stderr
        assert "kept_links" not in json.loads(done.stdout)["skills"][0]
        assert not sources_link(spec_home).exists()
        assert stays.is_symlink() and not any(os.path.lexists(x) for x in links)
        last = spec_home.run("uninstall", "customs", "--project", cwd=project)
        assert last.returncode == 0, last.stderr  # the last link skillm knows of
        assert is_kept(spec_home, folder)

    def test_a_project_link_in_the_action_log_counts_too_r52(
        self, spec_home: HomeEnv
    ) -> None:
        folder = elsewhere(spec_home)
        link_in(spec_home, folder)
        project = spec_home.home / "proj"
        (project / ".git").mkdir(parents=True)
        (project / ".claude" / "skills").mkdir(parents=True)
        os.symlink(folder, project / ".claude" / "skills" / "customs")
        log_file = spec_home.skillm_dir / "actions.jsonl"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        record = {"action": "install", "skill": "customs"}
        record["folder"] = str(project / ".claude" / "skills")
        log_file.write_text(json.dumps(record) + "\n")
        done = spec_home.run("uninstall", "customs")  # from the home, not the project
        assert done.returncode == 0, done.stderr
        assert "kept_links" not in json.loads(done.stdout)["skills"][0]
        assert not sources_link(spec_home).exists()

    def test_a_dry_run_says_it_would_link_and_writes_nothing_r52(
        self, spec_home: HomeEnv
    ) -> None:
        folder = elsewhere(spec_home)
        links = link_in(spec_home, folder)
        done = spec_home.run("uninstall", "customs", "--dry-run")
        assert done.returncode == 0, done.stderr
        assert "would link" in json.loads(done.stdout)["skills"][0]["notes"][0]
        assert not sources_link(spec_home).exists()
        assert all(os.path.lexists(link) for link in links)


class TestApply:
    def test_a_library_decision_keeps_the_skill_in_sources_r52(
        self, spec_home: HomeEnv
    ) -> None:
        folder = elsewhere(spec_home)
        links = link_in(spec_home, folder)
        done = spec_home.run("apply", decisions_file(spec_home, "library"), "--go")
        assert done.returncode == 0, done.stderr
        assert is_kept(spec_home, folder)
        assert not any(os.path.lexists(link) for link in links)
        assert (
            "kept_links" in done.stdout and str(sources_link(spec_home)) in done.stdout
        )

    def test_the_plan_names_the_link_it_will_add_r52(self, spec_home: HomeEnv) -> None:
        folder = elsewhere(spec_home)
        link_in(spec_home, folder)
        plan = spec_home.run("apply", decisions_file(spec_home, "library"))
        assert plan.returncode == 0, plan.stderr
        assert "would link" in plan.stdout and "sources/customs" in plan.stdout
        assert not sources_link(spec_home).exists()

    def test_a_name_clash_refuses_the_decision_and_changes_nothing_r52(
        self, spec_home: HomeEnv
    ) -> None:
        folder = elsewhere(spec_home)
        links = link_in(spec_home, folder)
        write_skill(sources_link(spec_home), "customs", "Another customs")
        done = spec_home.run("apply", decisions_file(spec_home, "library"), "--go")
        assert done.returncode == 1
        assert "Nothing was changed" in done.stdout + done.stderr
        assert all(os.path.lexists(link) for link in links)


class TestDashboard:
    def test_a_move_to_library_keeps_the_skill_and_names_the_link_r52(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        folder = elsewhere(spec_home)
        links = link_in(spec_home, folder)
        assert served.rows()["customs"]["tier"] == "installed"
        result = served.change("customs", "library")
        assert result["status"] == "done", result
        assert str(sources_link(spec_home)) in result["kept_links"]
        assert "so skillm keeps it" in result["message"]
        assert any("an undo leaves that link" in n for n in result["notes"])
        assert is_kept(spec_home, folder)
        assert not any(os.path.lexists(link) for link in links)
        listed = {r["name"]: r for r in served.get("/api/skills")["skills"]}
        assert listed["customs"]["tier"] == "library"

    def test_an_undo_reverses_the_uninstall_and_leaves_the_sources_link_r52(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        folder = elsewhere(spec_home)
        links = link_in(spec_home, folder)
        served.rows()
        result = served.change("customs", "library")
        assert result["undo"] is not None
        status, back = served.post("/api/change", result["undo"])
        assert status == 200 and back["status"] == "done", back
        assert all(os.path.lexists(link) for link in links)
        assert is_kept(spec_home, folder)

    def test_a_name_clash_is_shown_and_nothing_changes_r52(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        folder = elsewhere(spec_home)
        links = link_in(spec_home, folder)
        write_skill(sources_link(spec_home), "customs", "Another customs")
        served.rows()
        result = served.change("customs", "library")
        assert result["status"] == "failed"
        assert "already exists" in result["message"]
        assert "Nothing was changed" in result["message"]
        assert all(os.path.lexists(link) for link in links)
        assert not sources_link(spec_home).is_symlink()


def test_the_helper_names_only_orphaned_own_folders_r52(spec_home: HomeEnv) -> None:
    folder = elsewhere(spec_home)
    links = link_in(spec_home, folder)
    assert skillm.own_folders_to_keep("customs", links) == [
        Path(os.path.realpath(folder))
    ]
    assert skillm.own_folders_to_keep("customs", links[:1]) == []  # one link stays
