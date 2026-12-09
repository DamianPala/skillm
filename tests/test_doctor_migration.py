"""Slice 14: the doctor checks the owner's R48 migration showed (R22, R35, R44).

A library skill linked straight into its clone (the prototype layout, kept by the
repoint of R48) is a `clone_link` problem, and a working link to a folder with no
`SKILL.md` is a `not_a_skill` note. `list`, `info`, `path` and the Skills tab agree
on such a skill. Everything runs in the fake home.
"""

import json
import os
from pathlib import Path
from typing import Any

import pytest

from conftest import HomeEnv, _git, write_skill
from seam import skillm
from skillm.backend import discovery, migration, reports, shelf_state, shelves
from skillm.backend import doctor as skillm_doctor
from skillm.commands import actions
from skillm.core import errors
from skillm.dashboard import skills_tab


@pytest.fixture(autouse=True)
def _cwd_in_home(bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(bare_home.home)


def _link(target: Path, folder: Path, name: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    entry = folder / name
    entry.symlink_to(target, target_is_directory=True)
    return entry


def _doctor(env: HomeEnv, cwd: Path | None = None) -> tuple[int, dict]:
    result = env.run("doctor", "--json", cwd=cwd)
    return result.returncode, json.loads(result.stdout)


def _items(doc: dict, code: str) -> list[dict]:
    return [i for i in doc["checks"] if i["code"] == code]


def _clone_link_delta(env: HomeEnv) -> Path:
    return _link(env.library / "lib" / "delta", env.home / ".agents" / "skills", "delta")


class TestCloneLink:
    def test_a_link_into_a_clone_is_a_problem_with_the_install_fix(self, spec_home: HomeEnv):
        entry = _clone_link_delta(spec_home)
        code, doc = _doctor(spec_home)
        (item,) = _items(doc, "clone_link")
        assert code == 1 and item["severity"] == "problem"
        assert item["group"] == "links" and item["skill"] == "delta"
        assert item["folder"] == str(entry)
        assert item["fix"] == ["skillm", "install", "delta"]
        assert "owner's yes" in item["message"] and "scan" in item["message"]
        assert "not_a_skill" not in {i["code"] for i in doc["checks"]}

    def test_the_text_form_names_the_skill_the_folder_and_the_fix(
        self, spec_home: HomeEnv, capsys: pytest.CaptureFixture[str]
    ):
        _clone_link_delta(spec_home)
        assert actions.cmd_doctor() == 1
        out = capsys.readouterr().out
        assert "[links] clone link: global" in out and "skills/delta" in out
        assert "fix: skillm install delta" in out

    def test_a_link_in_the_claude_folder_and_in_the_project_are_found(self, spec_home: HomeEnv):
        clone = spec_home.library / "lib" / "delta"
        _link(clone, spec_home.home / ".claude" / "skills", "delta")
        root = spec_home.home / "proj"
        (root / ".git").mkdir(parents=True)
        _link(clone, root / ".claude" / "skills", "delta")
        _code, doc = _doctor(spec_home, cwd=root)
        fixes = sorted(tuple(i["fix"]) for i in _items(doc, "clone_link"))
        assert fixes == [
            ("skillm", "install", "--project", "delta"),
            ("skillm", "install", "delta"),
        ]

    def test_a_shared_name_gets_the_from_flag(self, spec_home: HomeEnv):
        _link(
            spec_home.library / "lib" / "beta",
            spec_home.home / ".agents" / "skills",
            "beta",
        )
        (item,) = _items(_doctor(spec_home)[1], "clone_link")
        assert item["fix"] == ["skillm", "install", "--from=lib", "beta"]

    def test_a_shelf_link_into_a_clone_is_fixed_by_shelving(self, spec_home: HomeEnv):
        folder = spec_home.library / "lib" / "delta"
        shelf_state.save_shelf_state(
            shelf_state.ShelfState({"delta": shelf_state.ShelfEntry("delta", str(folder), "misc")})
        )
        _link(folder, spec_home.skillm_dir / "shelf", "delta")
        (item,) = _items(_doctor(spec_home)[1], "clone_link")
        assert item["fix"] == ["skillm", "shelve", "delta", "--shelf", "misc"]
        assert "shelf" in item["message"]

    def test_a_link_to_the_vetted_copy_is_fine(self, spec_home: HomeEnv):
        lib = spec_home.library / "lib"
        write_skill(lib / "zeta", "zeta", "Library skill zeta")
        _git(lib, "add", "-A")
        _git(lib, "commit", "-q", "-m", "zeta")
        result = spec_home.run("install", "zeta", "--yes")
        assert result.returncode == 0, result.stderr
        code, doc = _doctor(spec_home)
        assert code == 0 and not _items(doc, "clone_link")
        rows = json.loads(spec_home.run("list", "--json").stdout)["skills"]
        assert [r["link"] for r in rows if r["name"] == "zeta"] == [None]

    def test_a_link_to_an_own_skill_is_fine(self, spec_home: HomeEnv):
        assert spec_home.run("install", "alpha").returncode == 0
        assert not _items(_doctor(spec_home)[1], "clone_link")

    def test_a_clone_link_to_a_folder_without_skill_md_is_not_a_clone_link(
        self, spec_home: HomeEnv
    ):
        scripts = spec_home.library / "lib" / "delta" / "scripts"
        scripts.mkdir()
        _link(scripts, spec_home.home / ".agents" / "skills", "scripts")
        doc = _doctor(spec_home)[1]
        assert not _items(doc, "clone_link") and len(_items(doc, "not_a_skill")) == 1

    def test_the_health_tab_has_the_same_item_and_no_control(self, spec_home: HomeEnv):
        _clone_link_delta(spec_home)
        health: dict[str, Any] = dict(skills_tab.health_document())
        doctor = skillm_doctor.doctor_document(skillm_doctor.doctor_items())
        assert health["checks"] == doctor["checks"]
        at = [i["code"] for i in health["checks"]].index("clone_link")
        assert health["controls"][at] is None
        assert health["fix_texts"][at] == "skillm install delta"


class TestCloneLinkInReports:
    def _row(self, env: HomeEnv, *args: str) -> dict:
        doc = json.loads(env.run(*args, "--json").stdout)
        return next(r for r in doc["skills"] if r["name"] == "delta")

    def test_list_info_and_the_skills_tab_mark_the_row(self, spec_home: HomeEnv):
        _clone_link_delta(spec_home)
        row = self._row(spec_home, "list")
        assert row["tier"] == "installed" and row["link"] == "clone"
        installed = self._row(spec_home, "list", "--installed")
        assert installed["link"] == "clone"
        info = json.loads(spec_home.run("info", "delta", "--json").stdout)
        assert info["skill"]["link"] == "clone"
        tab_doc: dict[str, Any] = dict(reports.skills_document())
        tab = next(r for r in tab_doc["skills"] if r["name"] == "delta")
        assert tab["link"] == "clone"

    def test_other_rows_have_no_link(self, spec_home: HomeEnv):
        _clone_link_delta(spec_home)
        spec_home.run("install", "alpha")
        doc = json.loads(spec_home.run("list", "--json").stdout)
        assert all(r["link"] is None for r in doc["skills"] if r["name"] != "delta")

    def test_a_shelved_clone_link_is_marked(self, spec_home: HomeEnv):
        folder = spec_home.library / "lib" / "delta"
        shelf_state.save_shelf_state(
            shelf_state.ShelfState({"delta": shelf_state.ShelfEntry("delta", str(folder), "misc")})
        )
        assert self._row(spec_home, "list")["link"] == "clone"
        assert self._row(spec_home, "list", "--installed")["link"] == "clone"

    def test_text_forms_say_so(self, spec_home: HomeEnv, capsys: pytest.CaptureFixture[str]):
        _clone_link_delta(spec_home)
        actions.cmd_list(query=None, installed=False)
        assert "linked to its clone" in capsys.readouterr().out
        actions.cmd_list(query=None, installed=True)
        assert "clone link" in capsys.readouterr().out
        actions.cmd_info(skill="delta", from_repo=None)
        assert "linked to its clone" in capsys.readouterr().out

    def test_path_refuses_and_names_the_link_and_the_fix(self, spec_home: HomeEnv):
        _clone_link_delta(spec_home)
        result = spec_home.run("path", "delta", "--json")
        assert result.returncode != 0 and result.stdout.strip() == ""
        err = json.loads(result.stderr.strip().splitlines()[-1])["error"]
        assert "linked to its library clone" in err["message"]
        assert "neither installed nor shelved" not in err["message"]
        assert "skillm install delta" in err["message"]
        assert "owner's yes" in (err.get("hint") or "")

    def test_path_of_an_unlinked_library_skill_keeps_its_message(self, spec_home: HomeEnv):
        result = spec_home.run("path", "delta", "--json")
        err = json.loads(result.stderr.strip().splitlines()[-1])["error"]
        assert "neither installed nor shelved" in err["message"]


class TestNotASkill:
    def test_a_link_to_a_folder_without_skill_md_is_a_note(self, spec_home: HomeEnv):
        scripts = spec_home.library / "lib" / "helpers" / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "run.py").write_text("print(1)\n")
        entry = _link(scripts.parent, spec_home.home / ".claude" / "skills", "helpers")
        code, doc = _doctor(spec_home)
        (item,) = _items(doc, "not_a_skill")
        assert code == 0 and item["severity"] == "note" and item["group"] == "links"
        assert item["skill"] == "helpers" and item["folder"] == str(entry)
        assert item["fix"] == ["skillm", "uninstall", "helpers"]
        assert "no SKILL.md" in item["message"] or "without SKILL.md" in item["message"]

    def test_it_is_in_the_text_form(self, spec_home: HomeEnv, capsys: pytest.CaptureFixture[str]):
        plain = spec_home.home / "plain"
        plain.mkdir()
        _link(plain, spec_home.home / ".agents" / "skills", "plain")
        assert actions.cmd_doctor() == 0
        assert "[links] not a skill" in capsys.readouterr().out

    def test_claude_code_own_real_folders_are_not_flagged(self, spec_home: HomeEnv):
        skills = spec_home.home / ".claude" / "skills"
        uuid = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
        (skills / "synced" / f"{uuid}_{uuid}").mkdir(parents=True)
        (skills / "tmp-folder").mkdir()
        (skills / "notes.txt").write_text("not a skill")
        code, doc = _doctor(spec_home)
        assert code == 0 and not _items(doc, "not_a_skill")

    def test_a_valid_skill_link_is_not_flagged(self, spec_home: HomeEnv):
        assert spec_home.run("install", "alpha").returncode == 0
        assert not _items(_doctor(spec_home)[1], "not_a_skill")

    def test_a_broken_link_stays_a_broken_link(self, spec_home: HomeEnv):
        _link(spec_home.home / "nowhere", spec_home.home / ".agents" / "skills", "gone")
        doc = _doctor(spec_home)[1]
        assert {i["code"] for i in doc["checks"]} >= {"broken_link"}
        assert not _items(doc, "not_a_skill")


class TestMigrationThenDoctor:
    def test_a_clone_link_survives_the_migration_and_doctor_names_it(self, bare_home: HomeEnv):
        old = bare_home.home / ".agents" / "_library"
        write_skill(old / "lib" / "delta", "delta", "old delta")
        entry = _link(old / "lib" / "delta", bare_home.home / ".agents" / "skills", "delta")
        (bare_home.home / ".claude").mkdir()
        assert migration.migrate_old_layout() == 0
        assert os.readlink(entry) == str(bare_home.library / "lib" / "delta")
        assert not old.exists()
        code, doc = _doctor(bare_home)
        (item,) = _items(doc, "clone_link")
        assert code == 1 and item["fix"] == ["skillm", "install", "delta"]
        rows = json.loads(bare_home.run("list", "--json").stdout)["skills"]
        assert [r["link"] for r in rows if r["name"] == "delta"] == ["clone"]


def _add_zeta(env: HomeEnv) -> Path:
    """A library skill both stub scanners pass, as a clone folder."""
    lib = env.library / "lib"
    write_skill(lib / "zeta", "zeta", "Library skill zeta")
    _git(lib, "add", "-A")
    _git(lib, "commit", "-q", "-m", "zeta")
    return lib / "zeta"


def _shelved_in_clone(env: HomeEnv, clone_folder: Path) -> Path:
    """The prototype layout after R48: the shelf entry and its link point at the clone."""
    shelf_state.save_shelf_state(
        shelf_state.ShelfState({"zeta": shelf_state.ShelfEntry("zeta", str(clone_folder), "misc")})
    )
    return _link(clone_folder, env.skillm_dir / "shelf", "zeta")


class TestTheFixesRepairTheLink:
    """R11b, R22, R35: the command `doctor` names replaces the clone link."""

    def _fix_argv(self, env: HomeEnv) -> list[str]:
        code, doc = _doctor(env)
        (item,) = _items(doc, "clone_link")
        assert code == 1
        return item["fix"][1:]

    def test_the_install_fix_points_the_link_at_the_vetted_copy(self, spec_home: HomeEnv):
        clone_folder = _add_zeta(spec_home)
        entry = _link(clone_folder, spec_home.home / ".agents" / "skills", "zeta")
        result = spec_home.run(*self._fix_argv(spec_home), "--yes")
        assert result.returncode == 0, result.stderr
        assert os.path.realpath(entry) == str(
            (spec_home.skillm_dir / "vetted" / "lib" / "zeta").resolve()
        )
        code, doc = _doctor(spec_home)
        assert code == 0 and not _items(doc, "clone_link")

    def test_the_shelve_fix_repoints_the_shelf_and_keeps_the_topic(self, spec_home: HomeEnv):
        shelf_link = _shelved_in_clone(spec_home, _add_zeta(spec_home))
        argv = self._fix_argv(spec_home)
        assert argv == ["shelve", "zeta", "--shelf", "misc"]
        result = spec_home.run(*argv, "--yes")
        assert result.returncode == 0, result.stderr
        vetted = (spec_home.skillm_dir / "vetted" / "lib" / "zeta").resolve()
        assert os.path.realpath(shelf_link) == str(vetted)
        state = shelf_state.load_shelf_state()
        assert isinstance(state, shelf_state.ShelfState)
        assert state.entries["zeta"].topic == "misc"
        assert os.path.realpath(state.entries["zeta"].folder) == str(vetted)
        code, doc = _doctor(spec_home)
        assert code == 0 and not _items(doc, "clone_link")

    def test_install_takes_a_clone_shelved_skill_off_its_shelf(self, spec_home: HomeEnv):
        _shelved_in_clone(spec_home, _add_zeta(spec_home))
        result = spec_home.run("install", "zeta", "--yes")
        assert result.returncode == 0, result.stderr
        state = shelf_state.load_shelf_state()
        assert isinstance(state, shelf_state.ShelfState)
        assert "zeta" not in state.entries

    def test_another_folder_still_clashes_with_a_shelf_entry(self, spec_home: HomeEnv):
        """The R11b clash stays for a folder that is no vetted copy of the same skill."""
        _add_zeta(spec_home)
        other = write_skill(spec_home.sources / "zeta", "zeta", "Own zeta")
        shelf_state.save_shelf_state(
            shelf_state.ShelfState({"zeta": shelf_state.ShelfEntry("zeta", str(other), "misc")})
        )
        state = shelf_state.load_shelf_state()
        assert isinstance(state, shelf_state.ShelfState), state
        error = shelves._folder_clash(
            state.entries["zeta"],
            "zeta",
            spec_home.skillm_dir / "vetted" / "lib" / "zeta",
        )
        assert error is not None and error.kind == errors.KIND_CONFLICT

    def test_a_vetted_copy_from_another_clone_still_clashes(self, spec_home: HomeEnv):
        """R11b: only the vetted copy from the entry's own clone counts as its folder."""
        entry = shelf_state.ShelfEntry("zeta", str(_add_zeta(spec_home)), "misc")
        other = spec_home.skillm_dir / "vetted" / "other" / "zeta"
        assert shelves._folder_clash(entry, "zeta", other) is not None

    def test_a_refused_scan_leaves_the_clone_entry_and_its_link(self, spec_home: HomeEnv):
        """R10, R35: the scan gate runs before the shelf entry or its link moves."""
        clone_folder = (spec_home.library / "lib" / "delta").resolve()
        shelf_state.save_shelf_state(
            shelf_state.ShelfState(
                {"delta": shelf_state.ShelfEntry("delta", str(clone_folder), "misc")}
            )
        )
        link = _link(clone_folder, spec_home.skillm_dir / "shelf", "delta")
        result = spec_home.run("shelve", "delta", "--shelf", "misc", "--yes")
        assert result.returncode != 0  # the stub rule scanner refuses delta
        state = shelf_state.load_shelf_state()
        assert isinstance(state, shelf_state.ShelfState)
        assert os.path.realpath(state.entries["delta"].folder) == str(clone_folder)
        assert os.path.realpath(link) == str(clone_folder)

    def test_path_names_the_shelve_command_for_a_shelf_clone_link(self, spec_home: HomeEnv):
        _shelved_in_clone(spec_home, _add_zeta(spec_home))
        result = spec_home.run("path", "zeta", "--json")
        err = json.loads(result.stderr.strip().splitlines()[-1])["error"]
        assert result.returncode != 0
        assert "skillm shelve zeta --shelf misc" in err["message"]
        assert err["next"] == ["skillm", "shelve", "zeta", "--shelf", "misc"]


class TestDoctorAndListAgree:
    def test_a_broken_link_into_a_clone_is_broken_not_a_clone_link(self, spec_home: HomeEnv):
        _link(
            spec_home.library / "lib" / "gone",
            spec_home.home / ".agents" / "skills",
            "gone",
        )
        _code, doc = _doctor(spec_home)
        assert [i["code"] for i in doc["checks"] if i["skill"] == "gone"] == ["broken_link"]
        rows = json.loads(spec_home.run("list", "--installed", "--json").stdout)
        (row,) = [r for r in rows["skills"] if r["name"] == "gone"]
        assert row["broken"] is True and row["link"] is None

    def test_doctor_does_not_rescan_the_library_per_link(
        self, spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        for name in ("delta", "epsilon"):
            _link(
                spec_home.library / "lib" / name,
                spec_home.home / ".agents" / "skills",
                name,
            )
        calls: list[str] = []
        real = discovery.find_all_by_name
        monkeypatch.setattr(skillm, "find_all_by_name", lambda n: calls.append(n) or real(n))
        items = skillm_doctor.doctor_items()
        assert [i.code for i in items].count("clone_link") == 2
        assert calls == []
